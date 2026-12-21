#ifndef MIO_GPU_MTTD_H
#define MIO_GPU_MTTD_H

#include <stdint.h>
#include "mio_gpu.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct MioGpuMttdWriter MioGpuMttdWriter;

/*
 * 创建写入 .mttd V2（含独立 GPU ring class 5）的记录器。
 * - gpu_cap 必须为 2 的幂（例如 4096 / 8192）；传 0 时默认使用 4096。
 * - os / arch 允许 ("darwin", "arm64") 或 ("linux", "amd64")。
 */
MioGpuMttdWriter *mio_gpu_mttd_create(
    const char *path,
    const char *os_name,
    const char *arch_name,
    const char *runtime_name,
    int64_t gpu_cap
);

/* 符合 MioGpuTraceSink 签名的回调，直接传给 mio_gpu_set_trace_sink。 */
void mio_gpu_mttd_sink(const MioGpuTraceEvent *ev, void *user);

/* 写入 DONE 封口标志、重算头校验和并落盘关闭。返回 0 成功，负数失败。 */
int32_t mio_gpu_mttd_close(MioGpuMttdWriter *w);

/* 返回已写入 GPU class 5 的记录总数。 */
int64_t mio_gpu_mttd_count(const MioGpuMttdWriter *w);

/* 打印 .mttd V2 文件中的 GPU class 5 事件摘要（供调试验证）。 */
int32_t mio_gpu_mttd_dump(const char *path);

#ifdef __cplusplus
}
#endif

#endif /* MIO_GPU_MTTD_H */
