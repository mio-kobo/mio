#ifndef MIO_GPU_H
#define MIO_GPU_H

#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 后端类型 */
#define GPU_BACKEND_NONE  0
#define GPU_BACKEND_METAL 1
#define GPU_BACKEND_CUDA  2

/* 内存模式 */
#define GPU_MEM_DEVICE 0
#define GPU_MEM_PINNED 1
#define GPU_MEM_SHARED 2

/* 错误码 */
#define GPU_OK              0
#define GPU_ERR_NODEV       -1
#define GPU_ERR_COMPILE     -2
#define GPU_ERR_OOM         -3
#define GPU_ERR_ARG         -4
#define GPU_ERR_RUNTIME     -5
#define GPU_ERR_UNSUPPORTED -6

/* 1. Device / Context */
int32_t mio_gpu_device_count(void);
void *mio_gpu_device_create(int32_t index);
void mio_gpu_device_destroy(void *dev);
int32_t mio_gpu_device_backend(void *dev);
bool mio_gpu_device_is_unified(void *dev);
int64_t mio_gpu_device_name(void *dev, uint8_t *out, int64_t cap);

/* 2. Stream / Queue */
void *mio_gpu_stream_create(void *dev);
void mio_gpu_stream_destroy(void *stream);
int32_t mio_gpu_stream_flush(void *stream);
int32_t mio_gpu_stream_sync(void *stream);

/* 3. Persistent Buffer & Async DMA */
void *mio_gpu_buf_alloc(void *dev, int64_t bytes, int32_t mem_mode);
void mio_gpu_buf_free(void *buf);
void *mio_gpu_buf_host_ptr(void *buf);
int64_t mio_gpu_buf_size(void *buf);
int32_t mio_gpu_copy_async(void *stream, void *dst, int64_t dst_off, void *src, int64_t src_off, int64_t bytes);
int32_t mio_gpu_copy_h2d_async(void *stream, void *dst, int64_t dst_off, const uint8_t *src, int64_t bytes);
int32_t mio_gpu_copy_d2h_async(void *stream, uint8_t *dst, void *src, int64_t src_off, int64_t bytes);

/* 4. Module / Kernel */
void *mio_gpu_module_load(void *dev, const uint8_t *source, int64_t len, bool is_binary);
void mio_gpu_module_free(void *mod);
void *mio_gpu_kernel_get(void *mod, const uint8_t *entry, int64_t entry_len);
void mio_gpu_kernel_free(void *kernel);
int32_t mio_gpu_kernel_max_threads(void *kernel);

/* 5. Zero-alloc Arg Table + Launch */
void mio_gpu_arg_reset(void *stream);
int32_t mio_gpu_arg_buf(void *stream, int32_t slot, void *buf, int64_t offset);
int32_t mio_gpu_arg_bytes(void *stream, int32_t slot, const uint8_t *data, int64_t len);
int32_t mio_gpu_launch(
    void *stream,
    void *kernel,
    uint32_t gx, uint32_t gy, uint32_t gz,
    uint32_t bx, uint32_t by, uint32_t bz,
    uint32_t dynamic_smem_bytes
);

/* 6. Event / Cross-Stream Dependency */
void *mio_gpu_event_create(void *dev);
void mio_gpu_event_destroy(void *ev);
int32_t mio_gpu_event_record(void *stream, void *ev);
int32_t mio_gpu_stream_wait_event(void *stream, void *ev);
bool mio_gpu_event_poll(void *ev);
int32_t mio_gpu_event_wait(void *ev);

/* 7. Multi-GPU / Peer Access (预留给 NVIDIA 多卡与 P2P) */
int64_t mio_gpu_device_memory_bytes(void *dev);
bool mio_gpu_device_can_peer(void *src_dev, void *dst_dev);
int32_t mio_gpu_device_enable_peer(void *src_dev, void *dst_dev);
int32_t mio_gpu_copy_peer_async(
    void *dst_stream,
    void *dst_dev,
    void *dst_buf,
    int64_t dst_off,
    void *src_dev,
    void *src_buf,
    int64_t src_off,
    int64_t bytes
);

#ifdef __cplusplus
}
#endif

#endif /* MIO_GPU_H */
