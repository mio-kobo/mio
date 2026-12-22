#ifndef HARUKA_METAL_BRIDGE_H
#define HARUKA_METAL_BRIDGE_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define HARUKA_MAX_SEQ_LEN 8u

// 与 tools/haruka/Shaders/SuperoptKernel.metal 中的 TestVector 严格对齐（32 bytes）
typedef struct {
    uint64_t in0;
    uint64_t in1;
    uint64_t expected;
    uint64_t _pad;
} HarukaTestVector;

// 与 tools/haruka/Shaders/SuperoptKernel.metal 中的 Candidate 严格对齐（48 bytes）
typedef struct {
    uint32_t insns[HARUKA_MAX_SEQ_LEN];
    uint32_t len;
    uint32_t seed_id;
    uint32_t score;
    uint32_t _pad;
} HarukaCandidate;

// 与 tools/haruka/Shaders/SuperoptKernel.metal 中的 SearchParams 严格对齐（32 bytes）
typedef struct {
    uint32_t max_len;      // 最大指令长度（默认 5，上限 8）
    uint32_t num_tests;    // GPU 测试向量数量
    uint32_t max_outputs;  // 输出缓冲容量
    uint32_t base_seed;    // 固定随机种子
    uint32_t mode;         // 0 = 随机搜索, 1 = 结构化枚举（含 cmp_lt/cneg/csel）
    uint32_t num_seeds;    // 变异种子池大小（本薄接口传 0）
    uint32_t num_inputs;   // 输入寄存器数量（1 = r0, 2 = r0/r1）
    uint32_t _pad;         // 复用为总线程数；为 0 时按 mode 取默认值
} HarukaSearchParams;

// 极薄 Metal GPU 海选入口。
// 成功返回写入 out_buf 的候选数量（>= 0）；
// 返回 < 0 表示无 Metal 设备 / shader 加载失败 / 参数非法，调用端应回退到纯 Mio CPU 搜索。
int haruka_metal_search(
    const HarukaTestVector* tests,
    uint32_t num_tests,
    const HarukaSearchParams* params,
    HarukaCandidate* out_buf,
    uint32_t max_out
);

#ifdef __cplusplus
}
#endif

#endif // HARUKA_METAL_BRIDGE_H
