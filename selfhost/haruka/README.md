# Haruka — 纯 Mio 超优化器核心骨架（`selfhost/haruka/`）

**Haruka** 与 `selfhost/shio/` 成对命名（**Nanase Haruka / Nanase Shio**）：
- `selfhost/shio/`：编译器调度、增量缓存与 AST 传输。
- `selfhost/haruka/`：100% 纯 Mio 实现的超优化器核心（虚拟 ISA、Souper 规范化、SMT-LIB2 生成、CPU 回退搜索、规则表契约）。

> 本模块**未**绑定进默认 `mio build` 或 `bootstrap/` 主链路，保持默认零耗时、零外部依赖。

## 模块职责

| 文件 | 职责 |
| --- | --- |
| `isa.mio` | 32-bit 指令编解码、`CONST_TABLE`、`exec_seq` 补码回绕解释器（含 `cmp_lt`/`cneg`/`csel`）、反汇编 |
| `canon.mio` | Souper 规范化：`nop`/恒等折叠、幂等 `and`/`or` 折叠、复写传播、相邻 `mov` 目标下沉、反向活性 DCE（含 `ltFlag`）、交换律排序、临时寄存器重编号、`fnv1a64` 哈希 |
| `smt.mio` | 候选序列 → SMT-LIB2 `QF_BV` 查询文本生成（`build_equiv_query`） |
| `search.mio` | `SplitMix64` PRNG、`abs_i64` 核心边界测试集生成、纯 Mio CPU 结构化枚举与随机搜索回退 |
| `cache.mio` | 基于 `kiso/encoding/json` 的版本化规则表存取（按 `(cpu_profile, task_key)` 索引） |
| `haruka_test.mio` | 纯 Mio 单元测试（ISA、规范化、SMT、纯 Mio 搜索、规则表缓存） |

## 与外部重型能力的薄边界（可选启用，缺失自动回退）

1. **GPU 海选（Metal / 未来 CUDA）**
   - 复用 [tools/haruka/Shaders/SuperoptKernel.metal](../../tools/haruka/Shaders/SuperoptKernel.metal)（与 `isa.mio` 的 opcode / 32-bit 打包格式严格对齐）。
   - 建议后续通过极薄的 C ABI 暴露 1 个函数：
     ```c
     int haruka_metal_search(
         const HarukaTestVector* tests, uint32_t num_tests,
         const HarukaSearchParams* params,
         HarukaCandidate* out_buf, uint32_t max_out);
     ```
   - 若返回 `< 0`（无 GPU / 未链接 Metal），调用端自动回退到 `search_abs_i64_enum` / `search_abs_i64_random`。
2. **形式化验证（`z3`）**
   - 使用 `smt.mio` 的 `build_equiv_query` 写入临时 `.smt2` 文件，子进程调用 `z3 -T:3 <file>`，检查首行是否为 `unsat`。
   - 未检测到 `z3` 时自动回退到高覆盖随机 + 边界测试。
3. **ARM64 微基准门禁（`clang -O3`）**
   - 参考 `tools/haruka/Sources/Benchmark.swift`，生成串行依赖链 C + inline asm 测试桩，中位数裁决并标记「指令更短但实测更慢」反例。
4. **`bunko/kiso/aot/` 查表接口建议**
   - 在 AOT peephole pass 初始化时调用 `read_rules(path)` 加载 `RuleStore`；按 `(cpu_profile, task_key)` 调 `find_rule`，仅在 `rule.z3_proven && rule.speedup_milli >= 1030` 时应用替换序列。

## 说明

- 离线 Metal + Swift + Z3 全链路参考工具位于 `tools/haruka/`。
- `selfhost/haruka/` 仅依赖 `kiso/{array,convert,encoding/json,fs,string,testing}`，无需修改编译器核心。
