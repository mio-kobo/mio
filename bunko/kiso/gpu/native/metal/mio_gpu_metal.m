#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#import <dispatch/dispatch.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include "mio_gpu.h"

#define MAX_ARG_SLOTS 32
#define MAX_INLINE_BYTES 256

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
} MioGpuStream;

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
        return s;
    }
}

void mio_gpu_stream_destroy(void *stream_ptr) {
    @autoreleasepool {
        if (!stream_ptr) return;
        MioGpuStream *s = (MioGpuStream *)stream_ptr;
        stream_commit_open(s, 1);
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
        return stream_commit_open(s, 1);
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
            memcpy((uint8_t *)hp + dst_off, src, (size_t)bytes);
            return GPU_OK;
        }
        MioGpuStream *s = (MioGpuStream *)stream_ptr;
        id<MTLBuffer> stage = [s->dev->device newBufferWithBytes:src
                                                          length:(NSUInteger)bytes
                                                         options:MTLResourceStorageModeShared];
        if (!stage) return GPU_ERR_OOM;
        id<MTLBlitCommandEncoder> blit = stream_ensure_blit(s);
        [blit copyFromBuffer:stage
                sourceOffset:0
                    toBuffer:dst->buf
           destinationOffset:(NSUInteger)dst_off
                        size:(NSUInteger)bytes];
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
            memcpy(dst, (uint8_t *)hp + src_off, (size_t)bytes);
            return GPU_OK;
        }
        MioGpuStream *s = (MioGpuStream *)stream_ptr;
        id<MTLBuffer> stage = [s->dev->device newBufferWithLength:(NSUInteger)bytes
                                                          options:MTLResourceStorageModeShared];
        if (!stage) return GPU_ERR_OOM;
        id<MTLBlitCommandEncoder> blit = stream_ensure_blit(s);
        [blit copyFromBuffer:src->buf
                sourceOffset:(NSUInteger)src_off
                    toBuffer:stage
           destinationOffset:0
                        size:(NSUInteger)bytes];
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
        uint64_t target = ev->last_value;
        if (ev->event.signaledValue >= target) {
            return GPU_OK;
        }
        dispatch_semaphore_t sem = dispatch_semaphore_create(0);
        [ev->event notifyListener:ev->dev->event_listener atValue:target block:^(id<MTLSharedEvent> e, uint64_t v) {
            (void)e;
            (void)v;
            dispatch_semaphore_signal(sem);
        }];
        dispatch_semaphore_wait(sem, DISPATCH_TIME_FOREVER);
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
