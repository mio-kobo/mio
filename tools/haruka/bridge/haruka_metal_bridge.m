#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#include <dlfcn.h>
#include <stdlib.h>
#include <string.h>

#include "haruka_metal_bridge.h"

// 返回码定义（< 0 表示不可用，调用端自动回退到纯 Mio CPU 搜索）
enum {
    HARUKA_ERR_INVALID_ARG   = -1,
    HARUKA_ERR_NO_DEVICE     = -2,
    HARUKA_ERR_NO_SHADER     = -3,
    HARUKA_ERR_COMPILE       = -4,
    HARUKA_ERR_PIPELINE      = -5,
    HARUKA_ERR_BUFFER        = -6,
    HARUKA_ERR_DISPATCH      = -7
};

static NSString* haruka_resolve_shader_path(void) {
    const char* env_path = getenv("HARUKA_METAL_SHADER_PATH");
    if (env_path && env_path[0] != '\0') {
        NSString* p = [NSString stringWithUTF8String:env_path];
        if ([[NSFileManager defaultManager] fileExistsAtPath:p]) {
            return p;
        }
    }

    // 优先相对 dylib/可执行文件所在目录查找 ../Shaders/SuperoptKernel.metal
    Dl_info info;
    if (dladdr((const void*)&haruka_metal_search, &info) != 0 && info.dli_fname != NULL) {
        NSString* bin_path = [NSString stringWithUTF8String:info.dli_fname];
        NSString* bin_dir = [bin_path stringByDeletingLastPathComponent];
        NSArray<NSString*>* rels = @[
            @"../Shaders/SuperoptKernel.metal",
            @"../../Shaders/SuperoptKernel.metal",
            @"Shaders/SuperoptKernel.metal",
            @"tools/haruka/Shaders/SuperoptKernel.metal"
        ];
        for (NSString* rel in rels) {
            NSString* cand = [[bin_dir stringByAppendingPathComponent:rel] stringByStandardizingPath];
            if ([[NSFileManager defaultManager] fileExistsAtPath:cand]) {
                return cand;
            }
        }
    }

    // 兜底相对当前工作目录查找
    NSArray<NSString*>* cwd_rels = @[
        @"tools/haruka/Shaders/SuperoptKernel.metal",
        @"Shaders/SuperoptKernel.metal",
        @"../Shaders/SuperoptKernel.metal"
    ];
    for (NSString* rel in cwd_rels) {
        if ([[NSFileManager defaultManager] fileExistsAtPath:rel]) {
            return rel;
        }
    }
    return nil;
}

int haruka_metal_search(
    const HarukaTestVector* tests,
    uint32_t num_tests,
    const HarukaSearchParams* params,
    HarukaCandidate* out_buf,
    uint32_t max_out
) {
    if (!tests || num_tests == 0 || !params || !out_buf || max_out == 0) {
        return HARUKA_ERR_INVALID_ARG;
    }

    @autoreleasepool {
        id<MTLDevice> device = MTLCreateSystemDefaultDevice();
        if (!device) {
            return HARUKA_ERR_NO_DEVICE;
        }

        NSString* shader_path = haruka_resolve_shader_path();
        if (!shader_path) {
            return HARUKA_ERR_NO_SHADER;
        }

        NSError* err = nil;
        NSString* source = [NSString stringWithContentsOfFile:shader_path
                                                    encoding:NSUTF8StringEncoding
                                                       error:&err];
        if (!source || err) {
            return HARUKA_ERR_NO_SHADER;
        }

        MTLCompileOptions* opts = [[MTLCompileOptions alloc] init];
        id<MTLLibrary> library = [device newLibraryWithSource:source options:opts error:&err];
        if (!library || err) {
            return HARUKA_ERR_COMPILE;
        }

        id<MTLFunction> fn = [library newFunctionWithName:@"search_candidates"];
        if (!fn) {
            return HARUKA_ERR_PIPELINE;
        }

        id<MTLComputePipelineState> pso = [device newComputePipelineStateWithFunction:fn error:&err];
        if (!pso || err) {
            return HARUKA_ERR_PIPELINE;
        }

        id<MTLCommandQueue> queue = [device newCommandQueue];
        if (!queue) {
            return HARUKA_ERR_DISPATCH;
        }

        // 复制并规范化传给 Metal kernel 的参数（kernel 内 _pad 恒为 0）
        HarukaSearchParams kparams = *params;
        uint32_t total_threads = kparams._pad;
        if (total_threads == 0) {
            total_threads = (kparams.mode == 1u) ? 65536u : 262144u;
        }
        kparams.num_tests = num_tests;
        kparams.max_outputs = max_out;
        kparams.num_seeds = 0u;
        kparams._pad = 0u;
        if (kparams.max_len == 0 || kparams.max_len > HARUKA_MAX_SEQ_LEN) {
            kparams.max_len = 5u;
        }
        if (kparams.num_inputs == 0) {
            kparams.num_inputs = 1u;
        }

        // storageModeShared 统一内存缓冲（Apple Silicon 零拷贝）
        size_t tests_bytes = (size_t)num_tests * sizeof(HarukaTestVector);
        size_t out_bytes = (size_t)max_out * sizeof(HarukaCandidate);

        id<MTLBuffer> test_buf = [device newBufferWithBytes:tests
                                                     length:tests_bytes
                                                    options:MTLResourceStorageModeShared];
        HarukaCandidate dummy_seed;
        memset(&dummy_seed, 0, sizeof(dummy_seed));
        id<MTLBuffer> seed_buf = [device newBufferWithBytes:&dummy_seed
                                                     length:sizeof(dummy_seed)
                                                    options:MTLResourceStorageModeShared];
        id<MTLBuffer> param_buf = [device newBufferWithBytes:&kparams
                                                      length:sizeof(kparams)
                                                     options:MTLResourceStorageModeShared];
        id<MTLBuffer> out_mtl_buf = [device newBufferWithLength:out_bytes
                                                        options:MTLResourceStorageModeShared];
        uint32_t zero_count = 0u;
        id<MTLBuffer> count_buf = [device newBufferWithBytes:&zero_count
                                                      length:sizeof(uint32_t)
                                                     options:MTLResourceStorageModeShared];

        if (!test_buf || !seed_buf || !param_buf || !out_mtl_buf || !count_buf) {
            return HARUKA_ERR_BUFFER;
        }

        id<MTLCommandBuffer> cmd = [queue commandBuffer];
        id<MTLComputeCommandEncoder> enc = [cmd computeCommandEncoder];
        if (!cmd || !enc) {
            return HARUKA_ERR_DISPATCH;
        }

        [enc setComputePipelineState:pso];
        [enc setBuffer:test_buf offset:0 atIndex:0];
        [enc setBuffer:seed_buf offset:0 atIndex:1];
        [enc setBuffer:param_buf offset:0 atIndex:2];
        [enc setBuffer:out_mtl_buf offset:0 atIndex:3];
        [enc setBuffer:count_buf offset:0 atIndex:4];

        NSUInteger max_tg = pso.maxTotalThreadsPerThreadgroup;
        NSUInteger tg_width = (max_tg >= 256u) ? 256u : max_tg;
        if (tg_width == 0) tg_width = 64u;

        MTLSize grid = MTLSizeMake((NSUInteger)total_threads, 1, 1);
        MTLSize tg = MTLSizeMake(tg_width, 1, 1);
        [enc dispatchThreads:grid threadsPerThreadgroup:tg];
        [enc endEncoding];

        [cmd commit];
        [cmd waitUntilCompleted];
        if (cmd.status != MTLCommandBufferStatusCompleted) {
            return HARUKA_ERR_DISPATCH;
        }

        uint32_t raw_found = *(const uint32_t*)[count_buf contents];
        uint32_t copied = (raw_found < max_out) ? raw_found : max_out;
        if (copied > 0) {
            memcpy(out_buf, [out_mtl_buf contents], (size_t)copied * sizeof(HarukaCandidate));
        }
        return (int)copied;
    }
}
