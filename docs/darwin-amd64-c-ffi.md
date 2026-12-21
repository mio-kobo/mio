# macOS x86-64 原生 C ABI

Mio 在 macOS x86-64（`darwin-amd64`）上通过 System V AMD64 调用约定与 Mach-O 系统 C 链接器调用固定原型的 C 函数。与 [Darwin ARM64 原生 C ABI](darwin-arm64-c-ffi.md)、[Linux x86-64 原生 C ABI](linux-amd64-c-ffi.md) 和 [Linux AArch64 原生 C ABI](linux-arm64-c-ffi.md) 共用同一套 `kiso/aot/cabi`（`$cabi::`）声明语法与类型表。

## ABI 与链接设计

| 项目 | Linux x86-64 | macOS x86-64 |
| --- | --- | --- |
| 整数 / 浮点寄存器 | `rdi, rsi, rdx, rcx, r8, r9` / `xmm0–xmm7` | `rdi, rsi, rdx, rcx, r8, r9` / `xmm0–xmm7` |
| 溢出标量栈槽 | 固定 8 字节槽 | 固定 8 字节槽 |
| 外部符号前缀 | 无前导 `_`（`call sym`） | 前导 `_`（`call _sym`） |
| 进程入口 / 退出 | `_start` / `exit` | `_main` / `_exit` |
| BSS 固定地址 | `-Wl,--section-start=.mio_bss=0x10000000` | 独立段 `__MIO_BSS,__bss` + `-Wl,-segaddr,__MIO_BSS,0x10000000` |
| 链接选项 | `-no-pie -Wl,-z,noexecstack` | `-Wl,-no_pie -Wl,-pagezero_size,0x400000 -Wl,-segaddr,__MIO_BSS,0x10000000 -Wl,-segprot,__MIO_BSS,rw,rw` |

将 `.mio_bss` 放入独立 Mach-O 段 `__MIO_BSS` 而非 `__DATA,__bss`，可避免链接含已初始化 `.data` 全局变量的 C 目标文件时挤占固定基址 `0x10000000`。

## 实机验证记录

- 本地单测：
  - `/opt/homebrew/bin/mio test bunko/kiso/aot/cabi --bunko-root bunko`：4 passed, 0 failed
  - `/opt/homebrew/bin/mio test bunko/kiso/aot/lowerlinux --bunko-root bunko`：20 passed, 0 failed
  - `/opt/homebrew/bin/mio check selfhost/pipeline --bunko-root bunko`：通过（EXIT=0）
- 实机验收（`mbp-x86`，macOS 11.7.10 `x86_64`，Apple clang 12.0.5，`ld64-650.9`）：
  - 链接参数：`-Wl,-no_pie -Wl,-pagezero_size,0x400000 -Wl,-segaddr,__MIO_BSS,0x10000000 -Wl,-segprot,__MIO_BSS,rw,rw -o program program.s lib.o -lm -framework CoreFoundation`
  - `otool -l` 验证：`__MIO_BSS` 精确落在 `vmaddr 0x0000000010000000`、`size 0x000000000021a020`、`align 2^12 (4096)`（同时链接含已初始化 `.data` 数组与全局变量的 `lib.o`）。
  - 端到端用例（EXIT=0）：
    - `add_i32(19, 23)` → `42`
    - `mix_narrow(-5, 200, -100, 300, 0, true)` → `1395`
    - `sum_gp_spill(1..10)`（10 参数 GP 栈溢出）→ `385`
    - `sum_fp_spill(1..10)`（10 参数 SSE 栈溢出）→ `84`
    - `add_f32(12.5, 7.5)` → `20`
    - `mix_gp_fp(10, 1.5, 20, 2.5, 30, 3.0)` → `67`
    - `buf_sum_and_mutate([10, 20, 30, 40], 4)`（`[]uint8` 数据首地址 + 原地修改）→ `100104`
    - `mio_ffi_indirect(target_mul_add, 11, 13, 20)` → `163`
    - `get_data_seed()`（读取 C `.data` 全局变量 `0x123456789ABCDEF0 + 16`）→ `1311768467463790336`
    - `call_sqrt_check(2.0)`（`-lm`）→ `141`
    - `call_cf_check()`（`-framework CoreFoundation`）→ `1`

## 当前边界

- 变参、按值结构体/聚合返回与动态库导出（C → Mio）暂不支持。
- 含 C 调用的 `darwin-amd64` 路径通过系统 `clang`/`cc` 完成链接，需要本机匹配为 `darwin-amd64`。
