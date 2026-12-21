#define _POSIX_C_SOURCE 200809L
#include <dlfcn.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include "mio_gpu.h"

/* ---- 可选 Trace 回调（sink == NULL 时热路径零额外开销） ---- */
static MioGpuTraceSink g_trace_sink = NULL;
static void *g_trace_user = NULL;
static uint64_t g_trace_op_seq = 1;
static uint64_t g_trace_stream_seq = 1;

static inline uint64_t now_monotonic_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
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
    uint64_t op_id,
    uint64_t submit_ns,
    uint64_t start_ns,
    uint64_t end_ns,
    uint64_t bytes
) {
    MioGpuTraceEvent ev;
    ev.kind = kind;
    ev.backend = GPU_BACKEND_CUDA;
    ev.device_id = device_id;
    ev.reserved = 0;
    ev.stream_id = stream_id;
    ev.op_id = op_id;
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

/* ---- 最小 CUDA Driver API 类型与常量声明（零编译期 SDK 强依赖） ---- */
typedef int CUresult;
typedef int CUdevice;
typedef struct CUctx_st *CUcontext;
typedef struct CUstream_st *CUstream;
typedef struct CUevent_st *CUevent;
typedef struct CUmod_st *CUmodule;
typedef struct CUfunc_st *CUfunction;
typedef uint64_t CUdeviceptr;

enum {
    CUDA_SUCCESS = 0,
    CUDA_ERROR_NOT_READY = 600,
    CUDA_ERROR_PEER_ACCESS_ALREADY_ENABLED = 704,

    CU_DEVICE_ATTRIBUTE_INTEGRATED = 18,
    CU_STREAM_NON_BLOCKING = 1,
    CU_MEM_ATTACH_GLOBAL = 1,
    CU_FUNC_ATTRIBUTE_MAX_THREADS_PER_BLOCK = 0,
    CU_EVENT_DISABLE_TIMING = 2
};

/* ---- 最小 NVRTC 类型与常量声明（按需 dlopen libnvrtc.so） ---- */
typedef struct nvrtcProgram_st *nvrtcProgram;
typedef int nvrtcResult;

enum {
    NVRTC_SUCCESS = 0
};

/* ---- CUDA Driver API 函数指针表 ---- */
typedef struct {
    void *lib;
    int ready;
    int failed;

    CUresult (*cuInit)(unsigned int flags);
    CUresult (*cuDeviceGetCount)(int *count);
    CUresult (*cuDeviceGet)(CUdevice *device, int ordinal);
    CUresult (*cuDevicePrimaryCtxRetain)(CUcontext *pctx, CUdevice dev);
    CUresult (*cuDevicePrimaryCtxRelease)(CUdevice dev);
    CUresult (*cuCtxSetCurrent)(CUcontext ctx);
    CUresult (*cuDeviceGetName)(char *name, int len, CUdevice dev);
    CUresult (*cuDeviceGetAttribute)(int *pi, int attrib, CUdevice dev);
    CUresult (*cuDeviceTotalMem)(size_t *bytes, CUdevice dev);

    CUresult (*cuStreamCreate)(CUstream *phStream, unsigned int flags);
    CUresult (*cuStreamDestroy)(CUstream hStream);
    CUresult (*cuStreamSynchronize)(CUstream hStream);

    CUresult (*cuMemAlloc)(CUdeviceptr *dptr, size_t bytesize);
    CUresult (*cuMemFree)(CUdeviceptr dptr);
    CUresult (*cuMemAllocHost)(void **pp, size_t bytesize);
    CUresult (*cuMemFreeHost)(void *p);
    CUresult (*cuMemAllocManaged)(CUdeviceptr *dptr, size_t bytesize, unsigned int flags);

    CUresult (*cuMemcpyDtoDAsync)(CUdeviceptr dst, CUdeviceptr src, size_t bytes, CUstream stream);
    CUresult (*cuMemcpyHtoDAsync)(CUdeviceptr dst, const void *src, size_t bytes, CUstream stream);
    CUresult (*cuMemcpyDtoHAsync)(void *dst, CUdeviceptr src, size_t bytes, CUstream stream);
    CUresult (*cuMemcpyPeerAsync)(
        CUdeviceptr dstDevice,
        CUcontext dstContext,
        CUdeviceptr srcDevice,
        CUcontext srcContext,
        size_t byteCount,
        CUstream hStream
    );

    CUresult (*cuModuleLoadData)(CUmodule *module, const void *image);
    CUresult (*cuModuleUnload)(CUmodule hmod);
    CUresult (*cuModuleGetFunction)(CUfunction *hfunc, CUmodule hmod, const char *name);
    CUresult (*cuFuncGetAttribute)(int *pi, int attrib, CUfunction hfunc);
    CUresult (*cuLaunchKernel)(
        CUfunction f,
        unsigned int gridDimX, unsigned int gridDimY, unsigned int gridDimZ,
        unsigned int blockDimX, unsigned int blockDimY, unsigned int blockDimZ,
        unsigned int sharedMemBytes,
        CUstream hStream,
        void **kernelParams,
        void **extra
    );

    CUresult (*cuEventCreate)(CUevent *phEvent, unsigned int flags);
    CUresult (*cuEventDestroy)(CUevent hEvent);
    CUresult (*cuEventRecord)(CUevent hEvent, CUstream hStream);
    CUresult (*cuStreamWaitEvent)(CUstream hStream, CUevent hEvent, unsigned int flags);
    CUresult (*cuEventSynchronize)(CUevent hEvent);
    CUresult (*cuEventQuery)(CUevent hEvent);
    CUresult (*cuEventElapsedTime)(float *pMilliseconds, CUevent hStart, CUevent hEnd);

    CUresult (*cuDeviceCanAccessPeer)(int *canAccessPeer, CUdevice dev, CUdevice peerDev);
    CUresult (*cuCtxEnablePeerAccess)(CUcontext peerContext, unsigned int flags);

    CUresult (*cuGetErrorString)(CUresult error, const char **pStr);
} CudaApi;

typedef struct {
    void *lib;
    int ready;
    int failed;

    nvrtcResult (*nvrtcCreateProgram)(
        nvrtcProgram *prog,
        const char *src,
        const char *name,
        int numHeaders,
        const char **headers,
        const char **includeNames
    );
    nvrtcResult (*nvrtcDestroyProgram)(nvrtcProgram *prog);
    nvrtcResult (*nvrtcCompileProgram)(nvrtcProgram prog, int numOptions, const char *const *options);
    nvrtcResult (*nvrtcGetPTXSize)(nvrtcProgram prog, size_t *ptxSizeRet);
    nvrtcResult (*nvrtcGetPTX)(nvrtcProgram prog, char *ptx);
    nvrtcResult (*nvrtcGetProgramLogSize)(nvrtcProgram prog, size_t *logSizeRet);
    nvrtcResult (*nvrtcGetProgramLog)(nvrtcProgram prog, char *log);
} NvrtcApi;

static CudaApi g_cu;
static NvrtcApi g_nvrtc;
static int g_cu_lock = 0;
static int g_nvrtc_lock = 0;

static void spin_lock(int *lock) {
    while (__sync_lock_test_and_set(lock, 1)) {
        /* 极短初始化临界区 */
    }
}

static void spin_unlock(int *lock) {
    __sync_lock_release(lock);
}

static void *load_sym(void *lib, const char *primary, const char *fallback) {
    void *sym = dlsym(lib, primary);
    if (!sym && fallback) {
        sym = dlsym(lib, fallback);
    }
    return sym;
}

static void *load_sym_checked(void *lib, const char *primary, const char *fallback, int *missing) {
    void *sym = load_sym(lib, primary, fallback);
    if (!sym) {
        *missing = 1;
    }
    return sym;
}

/* dlsym void* -> 函数指针（遵循 ISO C -Wpedantic/-Werror） */
#define LOAD_REQ(table, lib, field, primary, fallback, missing) \
    do { \
        void *_p = load_sym_checked((lib), (primary), (fallback), &(missing)); \
        memcpy(&(table).field, &_p, sizeof(_p)); \
    } while (0)

#define LOAD_OPT(table, lib, field, primary, fallback) \
    do { \
        void *_p = load_sym((lib), (primary), (fallback)); \
        memcpy(&(table).field, &_p, sizeof(_p)); \
    } while (0)

static const char *cuda_err_str(CUresult r) {
    const char *s = NULL;
    if (g_cu.cuGetErrorString && g_cu.cuGetErrorString(r, &s) == CUDA_SUCCESS && s) {
        return s;
    }
    return "unknown CUDA error";
}

static int ensure_cuda_loaded(void) {
    if (__atomic_load_n(&g_cu.ready, __ATOMIC_ACQUIRE)) return 1;
    if (__atomic_load_n(&g_cu.failed, __ATOMIC_ACQUIRE)) return 0;

    spin_lock(&g_cu_lock);
    if (g_cu.ready) {
        spin_unlock(&g_cu_lock);
        return 1;
    }
    if (g_cu.failed) {
        spin_unlock(&g_cu_lock);
        return 0;
    }

    void *lib = dlopen("libcuda.so.1", RTLD_LAZY);
    if (!lib) {
        g_cu.failed = 1;
        spin_unlock(&g_cu_lock);
        return 0;
    }

    int missing = 0;
    LOAD_REQ(g_cu, lib, cuInit, "cuInit", NULL, missing);
    LOAD_REQ(g_cu, lib, cuDeviceGetCount, "cuDeviceGetCount", NULL, missing);
    LOAD_REQ(g_cu, lib, cuDeviceGet, "cuDeviceGet", NULL, missing);
    LOAD_REQ(g_cu, lib, cuDevicePrimaryCtxRetain, "cuDevicePrimaryCtxRetain", NULL, missing);
    LOAD_OPT(g_cu, lib, cuDevicePrimaryCtxRelease, "cuDevicePrimaryCtxRelease_v2", "cuDevicePrimaryCtxRelease");
    LOAD_REQ(g_cu, lib, cuCtxSetCurrent, "cuCtxSetCurrent", NULL, missing);
    LOAD_REQ(g_cu, lib, cuDeviceGetName, "cuDeviceGetName", NULL, missing);
    LOAD_REQ(g_cu, lib, cuDeviceGetAttribute, "cuDeviceGetAttribute", NULL, missing);
    LOAD_REQ(g_cu, lib, cuDeviceTotalMem, "cuDeviceTotalMem_v2", "cuDeviceTotalMem", missing);

    LOAD_REQ(g_cu, lib, cuStreamCreate, "cuStreamCreate", NULL, missing);
    LOAD_REQ(g_cu, lib, cuStreamDestroy, "cuStreamDestroy_v2", "cuStreamDestroy", missing);
    LOAD_REQ(g_cu, lib, cuStreamSynchronize, "cuStreamSynchronize", NULL, missing);

    LOAD_REQ(g_cu, lib, cuMemAlloc, "cuMemAlloc_v2", "cuMemAlloc", missing);
    LOAD_REQ(g_cu, lib, cuMemFree, "cuMemFree_v2", "cuMemFree", missing);
    LOAD_REQ(g_cu, lib, cuMemAllocHost, "cuMemAllocHost_v2", "cuMemAllocHost", missing);
    LOAD_REQ(g_cu, lib, cuMemFreeHost, "cuMemFreeHost", NULL, missing);
    LOAD_REQ(g_cu, lib, cuMemAllocManaged, "cuMemAllocManaged", NULL, missing);

    LOAD_REQ(g_cu, lib, cuMemcpyDtoDAsync, "cuMemcpyDtoDAsync_v2", "cuMemcpyDtoDAsync", missing);
    LOAD_REQ(g_cu, lib, cuMemcpyHtoDAsync, "cuMemcpyHtoDAsync_v2", "cuMemcpyHtoDAsync", missing);
    LOAD_REQ(g_cu, lib, cuMemcpyDtoHAsync, "cuMemcpyDtoHAsync_v2", "cuMemcpyDtoHAsync", missing);
    LOAD_REQ(g_cu, lib, cuMemcpyPeerAsync, "cuMemcpyPeerAsync", NULL, missing);

    LOAD_REQ(g_cu, lib, cuModuleLoadData, "cuModuleLoadData", NULL, missing);
    LOAD_REQ(g_cu, lib, cuModuleUnload, "cuModuleUnload", NULL, missing);
    LOAD_REQ(g_cu, lib, cuModuleGetFunction, "cuModuleGetFunction", NULL, missing);
    LOAD_REQ(g_cu, lib, cuFuncGetAttribute, "cuFuncGetAttribute", NULL, missing);
    LOAD_REQ(g_cu, lib, cuLaunchKernel, "cuLaunchKernel", NULL, missing);

    LOAD_REQ(g_cu, lib, cuEventCreate, "cuEventCreate", NULL, missing);
    LOAD_REQ(g_cu, lib, cuEventDestroy, "cuEventDestroy_v2", "cuEventDestroy", missing);
    LOAD_REQ(g_cu, lib, cuEventRecord, "cuEventRecord", NULL, missing);
    LOAD_REQ(g_cu, lib, cuStreamWaitEvent, "cuStreamWaitEvent", NULL, missing);
    LOAD_REQ(g_cu, lib, cuEventSynchronize, "cuEventSynchronize", NULL, missing);
    LOAD_REQ(g_cu, lib, cuEventQuery, "cuEventQuery", NULL, missing);
    LOAD_OPT(g_cu, lib, cuEventElapsedTime, "cuEventElapsedTime_v2", "cuEventElapsedTime");

    LOAD_REQ(g_cu, lib, cuDeviceCanAccessPeer, "cuDeviceCanAccessPeer", NULL, missing);
    LOAD_REQ(g_cu, lib, cuCtxEnablePeerAccess, "cuCtxEnablePeerAccess", NULL, missing);

    LOAD_OPT(g_cu, lib, cuGetErrorString, "cuGetErrorString", NULL);

    if (missing) {
        dlclose(lib);
        memset(&g_cu, 0, sizeof(g_cu));
        g_cu.failed = 1;
        spin_unlock(&g_cu_lock);
        return 0;
    }

    CUresult init_res = g_cu.cuInit(0);
    if (init_res != CUDA_SUCCESS) {
        dlclose(lib);
        memset(&g_cu, 0, sizeof(g_cu));
        g_cu.failed = 1;
        spin_unlock(&g_cu_lock);
        return 0;
    }

    g_cu.lib = lib;
    __atomic_store_n(&g_cu.ready, 1, __ATOMIC_RELEASE);
    spin_unlock(&g_cu_lock);
    return 1;
}

static int ensure_nvrtc_loaded(void) {
    if (__atomic_load_n(&g_nvrtc.ready, __ATOMIC_ACQUIRE)) return 1;
    if (__atomic_load_n(&g_nvrtc.failed, __ATOMIC_ACQUIRE)) return 0;

    spin_lock(&g_nvrtc_lock);
    if (g_nvrtc.ready) {
        spin_unlock(&g_nvrtc_lock);
        return 1;
    }
    if (g_nvrtc.failed) {
        spin_unlock(&g_nvrtc_lock);
        return 0;
    }

    static const char *const candidates[] = {
        "libnvrtc.so",
        "libnvrtc.so.12",
        "libnvrtc.so.11.2",
        NULL
    };
    void *lib = NULL;
    for (int i = 0; candidates[i] != NULL; i++) {
        lib = dlopen(candidates[i], RTLD_LAZY);
        if (lib) break;
    }
    if (!lib) {
        g_nvrtc.failed = 1;
        spin_unlock(&g_nvrtc_lock);
        return 0;
    }

    int missing = 0;
    LOAD_REQ(g_nvrtc, lib, nvrtcCreateProgram, "nvrtcCreateProgram", NULL, missing);
    LOAD_REQ(g_nvrtc, lib, nvrtcDestroyProgram, "nvrtcDestroyProgram", NULL, missing);
    LOAD_REQ(g_nvrtc, lib, nvrtcCompileProgram, "nvrtcCompileProgram", NULL, missing);
    LOAD_REQ(g_nvrtc, lib, nvrtcGetPTXSize, "nvrtcGetPTXSize", NULL, missing);
    LOAD_REQ(g_nvrtc, lib, nvrtcGetPTX, "nvrtcGetPTX", NULL, missing);
    LOAD_REQ(g_nvrtc, lib, nvrtcGetProgramLogSize, "nvrtcGetProgramLogSize", NULL, missing);
    LOAD_REQ(g_nvrtc, lib, nvrtcGetProgramLog, "nvrtcGetProgramLog", NULL, missing);

    if (missing) {
        dlclose(lib);
        memset(&g_nvrtc, 0, sizeof(g_nvrtc));
        g_nvrtc.failed = 1;
        spin_unlock(&g_nvrtc_lock);
        return 0;
    }

    g_nvrtc.lib = lib;
    __atomic_store_n(&g_nvrtc.ready, 1, __ATOMIC_RELEASE);
    spin_unlock(&g_nvrtc_lock);
    return 1;
}

/* ---- 内部对象结构体 ---- */
#define MAX_ARG_SLOTS 32
#define MAX_INLINE_BYTES 256

typedef enum {
    ARG_NONE = 0,
    ARG_BUF = 1,
    ARG_BYTES = 2
} ArgKind;

typedef struct {
    ArgKind kind;
    CUdeviceptr dev_ptr;
    uint8_t data[MAX_INLINE_BYTES];
    int64_t len;
} ArgSlot;

typedef struct {
    CUdevice dev;
    CUcontext ctx;
    int32_t device_id;
    char name[256];
    int unified;
    int64_t total_mem_bytes;
} MioGpuDev;

typedef struct {
    MioGpuDev *dev;
    CUdeviceptr dptr;
    void *hptr;
    int64_t size;
    int32_t mem_mode;
} MioGpuBuf;

typedef struct {
    MioGpuDev *dev;
    CUmodule mod;
} MioGpuMod;

typedef struct {
    MioGpuDev *dev;
    CUfunction fn;
    int32_t max_threads;
} MioGpuKernel;

typedef struct {
    MioGpuDev *dev;
    CUevent event;
    int recorded;
} MioGpuEvent;

#define MAX_PENDING_TRACE_OPS 64

typedef struct {
    CUevent ev_start;
    CUevent ev_end;
    int32_t kind;
    int32_t device_id;
    uint64_t stream_id;
    uint64_t op_id;
    uint64_t submit_ns;
    uint64_t bytes;
} PendingTraceOp;

typedef struct {
    MioGpuDev *dev;
    CUstream stream;
    ArgSlot args[MAX_ARG_SLOTS];
    uint32_t active_mask;
    uint64_t stream_id;
    PendingTraceOp pending[MAX_PENDING_TRACE_OPS];
    int pending_count;
} MioGpuStream;

static void stream_trace_drain(MioGpuStream *s, int wait_all) {
    if (s->pending_count <= 0) return;
    void *trace_user = NULL;
    MioGpuTraceSink sink = trace_get_sink(&trace_user);
    int keep = 0;
    for (int i = 0; i < s->pending_count; i++) {
        PendingTraceOp *op = &s->pending[i];
        int done = 0;
        if (wait_all) {
            g_cu.cuEventSynchronize(op->ev_end);
            done = 1;
        } else if (g_cu.cuEventQuery(op->ev_end) == CUDA_SUCCESS) {
            done = 1;
        }
        if (!done) {
            if (keep != i) s->pending[keep] = *op;
            keep++;
            continue;
        }
        if (sink) {
            uint64_t start_ns = op->submit_ns;
            uint64_t end_ns = op->submit_ns;
            if (g_cu.cuEventElapsedTime) {
                float ms = 0.0f;
                if (g_cu.cuEventElapsedTime(&ms, op->ev_start, op->ev_end) == CUDA_SUCCESS && ms >= 0.0f) {
                    end_ns = op->submit_ns + (uint64_t)((double)ms * 1e6);
                }
            }
            trace_emit_now(sink, trace_user, op->kind, op->device_id, op->stream_id,
                           op->op_id, op->submit_ns, start_ns, end_ns, op->bytes);
        }
        g_cu.cuEventDestroy(op->ev_start);
        g_cu.cuEventDestroy(op->ev_end);
    }
    s->pending_count = keep;
}

static void stream_trace_begin(MioGpuStream *s, CUevent *ev_start, uint64_t *submit_ns) {
    *ev_start = NULL;
    *submit_ns = 0;
    if (!__atomic_load_n(&g_trace_sink, __ATOMIC_RELAXED)) return;
    if (s->pending_count >= MAX_PENDING_TRACE_OPS) {
        stream_trace_drain(s, 0);
        if (s->pending_count >= MAX_PENDING_TRACE_OPS) {
            stream_trace_drain(s, 1);
        }
    }
    CUevent ev = NULL;
    if (g_cu.cuEventCreate(&ev, 0u) == CUDA_SUCCESS && ev) {
        if (g_cu.cuEventRecord(ev, s->stream) == CUDA_SUCCESS) {
            *ev_start = ev;
            *submit_ns = now_monotonic_ns();
        } else {
            g_cu.cuEventDestroy(ev);
        }
    }
}

static void stream_trace_end(MioGpuStream *s, int32_t kind, CUevent ev_start, uint64_t submit_ns, uint64_t bytes) {
    if (!ev_start) return;
    CUevent ev_end = NULL;
    if (g_cu.cuEventCreate(&ev_end, 0u) != CUDA_SUCCESS || !ev_end) {
        g_cu.cuEventDestroy(ev_start);
        return;
    }
    if (g_cu.cuEventRecord(ev_end, s->stream) != CUDA_SUCCESS) {
        g_cu.cuEventDestroy(ev_start);
        g_cu.cuEventDestroy(ev_end);
        return;
    }
    PendingTraceOp *op = &s->pending[s->pending_count++];
    op->ev_start = ev_start;
    op->ev_end = ev_end;
    op->kind = kind;
    op->device_id = s->dev->device_id;
    op->stream_id = s->stream_id;
    op->op_id = trace_next_op_id();
    op->submit_ns = submit_ns;
    op->bytes = bytes;
}

static int32_t set_dev_ctx(MioGpuDev *d) {
    if (!d) return GPU_ERR_ARG;
    CUresult r = g_cu.cuCtxSetCurrent(d->ctx);
    return (r == CUDA_SUCCESS) ? GPU_OK : GPU_ERR_RUNTIME;
}

static int32_t map_cu_err(CUresult r) {
    if (r == CUDA_SUCCESS) return GPU_OK;
    if (r == 2) return GPU_ERR_OOM; /* CUDA_ERROR_OUT_OF_MEMORY */
    if (r == 1) return GPU_ERR_ARG; /* CUDA_ERROR_INVALID_VALUE */
    return GPU_ERR_RUNTIME;
}

/* ---- 1. Device / Context ---- */
int32_t mio_gpu_device_count(void) {
    if (!ensure_cuda_loaded()) return 0;
    int count = 0;
    if (g_cu.cuDeviceGetCount(&count) != CUDA_SUCCESS || count < 0) {
        return 0;
    }
    return (int32_t)count;
}

void *mio_gpu_device_create(int32_t index) {
    if (!ensure_cuda_loaded() || index < 0) return NULL;
    int count = 0;
    if (g_cu.cuDeviceGetCount(&count) != CUDA_SUCCESS || index >= count) {
        return NULL;
    }

    CUdevice dev = 0;
    if (g_cu.cuDeviceGet(&dev, (int)index) != CUDA_SUCCESS) {
        return NULL;
    }

    CUcontext ctx = NULL;
    CUresult r = g_cu.cuDevicePrimaryCtxRetain(&ctx, dev);
    if (r != CUDA_SUCCESS || !ctx) {
        fprintf(stderr, "mio_gpu_device_create: cuDevicePrimaryCtxRetain failed: %s\n", cuda_err_str(r));
        return NULL;
    }

    r = g_cu.cuCtxSetCurrent(ctx);
    if (r != CUDA_SUCCESS) {
        if (g_cu.cuDevicePrimaryCtxRelease) g_cu.cuDevicePrimaryCtxRelease(dev);
        return NULL;
    }

    MioGpuDev *out = (MioGpuDev *)calloc(1, sizeof(MioGpuDev));
    if (!out) {
        if (g_cu.cuDevicePrimaryCtxRelease) g_cu.cuDevicePrimaryCtxRelease(dev);
        return NULL;
    }

    out->dev = dev;
    out->ctx = ctx;
    out->device_id = index;

    if (g_cu.cuDeviceGetName(out->name, (int)sizeof(out->name), dev) != CUDA_SUCCESS) {
        snprintf(out->name, sizeof(out->name), "CUDA Device %d", (int)index);
    }
    out->name[sizeof(out->name) - 1] = '\0';

    int unified = 0;
    /* 查询物理集成内存（Jetson/iGPU），而非 UVA 虚拟地址统一（独立显卡 UVA 也为 1） */
    if (g_cu.cuDeviceGetAttribute(&unified, CU_DEVICE_ATTRIBUTE_INTEGRATED, dev) == CUDA_SUCCESS) {
        out->unified = unified ? 1 : 0;
    }

    size_t total_mem = 0;
    if (g_cu.cuDeviceTotalMem(&total_mem, dev) == CUDA_SUCCESS) {
        out->total_mem_bytes = (int64_t)total_mem;
    }

    return out;
}

void mio_gpu_device_destroy(void *dev_ptr) {
    if (!dev_ptr) return;
    MioGpuDev *d = (MioGpuDev *)dev_ptr;
    if (g_cu.ready && g_cu.cuDevicePrimaryCtxRelease) {
        g_cu.cuDevicePrimaryCtxRelease(d->dev);
    }
    free(d);
}

int32_t mio_gpu_device_backend(void *dev_ptr) {
    return dev_ptr ? GPU_BACKEND_CUDA : GPU_BACKEND_NONE;
}

bool mio_gpu_device_is_unified(void *dev_ptr) {
    if (!dev_ptr) return false;
    return ((MioGpuDev *)dev_ptr)->unified ? true : false;
}

int64_t mio_gpu_device_name(void *dev_ptr, uint8_t *out, int64_t cap) {
    if (!dev_ptr || !out || cap <= 0) return GPU_ERR_ARG;
    MioGpuDev *d = (MioGpuDev *)dev_ptr;
    int64_t len = (int64_t)strlen(d->name);
    int64_t copy_n = len < cap ? len : cap;
    memcpy(out, d->name, (size_t)copy_n);
    return copy_n;
}

/* ---- 2. Stream / Queue ---- */
void *mio_gpu_stream_create(void *dev_ptr) {
    if (!dev_ptr || !ensure_cuda_loaded()) return NULL;
    MioGpuDev *d = (MioGpuDev *)dev_ptr;
    if (set_dev_ctx(d) != GPU_OK) return NULL;

    CUstream stream = NULL;
    CUresult r = g_cu.cuStreamCreate(&stream, CU_STREAM_NON_BLOCKING);
    if (r != CUDA_SUCCESS || !stream) {
        fprintf(stderr, "mio_gpu_stream_create: %s\n", cuda_err_str(r));
        return NULL;
    }

    MioGpuStream *s = (MioGpuStream *)calloc(1, sizeof(MioGpuStream));
    if (!s) {
        g_cu.cuStreamDestroy(stream);
        return NULL;
    }
    s->dev = d;
    s->stream = stream;
    s->stream_id = __atomic_fetch_add(&g_trace_stream_seq, 1ULL, __ATOMIC_RELAXED);
    return s;
}

void mio_gpu_stream_destroy(void *stream_ptr) {
    if (!stream_ptr) return;
    MioGpuStream *s = (MioGpuStream *)stream_ptr;
    if (g_cu.ready && s->stream) {
        set_dev_ctx(s->dev);
        g_cu.cuStreamSynchronize(s->stream);
        stream_trace_drain(s, 1);
        g_cu.cuStreamDestroy(s->stream);
    }
    free(s);
}

int32_t mio_gpu_stream_flush(void *stream_ptr) {
    if (!stream_ptr) return GPU_ERR_ARG;
    /* CUDA 异步入队即提交，无需显式 flush */
    return GPU_OK;
}

int32_t mio_gpu_stream_sync(void *stream_ptr) {
    if (!stream_ptr) return GPU_ERR_ARG;
    MioGpuStream *s = (MioGpuStream *)stream_ptr;
    if (set_dev_ctx(s->dev) != GPU_OK) return GPU_ERR_RUNTIME;
    void *trace_user = NULL;
    MioGpuTraceSink sink = trace_get_sink(&trace_user);
    if (!sink && s->pending_count == 0) {
        return map_cu_err(g_cu.cuStreamSynchronize(s->stream));
    }
    uint64_t t0 = sink ? now_monotonic_ns() : 0;
    CUresult r = g_cu.cuStreamSynchronize(s->stream);
    if (s->pending_count > 0) {
        stream_trace_drain(s, 1);
    }
    if (sink) {
        uint64_t t1 = now_monotonic_ns();
        trace_emit_now(sink, trace_user, MIO_GPU_TRACE_CPU_SYNC, s->dev->device_id, s->stream_id,
                       trace_next_op_id(), t0, t0, t1, 0);
    }
    return map_cu_err(r);
}

/* ---- 3. Persistent Buffer & Async DMA ---- */
void *mio_gpu_buf_alloc(void *dev_ptr, int64_t bytes, int32_t mem_mode) {
    if (!dev_ptr || bytes <= 0 || !ensure_cuda_loaded()) return NULL;
    MioGpuDev *d = (MioGpuDev *)dev_ptr;
    if (set_dev_ctx(d) != GPU_OK) return NULL;

    CUdeviceptr dptr = 0;
    void *hptr = NULL;
    CUresult r = CUDA_SUCCESS;

    if (mem_mode == GPU_MEM_DEVICE) {
        r = g_cu.cuMemAlloc(&dptr, (size_t)bytes);
    } else if (mem_mode == GPU_MEM_PINNED) {
        r = g_cu.cuMemAllocHost(&hptr, (size_t)bytes);
    } else if (mem_mode == GPU_MEM_SHARED) {
        r = g_cu.cuMemAllocManaged(&dptr, (size_t)bytes, CU_MEM_ATTACH_GLOBAL);
        if (r == CUDA_SUCCESS) {
            hptr = (void *)(uintptr_t)dptr;
        }
    } else {
        return NULL;
    }

    if (r != CUDA_SUCCESS) {
        fprintf(stderr, "mio_gpu_buf_alloc(mode=%d, bytes=%lld): %s\n",
                (int)mem_mode, (long long)bytes, cuda_err_str(r));
        return NULL;
    }

    MioGpuBuf *out = (MioGpuBuf *)calloc(1, sizeof(MioGpuBuf));
    if (!out) {
        if (mem_mode == GPU_MEM_PINNED) {
            g_cu.cuMemFreeHost(hptr);
        } else {
            g_cu.cuMemFree(dptr);
        }
        return NULL;
    }

    out->dev = d;
    out->dptr = dptr;
    out->hptr = hptr;
    out->size = bytes;
    out->mem_mode = mem_mode;
    return out;
}

void mio_gpu_buf_free(void *buf_ptr) {
    if (!buf_ptr) return;
    MioGpuBuf *b = (MioGpuBuf *)buf_ptr;
    if (g_cu.ready) {
        set_dev_ctx(b->dev);
        if (b->mem_mode == GPU_MEM_PINNED) {
            if (b->hptr) g_cu.cuMemFreeHost(b->hptr);
        } else {
            if (b->dptr) g_cu.cuMemFree(b->dptr);
        }
    }
    free(b);
}

void *mio_gpu_buf_host_ptr(void *buf_ptr) {
    if (!buf_ptr) return NULL;
    MioGpuBuf *b = (MioGpuBuf *)buf_ptr;
    if (b->mem_mode == GPU_MEM_DEVICE) {
        return NULL;
    }
    return b->hptr;
}

int64_t mio_gpu_buf_size(void *buf_ptr) {
    if (!buf_ptr) return 0;
    return ((MioGpuBuf *)buf_ptr)->size;
}

int32_t mio_gpu_copy_async(void *stream_ptr, void *dst_ptr, int64_t dst_off, void *src_ptr, int64_t src_off, int64_t bytes) {
    if (!stream_ptr || !dst_ptr || !src_ptr || bytes <= 0 || dst_off < 0 || src_off < 0) {
        return GPU_ERR_ARG;
    }
    MioGpuStream *s = (MioGpuStream *)stream_ptr;
    MioGpuBuf *dst = (MioGpuBuf *)dst_ptr;
    MioGpuBuf *src = (MioGpuBuf *)src_ptr;
    if (dst_off + bytes > dst->size || src_off + bytes > src->size) {
        return GPU_ERR_ARG;
    }
    if (set_dev_ctx(s->dev) != GPU_OK) return GPU_ERR_RUNTIME;

    int dst_pinned = (dst->mem_mode == GPU_MEM_PINNED);
    int src_pinned = (src->mem_mode == GPU_MEM_PINNED);
    CUresult r = CUDA_SUCCESS;
    CUevent ev_start = NULL;
    uint64_t submit_ns = 0;

    if (!dst_pinned && !src_pinned) {
        stream_trace_begin(s, &ev_start, &submit_ns);
        r = g_cu.cuMemcpyDtoDAsync(
            dst->dptr + (CUdeviceptr)dst_off,
            src->dptr + (CUdeviceptr)src_off,
            (size_t)bytes,
            s->stream
        );
        if (r == CUDA_SUCCESS) stream_trace_end(s, MIO_GPU_TRACE_COPY_D2D, ev_start, submit_ns, (uint64_t)bytes);
        else if (ev_start) g_cu.cuEventDestroy(ev_start);
    } else if (!dst_pinned && src_pinned) {
        stream_trace_begin(s, &ev_start, &submit_ns);
        r = g_cu.cuMemcpyHtoDAsync(
            dst->dptr + (CUdeviceptr)dst_off,
            (const uint8_t *)src->hptr + src_off,
            (size_t)bytes,
            s->stream
        );
        if (r == CUDA_SUCCESS) stream_trace_end(s, MIO_GPU_TRACE_COPY_H2D, ev_start, submit_ns, (uint64_t)bytes);
        else if (ev_start) g_cu.cuEventDestroy(ev_start);
    } else if (dst_pinned && !src_pinned) {
        stream_trace_begin(s, &ev_start, &submit_ns);
        r = g_cu.cuMemcpyDtoHAsync(
            (uint8_t *)dst->hptr + dst_off,
            src->dptr + (CUdeviceptr)src_off,
            (size_t)bytes,
            s->stream
        );
        if (r == CUDA_SUCCESS) stream_trace_end(s, MIO_GPU_TRACE_COPY_D2H, ev_start, submit_ns, (uint64_t)bytes);
        else if (ev_start) g_cu.cuEventDestroy(ev_start);
    } else {
        memcpy((uint8_t *)dst->hptr + dst_off, (const uint8_t *)src->hptr + src_off, (size_t)bytes);
        return GPU_OK;
    }

    return map_cu_err(r);
}

int32_t mio_gpu_copy_h2d_async(void *stream_ptr, void *dst_ptr, int64_t dst_off, const uint8_t *src, int64_t bytes) {
    if (!stream_ptr || !dst_ptr || !src || bytes <= 0 || dst_off < 0) {
        return GPU_ERR_ARG;
    }
    MioGpuStream *s = (MioGpuStream *)stream_ptr;
    MioGpuBuf *dst = (MioGpuBuf *)dst_ptr;
    if (dst_off + bytes > dst->size) return GPU_ERR_ARG;

    if (dst->mem_mode == GPU_MEM_PINNED) {
        memcpy((uint8_t *)dst->hptr + dst_off, src, (size_t)bytes);
        return GPU_OK;
    }
    if (set_dev_ctx(s->dev) != GPU_OK) return GPU_ERR_RUNTIME;
    CUevent ev_start = NULL;
    uint64_t submit_ns = 0;
    stream_trace_begin(s, &ev_start, &submit_ns);
    CUresult r = g_cu.cuMemcpyHtoDAsync(
        dst->dptr + (CUdeviceptr)dst_off,
        src,
        (size_t)bytes,
        s->stream
    );
    if (r == CUDA_SUCCESS) stream_trace_end(s, MIO_GPU_TRACE_COPY_H2D, ev_start, submit_ns, (uint64_t)bytes);
    else if (ev_start) g_cu.cuEventDestroy(ev_start);
    return map_cu_err(r);
}

int32_t mio_gpu_copy_d2h_async(void *stream_ptr, uint8_t *dst, void *src_ptr, int64_t src_off, int64_t bytes) {
    if (!stream_ptr || !dst || !src_ptr || bytes <= 0 || src_off < 0) {
        return GPU_ERR_ARG;
    }
    MioGpuStream *s = (MioGpuStream *)stream_ptr;
    MioGpuBuf *src = (MioGpuBuf *)src_ptr;
    if (src_off + bytes > src->size) return GPU_ERR_ARG;

    if (src->mem_mode == GPU_MEM_PINNED) {
        int32_t rc = mio_gpu_stream_sync(stream_ptr);
        if (rc != GPU_OK) return rc;
        memcpy(dst, (const uint8_t *)src->hptr + src_off, (size_t)bytes);
        return GPU_OK;
    }
    if (set_dev_ctx(s->dev) != GPU_OK) return GPU_ERR_RUNTIME;
    CUevent ev_start = NULL;
    uint64_t submit_ns = 0;
    stream_trace_begin(s, &ev_start, &submit_ns);
    CUresult r = g_cu.cuMemcpyDtoHAsync(
        dst,
        src->dptr + (CUdeviceptr)src_off,
        (size_t)bytes,
        s->stream
    );
    if (r == CUDA_SUCCESS) stream_trace_end(s, MIO_GPU_TRACE_COPY_D2H, ev_start, submit_ns, (uint64_t)bytes);
    else if (ev_start) g_cu.cuEventDestroy(ev_start);
    return map_cu_err(r);
}

/* ---- 4. Module / Kernel ---- */
static char *compile_cuda_source_to_ptx(const uint8_t *source, int64_t len, int32_t *err_out) {
    if (!ensure_nvrtc_loaded()) {
        if (err_out) *err_out = GPU_ERR_UNSUPPORTED;
        fprintf(stderr, "mio_gpu_module_load: libnvrtc not found (GPU_ERR_UNSUPPORTED); pass PTX/cubin with is_binary=true\n");
        return NULL;
    }

    char *src_z = (char *)malloc((size_t)len + 1);
    if (!src_z) {
        if (err_out) *err_out = GPU_ERR_OOM;
        return NULL;
    }
    memcpy(src_z, source, (size_t)len);
    src_z[len] = '\0';

    nvrtcProgram prog = NULL;
    nvrtcResult nr = g_nvrtc.nvrtcCreateProgram(&prog, src_z, "mio_kernel.cu", 0, NULL, NULL);
    free(src_z);
    if (nr != NVRTC_SUCCESS || !prog) {
        if (err_out) *err_out = GPU_ERR_COMPILE;
        return NULL;
    }

    nr = g_nvrtc.nvrtcCompileProgram(prog, 0, NULL);
    if (nr != NVRTC_SUCCESS) {
        size_t log_sz = 0;
        if (g_nvrtc.nvrtcGetProgramLogSize(prog, &log_sz) == NVRTC_SUCCESS && log_sz > 1) {
            char *log = (char *)malloc(log_sz);
            if (log) {
                if (g_nvrtc.nvrtcGetProgramLog(prog, log) == NVRTC_SUCCESS) {
                    fprintf(stderr, "mio_gpu_module_load NVRTC compile error:\n%s\n", log);
                }
                free(log);
            }
        }
        g_nvrtc.nvrtcDestroyProgram(&prog);
        if (err_out) *err_out = GPU_ERR_COMPILE;
        return NULL;
    }

    size_t ptx_sz = 0;
    if (g_nvrtc.nvrtcGetPTXSize(prog, &ptx_sz) != NVRTC_SUCCESS || ptx_sz == 0) {
        g_nvrtc.nvrtcDestroyProgram(&prog);
        if (err_out) *err_out = GPU_ERR_COMPILE;
        return NULL;
    }

    char *ptx = (char *)malloc(ptx_sz + 1);
    if (!ptx) {
        g_nvrtc.nvrtcDestroyProgram(&prog);
        if (err_out) *err_out = GPU_ERR_OOM;
        return NULL;
    }

    nr = g_nvrtc.nvrtcGetPTX(prog, ptx);
    g_nvrtc.nvrtcDestroyProgram(&prog);
    if (nr != NVRTC_SUCCESS) {
        free(ptx);
        if (err_out) *err_out = GPU_ERR_COMPILE;
        return NULL;
    }
    ptx[ptx_sz] = '\0';
    if (err_out) *err_out = GPU_OK;
    return ptx;
}

void *mio_gpu_module_load(void *dev_ptr, const uint8_t *source, int64_t len, bool is_binary) {
    if (!dev_ptr || !source || len <= 0 || !ensure_cuda_loaded()) return NULL;
    MioGpuDev *d = (MioGpuDev *)dev_ptr;
    if (set_dev_ctx(d) != GPU_OK) return NULL;

    char *owned_ptx = NULL;
    const void *image = source;

    if (!is_binary) {
        int32_t err = GPU_OK;
        owned_ptx = compile_cuda_source_to_ptx(source, len, &err);
        if (!owned_ptx) {
            (void)err;
            return NULL;
        }
        image = owned_ptx;
    } else if (source[len - 1] != '\0') {
        /* 仅当传入的是 PTX 文本且未带 NUL 结尾时补结尾，避免 cubin 被改写 */
        if (len >= 4 && source[0] == 0x7f && source[1] == 'E' && source[2] == 'L' && source[3] == 'F') {
            image = source;
        } else {
            owned_ptx = (char *)malloc((size_t)len + 1);
            if (!owned_ptx) return NULL;
            memcpy(owned_ptx, source, (size_t)len);
            owned_ptx[len] = '\0';
            image = owned_ptx;
        }
    }

    CUmodule mod = NULL;
    CUresult r = g_cu.cuModuleLoadData(&mod, image);
    free(owned_ptx);
    if (r != CUDA_SUCCESS || !mod) {
        fprintf(stderr, "mio_gpu_module_load: cuModuleLoadData failed: %s\n", cuda_err_str(r));
        return NULL;
    }

    MioGpuMod *m = (MioGpuMod *)calloc(1, sizeof(MioGpuMod));
    if (!m) {
        g_cu.cuModuleUnload(mod);
        return NULL;
    }
    m->dev = d;
    m->mod = mod;
    return m;
}

void mio_gpu_module_free(void *mod_ptr) {
    if (!mod_ptr) return;
    MioGpuMod *m = (MioGpuMod *)mod_ptr;
    if (g_cu.ready && m->mod) {
        set_dev_ctx(m->dev);
        g_cu.cuModuleUnload(m->mod);
    }
    free(m);
}

void *mio_gpu_kernel_get(void *mod_ptr, const uint8_t *entry, int64_t entry_len) {
    if (!mod_ptr || !entry || entry_len <= 0 || !ensure_cuda_loaded()) return NULL;
    MioGpuMod *m = (MioGpuMod *)mod_ptr;
    if (set_dev_ctx(m->dev) != GPU_OK) return NULL;

    char *name = (char *)malloc((size_t)entry_len + 1);
    if (!name) return NULL;
    memcpy(name, entry, (size_t)entry_len);
    name[entry_len] = '\0';

    CUfunction fn = NULL;
    CUresult r = g_cu.cuModuleGetFunction(&fn, m->mod, name);
    if (r != CUDA_SUCCESS || !fn) {
        fprintf(stderr, "mio_gpu_kernel_get: function '%s' failed: %s\n", name, cuda_err_str(r));
        free(name);
        return NULL;
    }
    free(name);

    int max_threads = 0;
    if (g_cu.cuFuncGetAttribute(&max_threads, CU_FUNC_ATTRIBUTE_MAX_THREADS_PER_BLOCK, fn) != CUDA_SUCCESS) {
        max_threads = 1024;
    }

    MioGpuKernel *k = (MioGpuKernel *)calloc(1, sizeof(MioGpuKernel));
    if (!k) return NULL;
    k->dev = m->dev;
    k->fn = fn;
    k->max_threads = (int32_t)max_threads;
    return k;
}

void mio_gpu_kernel_free(void *kernel_ptr) {
    free(kernel_ptr);
}

int32_t mio_gpu_kernel_max_threads(void *kernel_ptr) {
    if (!kernel_ptr) return 0;
    return ((MioGpuKernel *)kernel_ptr)->max_threads;
}

/* ---- 5. Zero-alloc Arg Table + Launch ---- */
void mio_gpu_arg_reset(void *stream_ptr) {
    if (!stream_ptr) return;
    ((MioGpuStream *)stream_ptr)->active_mask = 0;
}

int32_t mio_gpu_arg_buf(void *stream_ptr, int32_t slot, void *buf_ptr, int64_t offset) {
    if (!stream_ptr || !buf_ptr || slot < 0 || slot >= MAX_ARG_SLOTS || offset < 0) {
        return GPU_ERR_ARG;
    }
    MioGpuStream *s = (MioGpuStream *)stream_ptr;
    MioGpuBuf *b = (MioGpuBuf *)buf_ptr;
    if (b->mem_mode == GPU_MEM_PINNED || offset > b->size) {
        return GPU_ERR_ARG;
    }
    ArgSlot *a = &s->args[slot];
    a->kind = ARG_BUF;
    a->dev_ptr = b->dptr + (CUdeviceptr)offset;
    a->len = 0;
    s->active_mask |= (1u << (uint32_t)slot);
    return GPU_OK;
}

int32_t mio_gpu_arg_bytes(void *stream_ptr, int32_t slot, const uint8_t *data, int64_t len) {
    if (!stream_ptr || !data || slot < 0 || slot >= MAX_ARG_SLOTS || len <= 0 || len > MAX_INLINE_BYTES) {
        return GPU_ERR_ARG;
    }
    MioGpuStream *s = (MioGpuStream *)stream_ptr;
    ArgSlot *a = &s->args[slot];
    a->kind = ARG_BYTES;
    a->dev_ptr = 0;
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
    if (!stream_ptr || !kernel_ptr || gx == 0 || gy == 0 || gz == 0 || bx == 0 || by == 0 || bz == 0) {
        return GPU_ERR_ARG;
    }
    MioGpuStream *s = (MioGpuStream *)stream_ptr;
    MioGpuKernel *k = (MioGpuKernel *)kernel_ptr;
    if (set_dev_ctx(s->dev) != GPU_OK) return GPU_ERR_RUNTIME;

    void *params[MAX_ARG_SLOTS];
    int n_params = 0;
    uint32_t mask = s->active_mask;
    for (int32_t slot = 0; slot < MAX_ARG_SLOTS && mask != 0; slot++) {
        uint32_t bit = 1u << (uint32_t)slot;
        if ((mask & bit) == 0) continue;
        mask &= ~bit;
        ArgSlot *a = &s->args[slot];
        if (a->kind == ARG_BUF) {
            params[n_params++] = &a->dev_ptr;
        } else if (a->kind == ARG_BYTES) {
            params[n_params++] = a->data;
        }
    }

    CUevent ev_start = NULL;
    uint64_t submit_ns = 0;
    stream_trace_begin(s, &ev_start, &submit_ns);
    CUresult r = g_cu.cuLaunchKernel(
        k->fn,
        gx, gy, gz,
        bx, by, bz,
        dynamic_smem_bytes,
        s->stream,
        (n_params > 0) ? params : NULL,
        NULL
    );
    if (r == CUDA_SUCCESS) stream_trace_end(s, MIO_GPU_TRACE_KERNEL, ev_start, submit_ns, 0);
    else if (ev_start) g_cu.cuEventDestroy(ev_start);
    return map_cu_err(r);
}

/* ---- 6. Event / Cross-Stream Dependency ---- */
void *mio_gpu_event_create(void *dev_ptr) {
    if (!dev_ptr || !ensure_cuda_loaded()) return NULL;
    MioGpuDev *d = (MioGpuDev *)dev_ptr;
    if (set_dev_ctx(d) != GPU_OK) return NULL;

    CUevent ev = NULL;
    /* 未开启 trace 时保持 CU_EVENT_DISABLE_TIMING，避免无谓的硬件计时开销 */
    unsigned int flags = __atomic_load_n(&g_trace_sink, __ATOMIC_RELAXED)
        ? 0u
        : (unsigned int)CU_EVENT_DISABLE_TIMING;
    CUresult r = g_cu.cuEventCreate(&ev, flags);
    if (r != CUDA_SUCCESS || !ev) {
        fprintf(stderr, "mio_gpu_event_create: %s\n", cuda_err_str(r));
        return NULL;
    }

    MioGpuEvent *out = (MioGpuEvent *)calloc(1, sizeof(MioGpuEvent));
    if (!out) {
        g_cu.cuEventDestroy(ev);
        return NULL;
    }
    out->dev = d;
    out->event = ev;
    out->recorded = 0;
    return out;
}

void mio_gpu_event_destroy(void *ev_ptr) {
    if (!ev_ptr) return;
    MioGpuEvent *ev = (MioGpuEvent *)ev_ptr;
    if (g_cu.ready && ev->event) {
        set_dev_ctx(ev->dev);
        g_cu.cuEventDestroy(ev->event);
    }
    free(ev);
}

int32_t mio_gpu_event_record(void *stream_ptr, void *ev_ptr) {
    if (!stream_ptr || !ev_ptr) return GPU_ERR_ARG;
    MioGpuStream *s = (MioGpuStream *)stream_ptr;
    MioGpuEvent *ev = (MioGpuEvent *)ev_ptr;
    if (set_dev_ctx(s->dev) != GPU_OK) return GPU_ERR_RUNTIME;

    CUresult r = g_cu.cuEventRecord(ev->event, s->stream);
    if (r == CUDA_SUCCESS) {
        ev->recorded = 1;
        void *trace_user = NULL;
        MioGpuTraceSink sink = trace_get_sink(&trace_user);
        if (sink) {
            uint64_t t = now_monotonic_ns();
            trace_emit_now(sink, trace_user, MIO_GPU_TRACE_EVENT_RECORD, s->dev->device_id, s->stream_id,
                           trace_next_op_id(), t, 0, 0, 0);
        }
    }
    return map_cu_err(r);
}

int32_t mio_gpu_stream_wait_event(void *stream_ptr, void *ev_ptr) {
    if (!stream_ptr || !ev_ptr) return GPU_ERR_ARG;
    MioGpuStream *s = (MioGpuStream *)stream_ptr;
    MioGpuEvent *ev = (MioGpuEvent *)ev_ptr;
    if (!ev->recorded) return GPU_OK;
    if (set_dev_ctx(s->dev) != GPU_OK) return GPU_ERR_RUNTIME;
    CUresult r = g_cu.cuStreamWaitEvent(s->stream, ev->event, 0);
    if (r == CUDA_SUCCESS) {
        void *trace_user = NULL;
        MioGpuTraceSink sink = trace_get_sink(&trace_user);
        if (sink) {
            uint64_t t = now_monotonic_ns();
            trace_emit_now(sink, trace_user, MIO_GPU_TRACE_EVENT_WAIT, s->dev->device_id, s->stream_id,
                           trace_next_op_id(), t, 0, 0, 0);
        }
    }
    return map_cu_err(r);
}

bool mio_gpu_event_poll(void *ev_ptr) {
    if (!ev_ptr) return false;
    MioGpuEvent *ev = (MioGpuEvent *)ev_ptr;
    if (!ev->recorded) return true;
    CUresult r = g_cu.cuEventQuery(ev->event);
    return (r == CUDA_SUCCESS);
}

int32_t mio_gpu_event_wait(void *ev_ptr) {
    if (!ev_ptr) return GPU_ERR_ARG;
    MioGpuEvent *ev = (MioGpuEvent *)ev_ptr;
    if (!ev->recorded) return GPU_OK;
    if (set_dev_ctx(ev->dev) != GPU_OK) return GPU_ERR_RUNTIME;
    void *trace_user = NULL;
    MioGpuTraceSink sink = trace_get_sink(&trace_user);
    if (!sink) {
        return map_cu_err(g_cu.cuEventSynchronize(ev->event));
    }
    uint64_t t0 = now_monotonic_ns();
    CUresult r = g_cu.cuEventSynchronize(ev->event);
    uint64_t t1 = now_monotonic_ns();
    trace_emit_now(sink, trace_user, MIO_GPU_TRACE_CPU_SYNC, ev->dev->device_id, 0,
                   trace_next_op_id(), t0, t0, t1, 0);
    return map_cu_err(r);
}

/* ---- 7. Multi-GPU / Peer Access ---- */
int64_t mio_gpu_device_memory_bytes(void *dev_ptr) {
    if (!dev_ptr) return 0;
    return ((MioGpuDev *)dev_ptr)->total_mem_bytes;
}

bool mio_gpu_device_can_peer(void *src_dev, void *dst_dev) {
    if (!src_dev || !dst_dev || !ensure_cuda_loaded()) return false;
    if (src_dev == dst_dev) return true;
    MioGpuDev *s = (MioGpuDev *)src_dev;
    MioGpuDev *d = (MioGpuDev *)dst_dev;
    int can = 0;
    if (g_cu.cuDeviceCanAccessPeer(&can, s->dev, d->dev) != CUDA_SUCCESS) {
        return false;
    }
    return can ? true : false;
}

int32_t mio_gpu_device_enable_peer(void *src_dev, void *dst_dev) {
    if (!src_dev || !dst_dev || !ensure_cuda_loaded()) return GPU_ERR_ARG;
    if (src_dev == dst_dev) return GPU_OK;
    MioGpuDev *s = (MioGpuDev *)src_dev;
    MioGpuDev *d = (MioGpuDev *)dst_dev;
    if (set_dev_ctx(s) != GPU_OK) return GPU_ERR_RUNTIME;
    CUresult r = g_cu.cuCtxEnablePeerAccess(d->ctx, 0);
    if (r == CUDA_SUCCESS || r == CUDA_ERROR_PEER_ACCESS_ALREADY_ENABLED) {
        return GPU_OK;
    }
    return map_cu_err(r);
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
    if (!dst_stream || !dst_dev || !dst_buf || !src_dev || !src_buf || bytes <= 0 || dst_off < 0 || src_off < 0) {
        return GPU_ERR_ARG;
    }
    if (dst_dev == src_dev) {
        return mio_gpu_copy_async(dst_stream, dst_buf, dst_off, src_buf, src_off, bytes);
    }

    MioGpuStream *s = (MioGpuStream *)dst_stream;
    MioGpuDev *dd = (MioGpuDev *)dst_dev;
    MioGpuDev *sd = (MioGpuDev *)src_dev;
    MioGpuBuf *db = (MioGpuBuf *)dst_buf;
    MioGpuBuf *sb = (MioGpuBuf *)src_buf;

    if (db->mem_mode == GPU_MEM_PINNED || sb->mem_mode == GPU_MEM_PINNED) {
        return GPU_ERR_ARG;
    }
    if (dst_off + bytes > db->size || src_off + bytes > sb->size) {
        return GPU_ERR_ARG;
    }
    if (set_dev_ctx(dd) != GPU_OK) return GPU_ERR_RUNTIME;

    CUevent ev_start = NULL;
    uint64_t submit_ns = 0;
    stream_trace_begin(s, &ev_start, &submit_ns);
    CUresult r = g_cu.cuMemcpyPeerAsync(
        db->dptr + (CUdeviceptr)dst_off,
        dd->ctx,
        sb->dptr + (CUdeviceptr)src_off,
        sd->ctx,
        (size_t)bytes,
        s->stream
    );
    if (r == CUDA_SUCCESS) stream_trace_end(s, MIO_GPU_TRACE_COPY_PEER, ev_start, submit_ns, (uint64_t)bytes);
    else if (ev_start) g_cu.cuEventDestroy(ev_start);
    return map_cu_err(r);
}
