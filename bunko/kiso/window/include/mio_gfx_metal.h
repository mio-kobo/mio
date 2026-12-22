#ifndef MIO_GFX_METAL_H
#define MIO_GFX_METAL_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 错误码与 kiso/window 保持一致 */
#define MIO_GFX_OK              0
#define MIO_GFX_ERR_CREATE     -1
#define MIO_GFX_ERR_ARG        -2
#define MIO_GFX_ERR_NO_GPU     -3
#define MIO_GFX_ERR_UNSUPPORTED -4

/* 缓冲用途 */
#define MIO_GFX_BUF_VERTEX  1
#define MIO_GFX_BUF_INDEX   2
#define MIO_GFX_BUF_UNIFORM 3

/* 1. 探测与渲染上下文（绑定 CAMetalLayer*） */
int64_t mio_gfx_device_available(void);
void *mio_gfx_create(void *surface_handle);
void mio_gfx_destroy(void *ctx);
void mio_gfx_wait_idle(void *ctx);

/* 2. 缓冲管理（顶点/索引/常量） */
void *mio_gfx_buffer_create(void *ctx, const uint8_t *data, int64_t byte_len, int64_t kind);
int64_t mio_gfx_buffer_update(void *buf, const uint8_t *data, int64_t byte_len, int64_t offset);
void mio_gfx_buffer_destroy(void *buf);

/*
 * 3. 最小 3D 渲染管线（MSL 源码编译 + Depth32Float 深度测试）
 * 约定顶点属性：
 *   attribute(0): float3 position (offset 0)
 *   attribute(1): float4 color    (offset 12)
 *   vertex_stride 默认传 28（亦可在 MSL 中自行匹配更高 stride）。
 */
void *mio_gfx_pipeline_create(
    void *ctx,
    const uint8_t *msl_src,
    int64_t src_len,
    const uint8_t *vert_entry,
    int64_t vert_len,
    const uint8_t *frag_entry,
    int64_t frag_len,
    int64_t vertex_stride,
    int64_t depth_enabled
);
void mio_gfx_pipeline_destroy(void *pipe);

/* 4. 帧渲染（标量/指针参数，不在命令缓冲完成前释放资源） */
int64_t mio_gfx_begin_frame(void *ctx, double r, double g, double b, double a);
int64_t mio_gfx_set_pipeline(void *ctx, void *pipe);
int64_t mio_gfx_set_vertex_buffer(void *ctx, void *buf, int64_t slot, int64_t offset);
int64_t mio_gfx_set_uniform_bytes(void *ctx, const uint8_t *data, int64_t byte_len, int64_t slot);
int64_t mio_gfx_draw_indexed(void *ctx, void *index_buf, int64_t index_count, int64_t index_offset);
int64_t mio_gfx_end_frame(void *ctx);

#ifdef __cplusplus
}
#endif

#endif /* MIO_GFX_METAL_H */
