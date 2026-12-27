/*
 * mio_gfx_metal.m — macOS Metal 最小 3D 加速渲染薄 C ABI 垫片。
 * 绑定 mio_window_surface_handle(win) 返回的 CAMetalLayer*，
 * 提供缓冲、MSL 管线、Depth32Float 深度缓冲、清屏与索引绘制。
 */

#import <Metal/Metal.h>
#import <QuartzCore/CAMetalLayer.h>

#include <stdlib.h>
#include <string.h>

#include "mio_gfx_metal.h"

typedef struct {
    __strong CAMetalLayer *layer;
    __strong id<MTLDevice> device;
    __strong id<MTLCommandQueue> queue;
    __strong id<MTLTexture> depth_tex;
    NSUInteger depth_w;
    NSUInteger depth_h;

    /* 帧内状态 */
    __strong id<CAMetalDrawable> cur_drawable;
    __strong id<MTLCommandBuffer> cur_cmd_buf;
    __strong id<MTLRenderCommandEncoder> cur_encoder;
    /* 最近提交的命令缓冲，用于 destroy/wait_idle 安全同步 */
    __strong id<MTLCommandBuffer> last_cmd_buf;
} MioGfxContext;

typedef struct {
    __strong id<MTLBuffer> buffer;
    int64_t byte_len;
    int64_t kind;
} MioGfxBuffer;

typedef struct {
    __strong id<MTLRenderPipelineState> pso;
    __strong id<MTLDepthStencilState> dss;
} MioGfxPipeline;

static void mio_gfx_ensure_depth(MioGfxContext *ctx, NSUInteger w, NSUInteger h) {
    if (ctx->depth_tex && ctx->depth_w == w && ctx->depth_h == h) {
        return;
    }
    MTLTextureDescriptor *desc = [MTLTextureDescriptor
        texture2DDescriptorWithPixelFormat:MTLPixelFormatDepth32Float
                                     width:w
                                    height:h
                                 mipmapped:NO];
    desc.storageMode = MTLStorageModePrivate;
    desc.usage = MTLTextureUsageRenderTarget;
    ctx->depth_tex = [ctx->device newTextureWithDescriptor:desc];
    ctx->depth_w = ctx->depth_tex ? w : 0;
    ctx->depth_h = ctx->depth_tex ? h : 0;
}

int64_t mio_gfx_device_available(void) {
    @autoreleasepool {
        id<MTLDevice> dev = MTLCreateSystemDefaultDevice();
        return dev ? 1 : 0;
    }
}

void *mio_gfx_create(void *surface_handle) {
    if (!surface_handle) {
        return NULL;
    }
    @autoreleasepool {
        CAMetalLayer *layer = (__bridge CAMetalLayer *)surface_handle;
        id<MTLDevice> dev = layer.device;
        if (!dev) {
            dev = MTLCreateSystemDefaultDevice();
            if (!dev) {
                return NULL;
            }
            layer.device = dev;
        }
        id<MTLCommandQueue> queue = [dev newCommandQueue];
        if (!queue) {
            return NULL;
        }

        MioGfxContext *ctx = (MioGfxContext *)calloc(1, sizeof(MioGfxContext));
        if (!ctx) {
            return NULL;
        }
        ctx->layer = layer;
        ctx->device = dev;
        ctx->queue = queue;
        return (void *)ctx;
    }
}

void mio_gfx_wait_idle(void *ctx_ptr) {
    if (!ctx_ptr) {
        return;
    }
    @autoreleasepool {
        MioGfxContext *ctx = (MioGfxContext *)ctx_ptr;
        if (ctx->last_cmd_buf) {
            [ctx->last_cmd_buf waitUntilCompleted];
            ctx->last_cmd_buf = nil;
        }
    }
}

void mio_gfx_destroy(void *ctx_ptr) {
    if (!ctx_ptr) {
        return;
    }
    @autoreleasepool {
        MioGfxContext *ctx = (MioGfxContext *)ctx_ptr;
        if (ctx->cur_encoder) {
            [ctx->cur_encoder endEncoding];
            ctx->cur_encoder = nil;
        }
        ctx->cur_cmd_buf = nil;
        ctx->cur_drawable = nil;
        mio_gfx_wait_idle(ctx_ptr);
        ctx->depth_tex = nil;
        ctx->queue = nil;
        ctx->device = nil;
        ctx->layer = nil;
        free(ctx);
    }
}

void *mio_gfx_buffer_create(void *ctx_ptr, const uint8_t *data, int64_t byte_len, int64_t kind) {
    if (!ctx_ptr || byte_len <= 0) {
        return NULL;
    }
    if (kind != MIO_GFX_BUF_VERTEX && kind != MIO_GFX_BUF_INDEX && kind != MIO_GFX_BUF_UNIFORM) {
        return NULL;
    }
    @autoreleasepool {
        MioGfxContext *ctx = (MioGfxContext *)ctx_ptr;
        id<MTLBuffer> mtl_buf = nil;
        if (data) {
            mtl_buf = [ctx->device newBufferWithBytes:data
                                               length:(NSUInteger)byte_len
                                              options:MTLResourceStorageModeShared];
        } else {
            mtl_buf = [ctx->device newBufferWithLength:(NSUInteger)byte_len
                                               options:MTLResourceStorageModeShared];
        }
        if (!mtl_buf) {
            return NULL;
        }

        MioGfxBuffer *buf = (MioGfxBuffer *)calloc(1, sizeof(MioGfxBuffer));
        if (!buf) {
            return NULL;
        }
        buf->buffer = mtl_buf;
        buf->byte_len = byte_len;
        buf->kind = kind;
        return (void *)buf;
    }
}

int64_t mio_gfx_buffer_update(void *buf_ptr, const uint8_t *data, int64_t byte_len, int64_t offset) {
    if (!buf_ptr || !data || byte_len < 0 || offset < 0) {
        return MIO_GFX_ERR_ARG;
    }
    MioGfxBuffer *buf = (MioGfxBuffer *)buf_ptr;
    if (offset > buf->byte_len || byte_len > buf->byte_len - offset) {
        return MIO_GFX_ERR_ARG;
    }
    if (byte_len == 0) {
        return MIO_GFX_OK;
    }
    uint8_t *dst = (uint8_t *)[buf->buffer contents];
    if (!dst) {
        return MIO_GFX_ERR_CREATE;
    }
    memcpy(dst + offset, data, (size_t)byte_len);
    return MIO_GFX_OK;
}

void mio_gfx_buffer_destroy(void *buf_ptr) {
    if (!buf_ptr) {
        return;
    }
    @autoreleasepool {
        MioGfxBuffer *buf = (MioGfxBuffer *)buf_ptr;
        buf->buffer = nil;
        free(buf);
    }
}

void *mio_gfx_pipeline_create(
    void *ctx_ptr,
    const uint8_t *msl_src,
    int64_t src_len,
    const uint8_t *vert_entry,
    int64_t vert_len,
    const uint8_t *frag_entry,
    int64_t frag_len,
    int64_t vertex_stride,
    int64_t depth_enabled
) {
    if (!ctx_ptr || !msl_src || src_len <= 0 || !vert_entry || vert_len <= 0 || !frag_entry || frag_len <= 0) {
        return NULL;
    }
    if (vertex_stride < 28) {
        return NULL;
    }

    @autoreleasepool {
        MioGfxContext *ctx = (MioGfxContext *)ctx_ptr;
        NSString *src = [[NSString alloc] initWithBytes:msl_src
                                                 length:(NSUInteger)src_len
                                               encoding:NSUTF8StringEncoding];
        NSString *vname = [[NSString alloc] initWithBytes:vert_entry
                                                   length:(NSUInteger)vert_len
                                                 encoding:NSUTF8StringEncoding];
        NSString *fname = [[NSString alloc] initWithBytes:frag_entry
                                                   length:(NSUInteger)frag_len
                                                 encoding:NSUTF8StringEncoding];
        if (!src || !vname || !fname) {
            return NULL;
        }

        NSError *err = nil;
        id<MTLLibrary> lib = [ctx->device newLibraryWithSource:src options:nil error:&err];
        if (!lib) {
            return NULL;
        }
        id<MTLFunction> vfn = [lib newFunctionWithName:vname];
        id<MTLFunction> ffn = [lib newFunctionWithName:fname];
        if (!vfn || !ffn) {
            return NULL;
        }

        MTLVertexDescriptor *vd = [[MTLVertexDescriptor alloc] init];
        vd.attributes[0].format = MTLVertexFormatFloat3;
        vd.attributes[0].offset = 0;
        vd.attributes[0].bufferIndex = 0;
        vd.attributes[1].format = MTLVertexFormatFloat4;
        vd.attributes[1].offset = 12;
        vd.attributes[1].bufferIndex = 0;
        vd.layouts[0].stride = (NSUInteger)vertex_stride;
        vd.layouts[0].stepRate = 1;
        vd.layouts[0].stepFunction = MTLVertexStepFunctionPerVertex;

        MTLRenderPipelineDescriptor *desc = [[MTLRenderPipelineDescriptor alloc] init];
        desc.vertexFunction = vfn;
        desc.fragmentFunction = ffn;
        desc.vertexDescriptor = vd;
        desc.colorAttachments[0].pixelFormat = ctx->layer.pixelFormat;
        if (depth_enabled) {
            desc.depthAttachmentPixelFormat = MTLPixelFormatDepth32Float;
        }

        id<MTLRenderPipelineState> pso =
            [ctx->device newRenderPipelineStateWithDescriptor:desc error:&err];
        if (!pso) {
            return NULL;
        }

        id<MTLDepthStencilState> dss = nil;
        if (depth_enabled) {
            MTLDepthStencilDescriptor *dd = [[MTLDepthStencilDescriptor alloc] init];
            dd.depthCompareFunction = MTLCompareFunctionLess;
            dd.depthWriteEnabled = YES;
            dss = [ctx->device newDepthStencilStateWithDescriptor:dd];
            if (!dss) {
                return NULL;
            }
        }

        MioGfxPipeline *pipe = (MioGfxPipeline *)calloc(1, sizeof(MioGfxPipeline));
        if (!pipe) {
            return NULL;
        }
        pipe->pso = pso;
        pipe->dss = dss;
        return (void *)pipe;
    }
}

void mio_gfx_pipeline_destroy(void *pipe_ptr) {
    if (!pipe_ptr) {
        return;
    }
    @autoreleasepool {
        MioGfxPipeline *pipe = (MioGfxPipeline *)pipe_ptr;
        pipe->dss = nil;
        pipe->pso = nil;
        free(pipe);
    }
}

int64_t mio_gfx_begin_frame(void *ctx_ptr, double r, double g, double b, double a) {
    if (!ctx_ptr) {
        return MIO_GFX_ERR_ARG;
    }
    @autoreleasepool {
        MioGfxContext *ctx = (MioGfxContext *)ctx_ptr;
        if (ctx->cur_encoder) {
            return MIO_GFX_ERR_ARG;
        }

        id<CAMetalDrawable> drawable = [ctx->layer nextDrawable];
        if (!drawable) {
            return MIO_GFX_ERR_CREATE;
        }

        id<MTLTexture> color_tex = drawable.texture;
        mio_gfx_ensure_depth(ctx, color_tex.width, color_tex.height);
        if (!ctx->depth_tex) {
            return MIO_GFX_ERR_CREATE;
        }

        MTLRenderPassDescriptor *pass = [MTLRenderPassDescriptor renderPassDescriptor];
        pass.colorAttachments[0].texture = color_tex;
        pass.colorAttachments[0].loadAction = MTLLoadActionClear;
        pass.colorAttachments[0].storeAction = MTLStoreActionStore;
        pass.colorAttachments[0].clearColor = MTLClearColorMake(r, g, b, a);

        pass.depthAttachment.texture = ctx->depth_tex;
        pass.depthAttachment.loadAction = MTLLoadActionClear;
        pass.depthAttachment.storeAction = MTLStoreActionDontCare;
        pass.depthAttachment.clearDepth = 1.0;

        id<MTLCommandBuffer> cmd = [ctx->queue commandBuffer];
        if (!cmd) {
            return MIO_GFX_ERR_CREATE;
        }
        id<MTLRenderCommandEncoder> enc = [cmd renderCommandEncoderWithDescriptor:pass];
        if (!enc) {
            return MIO_GFX_ERR_CREATE;
        }

        ctx->cur_drawable = drawable;
        ctx->cur_cmd_buf = cmd;
        ctx->cur_encoder = enc;
        return MIO_GFX_OK;
    }
}

int64_t mio_gfx_set_pipeline(void *ctx_ptr, void *pipe_ptr) {
    if (!ctx_ptr || !pipe_ptr) {
        return MIO_GFX_ERR_ARG;
    }
    MioGfxContext *ctx = (MioGfxContext *)ctx_ptr;
    MioGfxPipeline *pipe = (MioGfxPipeline *)pipe_ptr;
    if (!ctx->cur_encoder) {
        return MIO_GFX_ERR_ARG;
    }
    [ctx->cur_encoder setRenderPipelineState:pipe->pso];
    if (pipe->dss) {
        [ctx->cur_encoder setDepthStencilState:pipe->dss];
    }
    [ctx->cur_encoder setCullMode:MTLCullModeBack];
    [ctx->cur_encoder setFrontFacingWinding:MTLWindingCounterClockwise];
    return MIO_GFX_OK;
}

int64_t mio_gfx_set_vertex_buffer(void *ctx_ptr, void *buf_ptr, int64_t slot, int64_t offset) {
    if (!ctx_ptr || !buf_ptr || slot < 0 || offset < 0) {
        return MIO_GFX_ERR_ARG;
    }
    MioGfxContext *ctx = (MioGfxContext *)ctx_ptr;
    MioGfxBuffer *buf = (MioGfxBuffer *)buf_ptr;
    if (!ctx->cur_encoder || offset > buf->byte_len) {
        return MIO_GFX_ERR_ARG;
    }
    [ctx->cur_encoder setVertexBuffer:buf->buffer
                               offset:(NSUInteger)offset
                              atIndex:(NSUInteger)slot];
    return MIO_GFX_OK;
}

int64_t mio_gfx_set_uniform_bytes(void *ctx_ptr, const uint8_t *data, int64_t byte_len, int64_t slot) {
    if (!ctx_ptr || !data || byte_len <= 0 || slot < 0) {
        return MIO_GFX_ERR_ARG;
    }
    MioGfxContext *ctx = (MioGfxContext *)ctx_ptr;
    if (!ctx->cur_encoder) {
        return MIO_GFX_ERR_ARG;
    }
    /* Metal 会在编码阶段内联复制 ≤ 4KB 的字节常量，不依赖调用方缓冲生命周期 */
    if (byte_len > 4096) {
        return MIO_GFX_ERR_ARG;
    }
    [ctx->cur_encoder setVertexBytes:data
                              length:(NSUInteger)byte_len
                             atIndex:(NSUInteger)slot];
    return MIO_GFX_OK;
}

int64_t mio_gfx_draw_indexed(void *ctx_ptr, void *index_buf_ptr, int64_t index_count, int64_t index_offset) {
    if (!ctx_ptr || !index_buf_ptr || index_count <= 0 || index_offset < 0) {
        return MIO_GFX_ERR_ARG;
    }
    MioGfxContext *ctx = (MioGfxContext *)ctx_ptr;
    MioGfxBuffer *idx = (MioGfxBuffer *)index_buf_ptr;
    if (!ctx->cur_encoder) {
        return MIO_GFX_ERR_ARG;
    }
    int64_t byte_off = index_offset * 4;
    if (byte_off > idx->byte_len || index_count > (idx->byte_len - byte_off) / 4) {
        return MIO_GFX_ERR_ARG;
    }
    [ctx->cur_encoder drawIndexedPrimitives:MTLPrimitiveTypeTriangle
                                 indexCount:(NSUInteger)index_count
                                  indexType:MTLIndexTypeUInt32
                                indexBuffer:idx->buffer
                          indexBufferOffset:(NSUInteger)byte_off];
    return MIO_GFX_OK;
}

int64_t mio_gfx_end_frame(void *ctx_ptr) {
    if (!ctx_ptr) {
        return MIO_GFX_ERR_ARG;
    }
    @autoreleasepool {
        MioGfxContext *ctx = (MioGfxContext *)ctx_ptr;
        if (!ctx->cur_encoder || !ctx->cur_cmd_buf || !ctx->cur_drawable) {
            return MIO_GFX_ERR_ARG;
        }
        [ctx->cur_encoder endEncoding];
        [ctx->cur_cmd_buf presentDrawable:ctx->cur_drawable];
        [ctx->cur_cmd_buf commit];

        ctx->last_cmd_buf = ctx->cur_cmd_buf;
        ctx->cur_encoder = nil;
        ctx->cur_cmd_buf = nil;
        ctx->cur_drawable = nil;
        return MIO_GFX_OK;
    }
}
