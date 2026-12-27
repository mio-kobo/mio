# GUI 热重载最小原型 (`hot_reload_demo`)

验证 **「长驻 Host + 无状态纯标量 UI `.dylib` 热替换」**：修改 `ui_plugin.mio` 中的版本号、配色、点击步长或布局参数后重编 `.dylib`，Host 无需关窗、不丢失 `clicks` 等运行态即可实时生效。

## 目录内容

- `ui_plugin.mio` — 无状态 UI 插件（`--kind dylib`，零全局 managed values、零 AppKit/Metal/CoreText 依赖），导出：
  - `mio_ui_version() -> int64`
  - `mio_ui_bg_color() -> int64`（打包 `0xRRGGBBAA`）
  - `mio_ui_panel_color() -> int64`
  - `mio_ui_accent_color() -> int64`
  - `mio_ui_on_click(clicks: int64) -> int64`
  - `mio_ui_layout_value(slot: int64) -> int64`（按钮坐标/尺寸、字号、内边距、强调条高度、圆角）
- `host.mio` — 长驻宿主（复用 L1 `kiso/gui` 与 `kiso/ffi/darwin`），定时轮询 `/tmp/mio_hot_ui.gen`：
  - 发现新代次后将 `/tmp/mio_hot_ui.dylib` 拷贝到新路径 `/tmp/mio_hot_ui_gen_<N>.dylib`（绕开 macOS `dlopen` 路径/inode 缓存）
  - 校验全部 `mio_` 符号、签名 marker 与 `mio_module_abi_version` 后原子切换句柄
  - 新库校验失败时保留旧库继续运行，不崩溃
- `build_plugin.sh` — 原子重编 `ui_plugin.mio` → `/tmp/mio_hot_ui.dylib` 并递增 `/tmp/mio_hot_ui.gen`

## 构建与运行

```bash
cd /Volumes/Sector0/AppData/Mio/mio-v2.3-gui-window

# 1. 先构建初始插件 dylib
bash examples/gui/hot_reload_demo/build_plugin.sh

# 2. 编译长驻 Host
/tmp/mio-v2.3-build/mio-v2.3 build examples/gui/hot_reload_demo/host.mio \
  --bunko-root bunko \
  --link bunko/kiso/window/native/macos/build/libmio_window_macos.a \
  -framework AppKit -framework CoreGraphics -framework CoreText -framework QuartzCore -framework Metal \
  -o /tmp/mio_hot_reload_host
```

### 终端 1：启动 Host

```bash
/tmp/mio_hot_reload_host
```

### 终端 2：修改插件并触发热重载

编辑 `examples/gui/hot_reload_demo/ui_plugin.mio`（例如将 `ui_version` 改为 `2`、`ui_accent_color` 改为 `93743615` 翠绿 `0x059669FF`、`ui_on_click` 改为 `clicks + 5`），然后执行：

```bash
bash /Volumes/Sector0/AppData/Mio/mio-v2.3-gui-window/examples/gui/hot_reload_demo/build_plugin.sh
```

观察 Host 窗口配色、版本号、标题与点击步长实时更新，且既有 `clicks` 计数不丢失。

## 无窗口自动验证（`--smoke`）

```bash
/tmp/mio_hot_reload_host --smoke
```

## 当前边界说明

- 受 `bunko/kiso/aot/lower/dylib.mio` 约束，当前 `--kind dylib` 仅支持**纯标量无托管值**函数体（禁止全局 managed values、禁止整数除法、禁止递归或过深调用链）。
- 因此本原型采用 **Host 持有窗口与 L1 Canvas + Plugin 只输出纯标量/参数** 的方案；后续若需热重载完整渲染指令或动态文案，可在 Host/Plugin 间扩展纯数值 `DisplayList` / 字符串缓冲协议。
- 为避免热替换时误卸载仍在使用的代码页，开发期切换成功后暂不激进 `dlclose` 旧句柄。
