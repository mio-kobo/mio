#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#import <dispatch/dispatch.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <time.h>
#include "mio_gpu.h"

#define MAX_ARG_SLOTS 32
#define MAX_INLINE_BYTES 256

/* ---- 可选 Trace 回调（sink == NULL 时热路径零额外开销） ---- */
static MioGpuTraceSink g_trace_sink = NULL;
static void *g_trace_user = NULL;
static uint64_t g_trace_op_seq = 1;
static uint64_t g_trace_stream_seq = 1;

static inline uint64_t now_monotonic_ns(void) {
    struct timespec ts;
#if defined(__APPLE__) && defined(CLOCK_UPTIME_RAW)
    /* 与 MTLCommandBuffer.GPUStartTime / GPUEndTime（uptime 时基）对齐 */
    clock_gettime(CLOCK_UPTIME_RAW, &ts);
#else
    clock_gettime(CLOCK_MONOTONIC, &ts);
#endif
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static inline MioGpuTraceSink trace_get_sink(void **user_out) {
    MioGpuTraceSink sink = __atomic_load_n(&g_trace_sink, __ATOMIC_ACQUIRE);
    if (!sink) return NULL;
    if (user_out) *user_out = __atomic_load_n(&g_trace_user, __ATOMIC_RELAXED);
    return sink;
}

static inline uint64_t trace_next_op_id(void) {
    return __atomic_fetch_add(&g_trace_op_seq, 1ULL, __ATOMIC_RELAXED);
}

static inline void trace_emit_now(
    MioGpuTraceSink sink,
    void *user,
    int32_t kind,
    int32_t device_id,
    uint64_t stream_id,
    uint64_t submit_ns,
    uint64_t start_ns,
    uint64_t end_ns,
    uint64_t bytes
) {
    MioGpuTraceEvent ev;
    ev.kind = kind;
    ev.backend = GPU_BACKEND_METAL;
    ev.device_id = device_id;
    ev.reserved = 0;
    ev.stream_id = stream_id;
    ev.op_id = trace_next_op_id();
    ev.submit_ns = submit_ns;
    ev.gpu_start_ns = start_ns;
    ev.gpu_end_ns = end_ns;
    ev.bytes = bytes;
    sink(&ev, user);
}

void mio_gpu_set_trace_sink(MioGpuTraceSink sink, void *user) {
    __atomic_store_n(&g_trace_user, user, __ATOMIC_RELAXED);
    __atomic_store_n(&g_trace_sink, sink, __ATOMIC_RELEASE);
}

typedef enum {
    ARG_NONE  = 0,
    ARG_BUF   = 1,
    ARG_BYTES = 2,
} ArgKind;

typedef struct {
    ArgKind kind;
    void *buf; /* MioGpuBuf* */
    int64_t offset;
    uint8_t data[MAX_INLINE_BYTES];
    int64_t len;
} ArgSlot;

typedef struct {
    id<MTLDevice> device;
    dispatch_queue_t event_queue;
    MTLSharedEventListener *event_listener;
    int32_t device_id;
} MioGpuDev;

typedef struct {
    MioGpuDev *dev;
    id<MTLBuffer> buf;
    int64_t size;
    int32_t mem_mode;
} MioGpuBuf;

typedef struct {
    MioGpuDev *dev;
    id<MTLLibrary> lib;
} MioGpuMod;

typedef struct {
    MioGpuDev *dev;
    id<MTLComputePipelineState> pso;
    int32_t max_threads;
} MioGpuKernel;

typedef struct {
    MioGpuDev *dev;
    id<MTLSharedEvent> event;
    uint64_t last_value;
} MioGpuEvent;

typedef struct {
    MioGpuDev *dev;
    id<MTLCommandQueue> queue;
    id<MTLCommandBuffer> open_cb;
    id<MTLComputeCommandEncoder> open_comp;
    id<MTLBlitCommandEncoder> open_blit;
    id<MTLComputePipelineState> last_pso;
    ArgSlot args[MAX_ARG_SLOTS];
    uint32_t active_mask;
    uint64_t stream_id;
    int32_t trace_kind;
    int32_t trace_has_op;
    uint64_t trace_op_id;
    uint64_t trace_bytes;
    /* 仅 GPU_MEM_DEVICE 临时 staging 拷贝路径按需分配，避免 unretained cb 下悬空引用 */
    NSMutableArray<id<MTLBuffer>> *pending_stages;
} MioGpuStream;

static inline void stream_retain_stage(MioGpuStream *s, id<MTLBuffer> stage) {
    if (!s->pending_stages) {
        s->pending_stages = [[NSMutableArray alloc] init];
    }
    [s->pending_stages addObject:stage];
}

static inline void stream_trace_mark(MioGpuStream *s, int32_t kind, uint64_t bytes) {
    if (!__atomic_load_n(&g_trace_sink, __ATOMIC_RELAXED)) return;
    if (!s->trace_has_op) {
        s->trace_has_op = 1;
        s->trace_kind = kind;
        s->trace_op_id = trace_next_op_id();
        s->trace_bytes = bytes;
    } else {
        s->trace_bytes += bytes;
    }
}

/* ---- 内部编码器辅助 ---- */
static id<MTLCommandBuffer> stream_ensure_cb(MioGpuStream *s) {
    if (!s->open_cb) {
        s->open_cb = [s->queue commandBufferWithUnretainedReferences];
    }
    return s->open_cb;
}

static void stream_end_encoders(MioGpuStream *s) {
    if (s->open_comp) {
        [s->open_comp endEncoding];
        s->open_comp = nil;
        s->last_pso = nil;
    }
    if (s->open_blit) {
        [s->open_blit endEncoding];
        s->open_blit = nil;
    }
}

static id<MTLComputeCommandEncoder> stream_ensure_compute(MioGpuStream *s) {
    if (s->open_blit) {
        [s->open_blit endEncoding];
        s->open_blit = nil;
    }
    if (!s->open_comp) {
        id<MTLCommandBuffer> cb = stream_ensure_cb(s);
        s->open_comp = [cb computeCommandEncoder];
        s->last_pso = nil;
    }
    return s->open_comp;
}

static id<MTLBlitCommandEncoder> stream_ensure_blit(MioGpuStream *s) {
    if (s->open_comp) {
        [s->open_comp endEncoding];
        s->open_comp = nil;
        s->last_pso = nil;
    }
    if (!s->open_blit) {
        id<MTLCommandBuffer> cb = stream_ensure_cb(s);
        s->open_blit = [cb blitCommandEncoder];
    }
    return s->open_blit;
}

static int32_t stream_commit_open(MioGpuStream *s, int wait_done) {
    stream_end_encoders(s);
    if (!s->open_cb) {
        return GPU_OK;
    }
    id<MTLCommandBuffer> cb = s->open_cb;
    s->open_cb = nil;
    NSMutableArray<id<MTLBuffer>> *stages = s->pending_stages;
    s->pending_stages = nil;
    void *trace_user = NULL;
    MioGpuTraceSink sink = trace_get_sink(&trace_user);
    if (sink && s->trace_has_op) {
        int32_t kind = s->trace_kind;
        int32_t dev_id = s->dev->device_id;
        uint64_t stream_id = s->stream_id;
        uint64_t op_id = s->trace_op_id;
        uint64_t bytes = s->trace_bytes;
        uint64_t submit_ns = now_monotonic_ns();
        [cb addCompletedHandler:^(id<MTLCommandBuffer> completed) {
            (void)stages;
            MioGpuTraceEvent ev;
            ev.kind = kind;
            ev.backend = GPU_BACKEND_METAL;
            ev.device_id = dev_id;
            ev.reserved = 0;
            ev.stream_id = stream_id;
            ev.op_id = op_id;
            ev.submit_ns = submit_ns;
            double gs = completed.GPUStartTime;
            double ge = completed.GPUEndTime;
            if (ge > 0.0 && ge >= gs) {
                ev.gpu_start_ns = (uint64_t)(gs * 1e9);
                ev.gpu_end_ns = (uint64_t)(ge * 1e9);
            } else {
                ev.gpu_start_ns = 0;
                ev.gpu_end_ns = 0;
            }
            ev.bytes = bytes;
            sink(&ev, trace_user);
        }];
    } else if (stages) {
        /* 未开启 trace 时也由 completed handler 强持有 staging buffer 至 GPU 完成 */
        [cb addCompletedHandler:^(id<MTLCommandBuffer> completed) {
            (void)completed;
            (void)stages;
        }];
    }
    s->trace_has_op = 0;
    s->trace_kind = 0;
    s->trace_op_id = 0;
    s->trace_bytes = 0;
    [cb commit];
    if (wait_done) {
        [cb waitUntilCompleted];
        if (cb.status == MTLCommandBufferStatusError) {
            return GPU_ERR_RUNTIME;
        }
    }
    return GPU_OK;
}

/* ---- 1. Device / Context ---- */
int32_t mio_gpu_device_count(void) {
    @autoreleasepool {
        NSArray<id<MTLDevice>> *devs = MTLCopyAllDevices();
        return (int32_t)[devs count];
    }
}

void *mio_gpu_device_create(int32_t index) {
    @autoreleasepool {
        id<MTLDevice> dev = nil;
        if (index == 0) {
            dev = MTLCreateSystemDefaultDevice();
        }
        if (!dev) {
            NSArray<id<MTLDevice>> *devs = MTLCopyAllDevices();
            if (index >= 0 && index < (int32_t)[devs count]) {
                dev = devs[(NSUInteger)index];
            }
        }
        if (!dev) {
            return NULL;
        }
        MioGpuDev *out = (MioGpuDev *)calloc(1, sizeof(MioGpuDev));
        if (!out) return NULL;
        out->device = dev;
        out->event_queue = dispatch_queue_create("mio.gpu.metal.events", DISPATCH_QUEUE_CONCURRENT);
        out->event_listener = [[MTLSharedEventListener alloc] initWithDispatchQueue:out->event_queue];
        out->device_id = index;
        return out;
    }
}

void mio_gpu_device_destroy(void *dev_ptr) {
    @autoreleasepool {
        if (!dev_ptr) return;
        MioGpuDev *d = (MioGpuDev *)dev_ptr;
        d->event_listener = nil;
        d->event_queue = nil;
        d->device = nil;
        free(d);
    }
}

int32_t mio_gpu_device_backend(void *dev_ptr) {
    return dev_ptr ? GPU_BACKEND_METAL : GPU_BACKEND_NONE;
}

bool mio_gpu_device_is_unified(void *dev_ptr) {
    @autoreleasepool {
        if (!dev_ptr) return false;
        MioGpuDev *d = (MioGpuDev *)dev_ptr;
        return d->device.hasUnifiedMemory ? true : false;
    }
}

int64_t mio_gpu_device_name(void *dev_ptr, uint8_t *out, int64_t cap) {
    @autoreleasepool {
        if (!dev_ptr || !out || cap <= 0) return GPU_ERR_ARG;
        MioGpuDev *d = (MioGpuDev *)dev_ptr;
        const char *utf8 = [d->device.name UTF8String];
        if (!utf8) utf8 = "unknown";
        int64_t len = (int64_t)strlen(utf8);
        int64_t copy_n = len < cap ? len : cap;
        memcpy(out, utf8, (size_t)copy_n);
        return copy_n;
    }
}

/* ---- 2. Stream / Queue ---- */
void *mio_gpu_stream_create(void *dev_ptr) {
    @autoreleasepool {
        if (!dev_ptr) return NULL;
        MioGpuDev *d = (MioGpuDev *)dev_ptr;
        id<MTLCommandQueue> q = [d->device newCommandQueue];
        if (!q) return NULL;
        MioGpuStream *s = (MioGpuStream *)calloc(1, sizeof(MioGpuStream));
        if (!s) return NULL;
        s->dev = d;
        s->queue = q;
        s->stream_id = __atomic_fetch_add(&g_trace_stream_seq, 1ULL, __ATOMIC_RELAXED);
        return s;
    }
}

void mio_gpu_stream_destroy(void *stream_ptr) {
    @autoreleasepool {
        if (!stream_ptr) return;
        MioGpuStream *s = (MioGpuStream *)stream_ptr;
        stream_commit_open(s, 1);
        s->pending_stages = nil;
        s->last_pso = nil;
        s->queue = nil;
        free(s);
    }
}

int32_t mio_gpu_stream_flush(void *stream_ptr) {
    @autoreleasepool {
        if (!stream_ptr) return GPU_ERR_ARG;
        MioGpuStream *s = (MioGpuStream *)stream_ptr;
        return stream_commit_open(s, 0);
    }
}

int32_t mio_gpu_stream_sync(void *stream_ptr) {
    @autoreleasepool {
        if (!stream_ptr) return GPU_ERR_ARG;
        MioGpuStream *s = (MioGpuStream *)stream_ptr;
        void *trace_user = NULL;
        MioGpuTraceSink sink = trace_get_sink(&trace_user);
        if (!sink) {
            return stream_commit_open(s, 1);
        }
        uint64_t t0 = now_monotonic_ns();
        int32_t rc = stream_commit_open(s, 1);
        uint64_t t1 = now_monotonic_ns();
        trace_emit_now(sink, trace_user, MIO_GPU_TRACE_CPU_SYNC, s->dev->device_id, s->stream_id, t0, t0, t1, 0);
        return rc;
    }
}

/* ---- 3. Persistent Buffer & Async DMA ---- */
void *mio_gpu_buf_alloc(void *dev_ptr, int64_t bytes, int32_t mem_mode) {
    @autoreleasepool {
        if (!dev_ptr || bytes <= 0) return NULL;
        MioGpuDev *d = (MioGpuDev *)dev_ptr;
        MTLResourceOptions opts;
        if (mem_mode == GPU_MEM_DEVICE) {
            opts = MTLResourceStorageModePrivate;
        } else if (mem_mode == GPU_MEM_PINNED || mem_mode == GPU_MEM_SHARED) {
            opts = MTLResourceStorageModeShared;
        } else {
            return NULL;
        }
        id<MTLBuffer> buf = [d->device newBufferWithLength:(NSUInteger)bytes options:opts];
        if (!buf) return NULL;
        MioGpuBuf *out = (MioGpuBuf *)calloc(1, sizeof(MioGpuBuf));
        if (!out) return NULL;
        out->dev = d;
        out->buf = buf;
        out->size = bytes;
        out->mem_mode = mem_mode;
        return out;
    }
}

void mio_gpu_buf_free(void *buf_ptr) {
    @autoreleasepool {
        if (!buf_ptr) return;
        MioGpuBuf *b = (MioGpuBuf *)buf_ptr;
        b->buf = nil;
        free(b);
    }
}

void *mio_gpu_buf_host_ptr(void *buf_ptr) {
    @autoreleasepool {
        if (!buf_ptr) return NULL;
        MioGpuBuf *b = (MioGpuBuf *)buf_ptr;
        if (b->mem_mode == GPU_MEM_DEVICE) {
            return NULL;
        }
        return [b->buf contents];
    }
}

int64_t mio_gpu_buf_size(void *buf_ptr) {
    if (!buf_ptr) return 0;
    return ((MioGpuBuf *)buf_ptr)->size;
}

int32_t mio_gpu_copy_async(void *stream_ptr, void *dst_ptr, int64_t dst_off, void *src_ptr, int64_t src_off, int64_t bytes) {
    @autoreleasepool {
        if (!stream_ptr || !dst_ptr || !src_ptr || bytes <= 0 || dst_off < 0 || src_off < 0) return GPU_ERR_ARG;
        MioGpuStream *s = (MioGpuStream *)stream_ptr;
        MioGpuBuf *dst = (MioGpuBuf *)dst_ptr;
        MioGpuBuf *src = (MioGpuBuf *)src_ptr;
        if (dst_off + bytes > dst->size || src_off + bytes > src->size) return GPU_ERR_ARG;
        id<MTLBlitCommandEncoder> blit = stream_ensure_blit(s);
        [blit copyFromBuffer:src->buf
                sourceOffset:(NSUInteger)src_off
                    toBuffer:dst->buf
           destinationOffset:(NSUInteger)dst_off
                        size:(NSUInteger)bytes];
        stream_trace_mark(s, MIO_GPU_TRACE_COPY_D2D, (uint64_t)bytes);
        return GPU_OK;
    }
}

int32_t mio_gpu_copy_h2d_async(void *stream_ptr, void *dst_ptr, int64_t dst_off, const uint8_t *src, int64_t bytes) {
    @autoreleasepool {
        if (!stream_ptr || !dst_ptr || !src || bytes <= 0 || dst_off < 0) return GPU_ERR_ARG;
        MioGpuBuf *dst = (MioGpuBuf *)dst_ptr;
        if (dst_off + bytes > dst->size) return GPU_ERR_ARG;
        void *hp = mio_gpu_buf_host_ptr(dst_ptr);
        if (hp) {
            void *trace_user = NULL;
            MioGpuTraceSink sink = trace_get_sink(&trace_user);
            if (!sink) {
                memcpy((uint8_t *)hp + dst_off, src, (size_t)bytes);
                return GPU_OK;
            }
            uint64_t t0 = now_monotonic_ns();
            memcpy((uint8_t *)hp + dst_off, src, (size_t)bytes);
            uint64_t t1 = now_monotonic_ns();
            MioGpuStream *s = (MioGpuStream *)stream_ptr;
            trace_emit_now(sink, trace_user, MIO_GPU_TRACE_COPY_H2D, s->dev->device_id, s->stream_id, t0, t0, t1, (uint64_t)bytes);
            return GPU_OK;
        }
        MioGpuStream *s = (MioGpuStream *)stream_ptr;
        id<MTLBuffer> stage = [s->dev->device newBufferWithBytes:src
                                                          length:(NSUInteger)bytes
                                                         options:MTLResourceStorageModeShared];
        if (!stage) return GPU_ERR_OOM;
        stream_retain_stage(s, stage);
        id<MTLBlitCommandEncoder> blit = stream_ensure_blit(s);
        [blit copyFromBuffer:stage
                sourceOffset:0
                    toBuffer:dst->buf
           destinationOffset:(NSUInteger)dst_off
                        size:(NSUInteger)bytes];
        stream_trace_mark(s, MIO_GPU_TRACE_COPY_H2D, (uint64_t)bytes);
        return GPU_OK;
    }
}

int32_t mio_gpu_copy_d2h_async(void *stream_ptr, uint8_t *dst, void *src_ptr, int64_t src_off, int64_t bytes) {
    @autoreleasepool {
        if (!stream_ptr || !dst || !src_ptr || bytes <= 0 || src_off < 0) return GPU_ERR_ARG;
        MioGpuBuf *src = (MioGpuBuf *)src_ptr;
        if (src_off + bytes > src->size) return GPU_ERR_ARG;
        void *hp = mio_gpu_buf_host_ptr(src_ptr);
        if (hp) {
            int32_t rc = mio_gpu_stream_sync(stream_ptr);
            if (rc != GPU_OK) return rc;
            void *trace_user = NULL;
            MioGpuTraceSink sink = trace_get_sink(&trace_user);
            if (!sink) {
                memcpy(dst, (uint8_t *)hp + src_off, (size_t)bytes);
                return GPU_OK;
            }
            uint64_t t0 = now_monotonic_ns();
            memcpy(dst, (uint8_t *)hp + src_off, (size_t)bytes);
            uint64_t t1 = now_monotonic_ns();
            MioGpuStream *s = (MioGpuStream *)stream_ptr;
            trace_emit_now(sink, trace_user, MIO_GPU_TRACE_COPY_D2H, s->dev->device_id, s->stream_id, t0, t0, t1, (uint64_t)bytes);
            return GPU_OK;
        }
        MioGpuStream *s = (MioGpuStream *)stream_ptr;
        id<MTLBuffer> stage = [s->dev->device newBufferWithLength:(NSUInteger)bytes
                                                          options:MTLResourceStorageModeShared];
        if (!stage) return GPU_ERR_OOM;
        stream_retain_stage(s, stage);
        id<MTLBlitCommandEncoder> blit = stream_ensure_blit(s);
        [blit copyFromBuffer:src->buf
                sourceOffset:(NSUInteger)src_off
                    toBuffer:stage
           destinationOffset:0
                        size:(NSUInteger)bytes];
        stream_trace_mark(s, MIO_GPU_TRACE_COPY_D2H, (uint64_t)bytes);
        int32_t rc = mio_gpu_stream_sync(stream_ptr);
        if (rc != GPU_OK) return rc;
        memcpy(dst, [stage contents], (size_t)bytes);
        return GPU_OK;
    }
}

/* ---- 4. Module / Kernel ---- */
void *mio_gpu_module_load(void *dev_ptr, const uint8_t *source, int64_t len, bool is_binary) {
    @autoreleasepool {
        if (!dev_ptr || !source || len <= 0) return NULL;
        MioGpuDev *d = (MioGpuDev *)dev_ptr;
        NSError *err = nil;
        id<MTLLibrary> lib = nil;
        if (is_binary) {
            dispatch_data_t data = dispatch_data_create(source, (size_t)len, dispatch_get_main_queue(), DISPATCH_DATA_DESTRUCTOR_DEFAULT);
            lib = [d->device newLibraryWithData:data error:&err];
        } else {
            NSString *src_str = [[NSString alloc] initWithBytes:source length:(NSUInteger)len encoding:NSUTF8StringEncoding];
            if (!src_str) return NULL;
            lib = [d->device newLibraryWithSource:src_str options:nil error:&err];
        }
        if (!lib) {
            if (err) fprintf(stderr, "mio_gpu_module_load error: %s\n", [[err localizedDescription] UTF8String]);
            return NULL;
        }
        MioGpuMod *m = (MioGpuMod *)calloc(1, sizeof(MioGpuMod));
        if (!m) return NULL;
        m->dev = d;
        m->lib = lib;
        return m;
    }
}

void mio_gpu_module_free(void *mod_ptr) {
    @autoreleasepool {
        if (!mod_ptr) return;
        MioGpuMod *m = (MioGpuMod *)mod_ptr;
        m->lib = nil;
        free(m);
    }
}

void *mio_gpu_kernel_get(void *mod_ptr, const uint8_t *entry, int64_t entry_len) {
    @autoreleasepool {
        if (!mod_ptr || !entry || entry_len <= 0) return NULL;
        MioGpuMod *m = (MioGpuMod *)mod_ptr;
        NSString *name = [[NSString alloc] initWithBytes:entry length:(NSUInteger)entry_len encoding:NSUTF8StringEncoding];
        if (!name) return NULL;
        id<MTLFunction> fn = [m->lib newFunctionWithName:name];
        if (!fn) {
            fprintf(stderr, "mio_gpu_kernel_get error: function '%s' not found\n", [name UTF8String]);
            return NULL;
        }
        NSError *err = nil;
        id<MTLComputePipelineState> pso = [m->dev->device newComputePipelineStateWithFunction:fn error:&err];
        if (!pso) {
            if (err) fprintf(stderr, "mio_gpu_kernel_get error: %s\n", [[err localizedDescription] UTF8String]);
            return NULL;
        }
        MioGpuKernel *k = (MioGpuKernel *)calloc(1, sizeof(MioGpuKernel));
        if (!k) return NULL;
        k->dev = m->dev;
        k->pso = pso;
        k->max_threads = (int32_t)pso.maxTotalThreadsPerThreadgroup;
        return k;
    }
}

void mio_gpu_kernel_free(void *kernel_ptr) {
    @autoreleasepool {
        if (!kernel_ptr) return;
        MioGpuKernel *k = (MioGpuKernel *)kernel_ptr;
        k->pso = nil;
        free(k);
    }
}

int32_t mio_gpu_kernel_max_threads(void *kernel_ptr) {
    if (!kernel_ptr) return 0;
    return ((MioGpuKernel *)kernel_ptr)->max_threads;
}

/* ---- 5. Zero-alloc Arg Table + Launch ---- */
void mio_gpu_arg_reset(void *stream_ptr) {
    if (!stream_ptr) return;
    MioGpuStream *s = (MioGpuStream *)stream_ptr;
    s->active_mask = 0;
}

int32_t mio_gpu_arg_buf(void *stream_ptr, int32_t slot, void *buf_ptr, int64_t offset) {
    if (!stream_ptr || !buf_ptr || slot < 0 || slot >= MAX_ARG_SLOTS || offset < 0) return GPU_ERR_ARG;
    MioGpuStream *s = (MioGpuStream *)stream_ptr;
    MioGpuBuf *b = (MioGpuBuf *)buf_ptr;
    if (offset > b->size) return GPU_ERR_ARG;
    ArgSlot *a = &s->args[slot];
    a->kind = ARG_BUF;
    a->buf = buf_ptr;
    a->offset = offset;
    a->len = 0;
    s->active_mask |= (1u << (uint32_t)slot);
    return GPU_OK;
}

int32_t mio_gpu_arg_bytes(void *stream_ptr, int32_t slot, const uint8_t *data, int64_t len) {
    if (!stream_ptr || !data || slot < 0 || slot >= MAX_ARG_SLOTS || len <= 0 || len > MAX_INLINE_BYTES) return GPU_ERR_ARG;
    MioGpuStream *s = (MioGpuStream *)stream_ptr;
    ArgSlot *a = &s->args[slot];
    a->kind = ARG_BYTES;
    a->buf = NULL;
    a->offset = 0;
    a->len = len;
    memcpy(a->data, data, (size_t)len);
    s->active_mask |= (1u << (uint32_t)slot);
    return GPU_OK;
}

int32_t mio_gpu_launch(
    void *stream_ptr,
    void *kernel_ptr,
    uint32_t gx, uint32_t gy, uint32_t gz,
    uint32_t bx, uint32_t by, uint32_t bz,
    uint32_t dynamic_smem_bytes
) {
    @autoreleasepool {
        if (!stream_ptr || !kernel_ptr || gx == 0 || gy == 0 || gz == 0 || bx == 0 || by == 0 || bz == 0) {
            return GPU_ERR_ARG;
        }
        MioGpuStream *s = (MioGpuStream *)stream_ptr;
        MioGpuKernel *k = (MioGpuKernel *)kernel_ptr;
        id<MTLComputeCommandEncoder> enc = stream_ensure_compute(s);
        if (s->last_pso != k->pso) {
            [enc setComputePipelineState:k->pso];
            s->last_pso = k->pso;
        }
        uint32_t mask = s->active_mask;
        for (int32_t slot = 0; slot < MAX_ARG_SLOTS && mask != 0; slot++) {
            uint32_t bit = 1u << (uint32_t)slot;
            if ((mask & bit) == 0) continue;
            mask &= ~bit;
            ArgSlot *a = &s->args[slot];
            if (a->kind == ARG_BUF) {
                MioGpuBuf *b = (MioGpuBuf *)a->buf;
                [enc setBuffer:b->buf offset:(NSUInteger)a->offset atIndex:(NSUInteger)slot];
            } else if (a->kind == ARG_BYTES) {
                [enc setBytes:a->data length:(NSUInteger)a->len atIndex:(NSUInteger)slot];
            }
        }
        if (dynamic_smem_bytes > 0) {
            [enc setThreadgroupMemoryLength:(NSUInteger)dynamic_smem_bytes atIndex:0];
        }
        MTLSize groups = MTLSizeMake(gx, gy, gz);
        MTLSize threads = MTLSizeMake(bx, by, bz);
        [enc dispatchThreadgroups:groups threadsPerThreadgroup:threads];
        stream_trace_mark(s, MIO_GPU_TRACE_KERNEL, 0);
        return GPU_OK;
    }
}

/* ---- 6. Event / Cross-Stream Dependency (macOS 11+ compatible) ---- */
void *mio_gpu_event_create(void *dev_ptr) {
    @autoreleasepool {
        if (!dev_ptr) return NULL;
        MioGpuDev *d = (MioGpuDev *)dev_ptr;
        id<MTLSharedEvent> ev = [d->device newSharedEvent];
        if (!ev) return NULL;
        MioGpuEvent *out = (MioGpuEvent *)calloc(1, sizeof(MioGpuEvent));
        if (!out) return NULL;
        out->dev = d;
        out->event = ev;
        out->last_value = 0;
        return out;
    }
}

void mio_gpu_event_destroy(void *ev_ptr) {
    @autoreleasepool {
        if (!ev_ptr) return;
        MioGpuEvent *ev = (MioGpuEvent *)ev_ptr;
        ev->event = nil;
        free(ev);
    }
}

int32_t mio_gpu_event_record(void *stream_ptr, void *ev_ptr) {
    @autoreleasepool {
        if (!stream_ptr || !ev_ptr) return GPU_ERR_ARG;
        MioGpuStream *s = (MioGpuStream *)stream_ptr;
        MioGpuEvent *ev = (MioGpuEvent *)ev_ptr;
        stream_end_encoders(s);
        id<MTLCommandBuffer> cb = stream_ensure_cb(s);
        uint64_t next_val = ev->last_value + 1;
        ev->last_value = next_val;
        [cb encodeSignalEvent:ev->event value:next_val];
        void *trace_user = NULL;
        MioGpuTraceSink sink = trace_get_sink(&trace_user);
        if (sink) {
            uint64_t t = now_monotonic_ns();
            trace_emit_now(sink, trace_user, MIO_GPU_TRACE_EVENT_RECORD, s->dev->device_id, s->stream_id, t, 0, 0, 0);
        }
        return GPU_OK;
    }
}

int32_t mio_gpu_stream_wait_event(void *stream_ptr, void *ev_ptr) {
    @autoreleasepool {
        if (!stream_ptr || !ev_ptr) return GPU_ERR_ARG;
        MioGpuStream *s = (MioGpuStream *)stream_ptr;
        MioGpuEvent *ev = (MioGpuEvent *)ev_ptr;
        if (ev->last_value == 0) return GPU_OK;
        stream_end_encoders(s);
        id<MTLCommandBuffer> cb = stream_ensure_cb(s);
        [cb encodeWaitForEvent:ev->event value:ev->last_value];
        void *trace_user = NULL;
        MioGpuTraceSink sink = trace_get_sink(&trace_user);
        if (sink) {
            uint64_t t = now_monotonic_ns();
            trace_emit_now(sink, trace_user, MIO_GPU_TRACE_EVENT_WAIT, s->dev->device_id, s->stream_id, t, 0, 0, 0);
        }
        return GPU_OK;
    }
}

bool mio_gpu_event_poll(void *ev_ptr) {
    if (!ev_ptr) return false;
    MioGpuEvent *ev = (MioGpuEvent *)ev_ptr;
    return ev->event.signaledValue >= ev->last_value;
}

int32_t mio_gpu_event_wait(void *ev_ptr) {
    @autoreleasepool {
        if (!ev_ptr) return GPU_ERR_ARG;
        MioGpuEvent *ev = (MioGpuEvent *)ev_ptr;
        void *trace_user = NULL;
        MioGpuTraceSink sink = trace_get_sink(&trace_user);
        uint64_t t0 = sink ? now_monotonic_ns() : 0;
        uint64_t target = ev->last_value;
        if (ev->event.signaledValue >= target) {
            if (sink) {
                uint64_t t1 = now_monotonic_ns();
                trace_emit_now(sink, trace_user, MIO_GPU_TRACE_CPU_SYNC, ev->dev->device_id, 0, t0, t0, t1, 0);
            }
            return GPU_OK;
        }
        dispatch_semaphore_t sem = dispatch_semaphore_create(0);
        [ev->event notifyListener:ev->dev->event_listener atValue:target block:^(id<MTLSharedEvent> e, uint64_t v) {
            (void)e;
            (void)v;
            dispatch_semaphore_signal(sem);
        }];
        dispatch_semaphore_wait(sem, DISPATCH_TIME_FOREVER);
        if (sink) {
            uint64_t t1 = now_monotonic_ns();
            trace_emit_now(sink, trace_user, MIO_GPU_TRACE_CPU_SYNC, ev->dev->device_id, 0, t0, t0, t1, 0);
        }
        return GPU_OK;
    }
}

/* ---- 7. Multi-GPU / Peer Access (Metal 单卡语义与跨设备桩函数) ---- */
int64_t mio_gpu_device_memory_bytes(void *dev_ptr) {
    @autoreleasepool {
        if (!dev_ptr) return 0;
        MioGpuDev *d = (MioGpuDev *)dev_ptr;
        return (int64_t)d->device.recommendedMaxWorkingSetSize;
    }
}

bool mio_gpu_device_can_peer(void *src_dev, void *dst_dev) {
    return (src_dev != NULL && src_dev == dst_dev);
}

int32_t mio_gpu_device_enable_peer(void *src_dev, void *dst_dev) {
    if (!src_dev || !dst_dev) return GPU_ERR_ARG;
    if (src_dev == dst_dev) return GPU_OK;
    return GPU_ERR_UNSUPPORTED;
}

int32_t mio_gpu_copy_peer_async(
    void *dst_stream,
    void *dst_dev,
    void *dst_buf,
    int64_t dst_off,
    void *src_dev,
    void *src_buf,
    int64_t src_off,
    int64_t bytes
) {
    if (!dst_stream || !dst_dev || !dst_buf || !src_dev || !src_buf) return GPU_ERR_ARG;
    if (dst_dev != src_dev) return GPU_ERR_UNSUPPORTED;
    return mio_gpu_copy_async(dst_stream, dst_buf, dst_off, src_buf, src_off, bytes);
}
