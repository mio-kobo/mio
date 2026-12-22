# Haruka — GPU 辅助超优化器（离线工具）

**Haruka** 是 Mio 主仓库中的独立离线 GPU 辅助超优化器，与 `selfhost/shio/` 成对命名（取自姐妹设定 **Nanase Haruka / Nanase Shio**）。

- `shio`（`selfhost/shio/`）：负责编译器侧的构建/前端/主链路（保持零外部重依赖）。
- `haruka`（`tools/haruka/`）：独立离线超优化工具，负责对热片段执行 GPU 海选 + 规范化/Z3 形式化证明 + 目标微架构实测门禁，并通过 JSON 契约导出 peephole 规则表供后续 `bunko/kiso/aot/` 消费。

> Haruka 的 Metal / Swift / Z3 依赖**不会**进入 Mio 运行时或 `bootstrap/` 主链路。

## 环境依赖

- macOS + Apple Silicon（Metal GPU，支持 `MTLDevice.makeLibrary(source:)` 运行时编译 MSL，无需离线 Metal Toolchain）
- `swiftc`（Xcode Command Line Tools）
- `clang`（用于 ARM64 原生微基准门禁）
- 可选：`z3`（推荐通过 Homebrew 安装 `brew install z3`，用于 Stage 2 `QF_BV` 形式化等价证明）

## 三段式流程

1. **Stage 1 — Metal GPU 并行海选**（`Shaders/SuperoptKernel.metal`）
   - 在共享统一内存（`storageModeShared`）上执行 64-bit 位向量 + 隐式 `ltFlag` 条件指令（`cmp_lt` / `cneg` / `csel`）并行搜索。
   - 包含随机搜索/种子变异（Pass 1）与结构化骨架枚举（Pass 2，原生覆盖 `cmp x0, #0; cneg x0, x0, lt` 等 2-op 条件序列）。
2. **Stage 2 — Souper 风格规范化与 Z3 证明**（`Canonicalizer.swift` / `Verifier.swift`）
   - 局部代数折叠、相邻幂等折叠（如重复 `or`/`and`）、前向复写传播、相邻 `mov` 目标下沉（如 `xor r3, r2, r3; mov r0, r3` → `xor r0, r2, r3`）、反向活性 DCE（同时追踪 `ltFlag`）、交换律操作数排序、临时寄存器重编号。
   - 高覆盖测试过滤后，调用 `z3` 执行 SMT-LIB2 `QF_BV` 形式化等价证明（`unsat`）。
3. **Stage 3 — ARM64 原生微基准门禁**（`Benchmark.swift`）
   - 在目标微架构（如 `apple-m4`）上用 `clang -O3 -arch arm64` 编译串行依赖链微基准，多轮取中位数。
   - 自动标记「指令更短但实测更慢」的反例候选，印证指令数不能替代真实硬件延迟裁决。

## 快速使用

```bash
cd tools/haruka
./build_and_run.sh
```

编译产物与默认缓存写入仓库根目录的 `build/haruka/`（已被 `.gitignore` 忽略）。

### 常用 CLI 参数

| 参数 | 说明 |
| --- | --- |
| `--target <name>` | 内置目标：`abs_i64`（默认）、`clamp_nonneg`、`tag_unbox` |
| `--task <path.json>` | 加载外部 `SuperoptTask` JSON 契约（如 `../../tests/haruka/abs_i64_harvested.json`） |
| `--dump-sample-task <path.json>` | 导出含 64 组边界向量的 `SuperoptTask` 示例 JSON |
| `--export-rules <path.json>` | 导出满足 **Z3 `unsat` 且相对基线加速比 >= `--min-speedup`** 的 peephole 规则表 JSON |
| `--min-speedup <float>` | 导出规则的最小加速比阈值（默认 `1.03`） |
| `--cache <path.json>` | 持久化缓存路径（默认 `../../build/haruka/haruka_cache.json`） |
| `--cpu-profile <name>` | 微架构标签（默认 `apple-m4`） |
| `--no-cache` | 跳过缓存读写 |
| `--rebench` | 命中缓存时跳过 GPU/Z3 重算，仅重跑 Stage 3 微基准并更新缓存 |
| `--max-len <n>` | 候选最大指令长度（默认 `5`，上限 `8`） |
| `--threads <n>` | Pass 1 随机搜索线程数（默认 `1048576`） |
| `--top-k <n>` | 保留进入微基准的候选数量上限（默认 `16`） |
| `--bench-iters <n>` | 微基准每轮串行迭代次数（默认 `20000000`） |
| `--skip-z3` | 跳过 Z3，仅使用 CPU 高覆盖测试 |
