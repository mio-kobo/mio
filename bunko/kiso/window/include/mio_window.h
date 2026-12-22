#ifndef MIO_WINDOW_H
#define MIO_WINDOW_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 错误码（统一约定：0 成功，负整数失败，不抛异常） */
#define MIO_WIN_OK              0
#define MIO_WIN_ERR_CREATE     -1
#define MIO_WIN_ERR_ARG        -2
#define MIO_WIN_ERR_NO_GPU     -3
#define MIO_WIN_ERR_UNSUPPORTED -4

/* 窗口标志 */
#define MIO_WIN_FLAG_NONE          0
#define MIO_WIN_FLAG_RESIZABLE     1
#define MIO_WIN_FLAG_HIGH_DPI      2
#define MIO_WIN_FLAG_ALWAYS_ON_TOP 4

/* 事件类型（mio_window_poll_event 返回值） */
#define MIO_EV_NONE       0
#define MIO_EV_CLOSE      1
#define MIO_EV_RESIZE     2
#define MIO_EV_KEY_DOWN   3
#define MIO_EV_KEY_UP     4
#define MIO_EV_MOUSE_MOVE 5
#define MIO_EV_MOUSE_DOWN 6
#define MIO_EV_MOUSE_UP   7
#define MIO_EV_SCROLL     8
#define MIO_EV_FOCUS      9
#define MIO_EV_MENU_ITEM  10

/* 修饰键位掩码 */
#define MIO_MOD_SHIFT  1
#define MIO_MOD_CTRL   2
#define MIO_MOD_ALT    4
#define MIO_MOD_SUPER  8

/* 1. 生命周期 */
void *mio_window_create(
    const uint8_t *title_utf8,
    int64_t title_len,
    int64_t width,
    int64_t height,
    int64_t flags
);
void mio_window_destroy(void *win);
int64_t mio_window_should_close(void *win);
int64_t mio_window_set_title(void *win, const uint8_t *title_utf8, int64_t title_len);

/* 2. 几何、定位、层级与 HiDPI（只传标量，避免结构体按值传递） */
int64_t mio_window_width(void *win);
int64_t mio_window_height(void *win);
int64_t mio_window_fb_width(void *win);
int64_t mio_window_fb_height(void *win);
double mio_window_scale_factor(void *win);
int64_t mio_window_set_always_on_top(void *win, int64_t enabled);
int64_t mio_window_set_pos(void *win, int64_t x, int64_t y);
int64_t mio_window_pos_x(void *win);
int64_t mio_window_pos_y(void *win);

/* 3. 非阻塞事件轮询与字段 getter（每次 poll 刷新当前事件快照） */
int64_t mio_window_poll_event(void *win);
int64_t mio_event_key(void *win);
double mio_event_x(void *win);
double mio_event_y(void *win);
double mio_event_dx(void *win);
double mio_event_dy(void *win);
int64_t mio_event_button(void *win);
int64_t mio_event_mods(void *win);
int64_t mio_event_w(void *win);
int64_t mio_event_h(void *win);

/* 4. 双渲染出口 */
/* 软件绘制：将 CPU RGBA8 帧缓冲提交上屏（支持 HiDPI 缩放）。 */
int64_t mio_window_present_rgba(
    void *win,
    const uint8_t *pixels,
    int64_t w,
    int64_t h,
    int64_t stride
);

/* GPU 3D 加速：返回关联的 CAMetalLayer*（首次调用时懒挂载），无 GPU 返回 NULL。 */
void *mio_window_surface_handle(void *win);

/* 5. 可选 CoreText 文本光栅化（UTF-8 中英文 -> 预乘 RGBA8 缓冲，返回绘制宽度或负错误码） */
int64_t mio_window_raster_text_rgba(
    const uint8_t *text_utf8,
    int64_t text_len,
    double font_size,
    int64_t r,
    int64_t g,
    int64_t b,
    int64_t a,
    uint8_t *out_pixels,
    int64_t out_w,
    int64_t out_h,
    int64_t out_stride
);

/* 6. 应用顶部菜单栏（macOS NSMenu / NSApp.mainMenu）
 * 菜单项点击时向当前 key window（或主窗口）事件队列投递 MIO_EV_MENU_ITEM，item_id 写入 event.key。
 * mio_app_set_menu 对菜单持强引用；传 NULL 可卸载。句柄均由 mio_menu_destroy 释放。 */
void *mio_menu_create(void);
void mio_menu_destroy(void *menu);
void *mio_menu_add_submenu(void *parent, const uint8_t *title_utf8, int64_t title_len);
int64_t mio_menu_add_item(
    void *menu,
    int64_t item_id,
    const uint8_t *title_utf8,
    int64_t title_len,
    const uint8_t *key_equiv_utf8,
    int64_t key_len,
    int64_t mods
);
int64_t mio_menu_add_separator(void *menu);
int64_t mio_menu_set_item_enabled(void *menu, int64_t item_id, int64_t enabled);
int64_t mio_menu_set_item_checked(void *menu, int64_t item_id, int64_t checked);
int64_t mio_app_set_menu(void *menu);

/* 7. 系统状态栏托盘图标（macOS NSStatusItem，复用 mio_menu_create 句柄与 MIO_EV_MENU_ITEM 事件） */
void *mio_tray_create(void);
void mio_tray_destroy(void *tray);
int64_t mio_tray_set_title(void *tray, const uint8_t *title_utf8, int64_t title_len);
int64_t mio_tray_set_tooltip(void *tray, const uint8_t *tip_utf8, int64_t tip_len);
int64_t mio_tray_set_icon_rgba(
    void *tray,
    const uint8_t *pixels,
    int64_t w,
    int64_t h,
    int64_t stride,
    int64_t is_template
);
int64_t mio_tray_set_menu(void *tray, void *menu);

#ifdef __cplusplus
}
#endif

#endif /* MIO_WINDOW_H */
