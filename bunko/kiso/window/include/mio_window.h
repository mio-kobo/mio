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
#define MIO_WIN_FLAG_NONE        0
#define MIO_WIN_FLAG_RESIZABLE   1
#define MIO_WIN_FLAG_HIGH_DPI    2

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

/* 2. 几何与 HiDPI（只传标量，避免结构体按值传递） */
int64_t mio_window_width(void *win);
int64_t mio_window_height(void *win);
int64_t mio_window_fb_width(void *win);
int64_t mio_window_fb_height(void *win);
double mio_window_scale_factor(void *win);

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

#ifdef __cplusplus
}
#endif

#endif /* MIO_WINDOW_H */
