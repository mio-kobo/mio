# Linux AArch64 原生 C ABI（PR 1）

Mio 在 Linux AArch64（`linux-arm64`）上通过 AAPCS64 与 ELF64 系统 C 链接器调用固定原型的 C 函数。与 [Darwin ARM64 原生 C ABI](darwin-arm64-c-ffi.md) 和 [Linux x86-64 原生 C ABI](linux-amd64-c-ffi.md) 共用同一套 `kiso/aot/cabi`（`$cabi::`）声明语法与类型表。

## ABI 与链接差异

| 项目 | Darwin ARM64 | Linux AArch64 |
| --- | --- | --- |
| 整数 / 浮点寄存器 | `x0–x7`、`s0–s7` / `d0–d7` | `x0–x7`、`s0–s7` / `d0–d7` |
| 溢出标量栈槽 | 自然对齐紧凑排列（1/2/4/8B） | **固定 8 字节槽**（`cabi.aapcs64_layout`） |
| 外部符号前缀 | 前导 `_`（`bl _sym`） | 无前导 `_`（`bl sym`） |
| 进程退出 | `b _exit` | `b exit` |
| 重定位语法 | `@PAGE` / `@PAGEOFF` | `adrp` + `:lo12:` |
| 链接器参数 | Apple `clang -arch arm64` | `-no-pie -Wl,--section-start=.mio_bss=0x10000000 -Wl,-z,noexecstack` |

`darwin_layout` 与 `aapcs64_layout` 严格隔离，保持 Darwin ARM64 零回归。

## 间接调用与字节缓冲

- **`mio_ffi_indirect`**：首个参数为 `cptr` 函数指针；装填完所有 C 参数后再载入 `x16`（IP0），执行 `cbz x16, runtime_error` 空指针检查后 `blr x16`。
- **`[]uint8` 缓冲参数（类型码 `109` / `'m'`）**：对数组对象执行 nil 检查后，取出 backing buffer（偏移 `+40`）的首字节地址（偏移 `+32`），仅在调用期间有效。

## 验证记录

- `mio test bunko/kiso/aot/cabi --bunko-root bunko`：4 passed, 0 failed（含 `test_aapcs64_stack_slot_layout`）。
- `mio test bunko/kiso/aot/lower --bunko-root bunko`：33 passed, 0 failed（覆盖 Darwin / Linux / Windows ARM64）。
- Docker `ubuntu:24.04`（`aarch64`, `gcc 13.3.0`）端到端验收：
  - `add_i32`（`42`）、窄整数与 `bool` 混合（`1395`）
  - 13 参数 GP 溢出到 8B 栈槽（`2277`）
  - 10 参数 FP 溢出（`223`）与混合寄存器组（`134`）
  - `cptr` 读写与空指针（`123456789` / `-999`）
  - `[]uint8` 原地修改（`110` / `11044`）
  - `mio_ffi_indirect` 间接调用（`163`）

## 当前边界

- 含 C 调用的 `linux-arm64` 程序暂不支持与 OS 线程混用（编译期报 `E_CABI`）。
- 动态库导出（C → Mio）留到第二阶段。
- 变参、按值结构体/聚合返回暂不支持。
