# GUI / Window Demos (`darwin-arm64`)

本目录包含三个基于同一套 `kiso/window` Layer 0 窗口与事件层的示例：

1. `software_demo/main.mio` — 纯 Mio CPU RGBA8 帧缓冲软件绘制（渐变背景、跟随鼠标方块、点击换色、缩放自适应）
2. `metal_3d_demo/main.mio` — 在同一套窗口挂 `CAMetalLayer` 的 Metal 3D 加速立方体（`Depth32Float` 深度测试、鼠标拖动/方向键调速、`Space` 暂停）
3. `two_window_demo/main.mio` — 双窗口置顶切换 + 坐标感知 + CoreText 中英文渲染 + `0px` 直角按钮/焦点路由（Phase 2）

## 1. 构建原生 C ABI 垫片

```bash
bash bunko/kiso/window/native/macos/build.sh
```

产出：
- `bunko/kiso/window/native/macos/build/libmio_window_macos.a`
- `bunko/kiso/window/native/macos/build/libmio_gfx_metal.a`

## 2. 构建并运行 Demo（需要支持 `[]uint8` C ABI 参数的 Mio v2.3+ 编译器）

> 说明：当前若系统 `/opt/homebrew/bin/mio` 为 `v2.2.0`，在解析 `[]uint8` 的 `= c "..."` 绑定时会报 `E_CABI ARM64 lowering failed 9 / 139000000`；请使用 `Mio-2.3.0` 构建的 `mio` 可执行文件运行以下两条命令。

### 软件绘制 Demo

```bash
MTL_DEBUG_LAYER=1 mio build examples/gui/software_demo/main.mio \
  --bunko-root bunko \
  --link bunko/kiso/window/native/macos/build/libmio_window_macos.a \
  -framework AppKit -framework CoreGraphics -framework QuartzCore -framework Metal \
  -o /tmp/mio_software_demo && MTL_DEBUG_LAYER=1 /tmp/mio_software_demo
```

### GPU 3D Metal 加速 Demo

```bash
MTL_DEBUG_LAYER=1 mio build examples/gui/metal_3d_demo/main.mio \
  --bunko-root bunko \
  --link bunko/kiso/window/native/macos/build/libmio_window_macos.a \
  --link bunko/kiso/window/native/macos/build/libmio_gfx_metal.a \
  -framework AppKit -framework CoreGraphics -framework CoreText -framework QuartzCore -framework Metal \
  -o /tmp/mio_metal_3d_demo && MTL_DEBUG_LAYER=1 /tmp/mio_metal_3d_demo
```

### 双窗口 + CoreText + 最小控件 Demo（Phase 2）

```bash
cd /Volumes/Sector0/AppData/Mio/mio-v2.3-gui-window && \
/tmp/mio-v2.3-build/mio-v2.3 build examples/gui/two_window_demo/main.mio \
  --bunko-root bunko \
  --link bunko/kiso/window/native/macos/build/libmio_window_macos.a \
  -framework AppKit -framework CoreGraphics -framework CoreText -framework QuartzCore -framework Metal \
  -o /tmp/mio_two_window_demo && MTL_DEBUG_LAYER=1 /tmp/mio_two_window_demo
```
