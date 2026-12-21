# Windows ARM64 原生 C ABI

Mio 在 Windows ARM64（`windows-arm64`）上通过 AAPCS64 与 COFF/PE 系统 C 链接器调用固定原型的 C 函数。与 [Darwin ARM64 原生 C ABI](darwin-arm64-c-ffi.md)、[Darwin x86-64 原生 C ABI](darwin-amd64-c-ffi.md)、[Linux x86-64 原生 C ABI](linux-amd64-c-ffi.md) 和 [Linux AArch64 原生 C ABI](linux-arm64-c-ffi.md) 共用同一套 `kiso/aot/cabi`（`$cabi::`）声明语法与类型表。

## ABI 与链接设计

| 项目 | Darwin ARM64 | Linux AArch64 | Windows ARM64 |
| --- | --- | --- | --- |
| 整数 / 浮点寄存器 | `x0–x7`、`s0–s7` / `d0–d7` | `x0–x7`、`s0–s7` / `d0–d7` | `x0–x7`、`s0–s7` / `d0–d7` |
| 溢出标量栈槽 | 自然对齐紧凑排列（1/2/4/8B） | 固定 8 字节槽（`aapcs64_layout`） | 固定 8 字节槽（`aapcs64_layout`） |
| 外部符号前缀 | 前导 `_`（`bl _sym`） | 无前导 `_`（`bl sym`） | 无前导 `_`（`bl sym`） |
| 进程入口 / 退出 | `_main` / `b _exit` | `main` / `b exit` | `main` → `b L_win_start` / `b exit` |
| 重定位语法 | `@PAGE` / `@PAGEOFF` | `adrp` + `:lo12:` | `adrp` + `:lo12:`（COFF/PE） |
| 系统导入表 | libSystem | libc | `.rdata` `L_mio_iat`（`-lkernel32 -lws2_32 -lshell32`） |

核心实现要点：

- `bunko/kiso/aot/lower/cabi_darwin.mio`：将原本仅对 `linux_abi` 启用的 `aapcs64_layout`、`[]uint8`（`kind == 109`）与 `mio_ffi_indirect` 逻辑统一扩展至 `windows_abi`（`abi == 2 || abi == 5`），不触碰 `x18`（Windows TEB 保留寄存器）。
- `bunko/kiso/aot/lower/lower.mio`：新增 `compile_windows_arm64_with_c(...)` 入口，在 `compile_worker_recording` 中对 `windows_abi` 放行 `[]uint8` 与 `mio_ffi_indirect`。
- `selfhost/pipeline/cabi_windows_arm64.mio`：生成 COFF/PE 汇编，导出 `main` 跳转到 `L_win_start`，按 `lower.windows_imports()` 顺序将 46 个 Win32 符号放入 `.rdata` 的 `L_mio_iat` 表（供 `wx_call` 的 `ldr x16, [x16]; blr x16` 直接使用），并在 `.incbin` 路径中将反斜杠统一替换为正斜杠。
- `selfhost/cli/main.mio`：`--link` 在 `windows-arm64` 下接受 `.o`、`.a`、`.obj`、`.lib`、`.dll`，拒绝 `-F` / `-framework`。

## 验证记录

- 本地单测：
  - `/opt/homebrew/bin/mio test bunko/kiso/aot/cabi --bunko-root bunko`：4 passed, 0 failed
  - `/opt/homebrew/bin/mio test bunko/kiso/aot/lower --bunko-root bunko`：33 passed, 0 failed（覆盖 Darwin / Linux / Windows ARM64）
  - `/opt/homebrew/bin/mio check selfhost/pipeline --bunko-root bunko`：通过（EXIT=0）
- 交叉汇编与链接验证（本机 Homebrew LLVM 23 `clang -target aarch64-pc-windows-msvc` + `llvm-dlltool` + `llvm-lib` + `lld-link`）：
  - `program.s` → `program.obj`（EXIT=0）
  - `lib.c` → `lib.obj` → `libtest.lib`（EXIT=0）
  - `lld-link /machine:arm64 /subsystem:console /entry:main` → `program.exe`（83,968 bytes，EXIT=0）
- 实机运行验收（`win-arm64`，Windows 11 Pro 24H2 `10.0.26100` ARM64）：
  - 注：当前 `win-arm64` VM 未预装 C 工具链（`clang`/`cl`/`link`/`gcc` 均不在磁盘中），使用上述 LLVM 23 + `lld-link` 交叉链接的 PE32+ 可执行文件在实机运行；`exit_stub.obj` 将 `exit()` 转发至 `ExitProcess`。
  - 端到端用例（EXIT=0）：
    - `add_i32(19, 23)` → `42`
    - `mix_narrow(-5, 200, -100, 300, 0, true)` → `1395`
    - `sum_gp_spill(1..10)`（10 参数 GP 栈溢出）→ `385`
    - `sum_fp_spill(1..10)`（10 参数 FP 栈溢出）→ `84`
    - `add_f32(12.5, 7.5)` → `20`
    - `mix_gp_fp(10, 1.5, 20, 2.5, 30, 3.0)` → `67`
    - `buf_sum_and_mutate([10, 20, 30, 40], 4)`（`[]uint8` 数据首地址 + 原地修改）→ `100104`
    - `mio_ffi_indirect(target_mul_add, 11, 13, 20)` → `163`

## 当前边界

- 含 C 调用的 `windows-arm64` 程序暂不支持与 OS 线程混用（编译期报 `E_CABI`）。
- 变参、按值结构体/聚合返回与 DLL 导出（C → Mio）暂不支持。
- 在 Windows ARM64 本机直接调用 `mio build` 链接 C ABI 程序时，需安装兼容 COFF/PE 的 C 编译器驱动（如 `clang` 或设置 `MIO_CC`）。
