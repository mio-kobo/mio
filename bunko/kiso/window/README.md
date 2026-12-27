# `kiso/window` + `kiso/gui` Layer 0 设计说明（Phase 1: `darwin-arm64`）

## 目标与零核心污染

- 默认 `mio build` / `mio test` 不链接任何系统 GUI 框架（AppKit / Metal / QuartzCore）。
- 所有原生平台代码隔离在 `bunko/kiso/window/native/<os>/` 下的薄 C ABI 垫片中，仅在用户显式 `--link` 对应静态库和 `-framework` 时解析符号。
- 全接口只传递标量（`int32` / `int64` / `float32` / `float64`）、`cptr` 与 `[]uint8`，严禁结构体按值传递、变参或隐式全局窗口单例，便于后续平移至 Win32 `HWND` + DXGI/D3D12 与 Linux X11/Wayland + Vulkan。

## 分层结构

1. **`bunko/kiso/window/`**（薄 C ABI 绑定 + 原生垫片）
   - `include/mio_window.h`：窗口生命周期、HiDPI 几何查询、非阻塞事件轮询 + 字段 getter、双渲染出口（`mio_window_present_rgba` 软件 RGBA8 / `mio_window_surface_handle` 返回 `CAMetalLayer*`）。
   - `include/mio_gfx_metal.h`：最小 Metal 3D 加速渲染接口（设备探测、上下文、顶点/索引/常量缓冲、MSL 编译 + `Depth32Float` 管线、清屏/绘制/`presentDrawable`/`wait_idle`）。
   - `native/macos/mio_window_macos.m` & `native/macos/mio_gfx_metal.m`：使用 `clang -arch arm64 -mmacosx-version-min=11.0 -O2 -fobjc-arc -Wall -Wextra -Werror` 编译。
   - `window.mio` & `gfx_metal.mio`：1:1 Mio C ABI 绑定与常量定义。
2. **`bunko/kiso/gui/`**（纯 Mio 上层工具）
   - `gui.mio`：事件类型/修饰键常量、`Event` 结构、紧凑事件编码、`Framebuffer` 与基础绘制原语（清屏、像素读写、RGBA source-over 混色、裁剪矩形填充、Bresenham 画线、对角线渐变背景）。
   - `gui_test.mio`：零外部依赖的纯 Mio 单元测试。

## 统一错误码

| 常量 | 值 | 含义 |
| --- | ---: | --- |
| `MIO_WIN_OK` / `MIO_GFX_OK` | `0` | 成功 |
| `MIO_WIN_ERR_CREATE` / `MIO_GFX_ERR_CREATE` | `-1` | 创建或系统资源分配失败 |
| `MIO_WIN_ERR_ARG` / `MIO_GFX_ERR_ARG` | `-2` | 参数非法或越界 |
| `MIO_WIN_ERR_NO_GPU` / `MIO_GFX_ERR_NO_GPU` | `-3` | 无可用 GPU / Metal Layer |
| `MIO_WIN_ERR_UNSUPPORTED` / `MIO_GFX_ERR_UNSUPPORTED` | `-4` | 当前平台或功能不支持 |

## 生命周期与资源安全（macOS）

- `NSWindow` 显式设置 `releasedWhenClosed = NO`，由 `mio_window_destroy` 统一释放，避免 `[window close]` 引发 ARC 双重释放。
- `mio_window_present_rgba` 复制调用方像素数据并交给 `CGDataProviderCreateWithData` 的释放回调回收，调用返回后不保留任何 Mio 切片指针。
- `mio_gfx_metal.m` 跟踪最近提交的 `MTLCommandBuffer`，在销毁或显式同步时调用 `mio_gfx_wait_idle`，确保 `MTL_DEBUG_LAYER=1` 下零报错。
