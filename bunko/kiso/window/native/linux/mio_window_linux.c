// Mio kiso/window Linux X11 原生薄 C ABI 垫片（Layer 0）。
// 使用 Xlib + XPutImage 提交软件 RGBA8 帧缓冲，不依赖 GTK/Qt 等重型框架。
// 遵循 include/mio_window.h 的纯标量 ABI 契约；GPU 表面与可选菜单/托盘暂返回未支持。

#include "mio_window.h"

#include <X11/Xatom.h>
#include <X11/Xlib.h>
#include <X11/Xutil.h>

#include <stdint.h>
#include <stdlib.h>
#include <string.h>

typedef struct {
    Display *dpy;
    int screen;
    Window xwin;
    GC gc;
    Visual *visual;
    int depth;
    Atom wm_delete;
    Atom net_wm_name;
    Atom net_wm_state;
    Atom net_wm_state_above;
    Atom utf8_string;

    int64_t width;
    int64_t height;
    int64_t pos_x;
    int64_t pos_y;
    int64_t should_close;
    int64_t always_on_top;

    /* 最近一次 poll_event 刷新的事件快照 */
    int64_t ev_key;
    double ev_x;
    double ev_y;
    double ev_dx;
    double ev_dy;
    int64_t ev_button;
    int64_t ev_mods;
    int64_t ev_w;
    int64_t ev_h;
    double last_mouse_x;
    double last_mouse_y;
    int has_last_mouse;

    /* 复用的 32-bit 像素转换缓冲（供 XPutImage 使用） */
    uint8_t *xbuf;
    size_t xbuf_cap;
} MioLinuxWindow;

static int64_t mio_x11_mods(unsigned int state) {
    int64_t mods = 0;
    if (state & ShiftMask) {
        mods |= MIO_MOD_SHIFT;
    }
    if (state & ControlMask) {
        mods |= MIO_MOD_CTRL;
    }
    if (state & Mod1Mask) {
        mods |= MIO_MOD_ALT;
    }
    if (state & Mod4Mask) {
        mods |= MIO_MOD_SUPER;
    }
    return mods;
}

static void mio_x11_reset_event(MioLinuxWindow *w) {
    w->ev_key = 0;
    w->ev_x = 0.0;
    w->ev_y = 0.0;
    w->ev_dx = 0.0;
    w->ev_dy = 0.0;
    w->ev_button = 0;
    w->ev_mods = 0;
    w->ev_w = 0;
    w->ev_h = 0;
}

static char *mio_dup_utf8(const uint8_t *src, int64_t len) {
    if (src == NULL || len < 0) {
        return NULL;
    }
    char *out = (char *)malloc((size_t)len + 1u);
    if (out == NULL) {
        return NULL;
    }
    if (len > 0) {
        memcpy(out, src, (size_t)len);
    }
    out[len] = '\0';
    return out;
}

static void mio_apply_title(MioLinuxWindow *w, const uint8_t *title_utf8, int64_t title_len) {
    char *cstr = mio_dup_utf8(title_utf8, title_len);
    if (cstr == NULL) {
        return;
    }
    XStoreName(w->dpy, w->xwin, cstr);
    XChangeProperty(
        w->dpy,
        w->xwin,
        w->net_wm_name,
        w->utf8_string,
        8,
        PropModeReplace,
        (const unsigned char *)cstr,
        (int)title_len
    );
    free(cstr);
}

static int mio_mask_shift(unsigned long mask) {
    int shift = 0;
    if (mask == 0) {
        return 0;
    }
    while ((mask & 1UL) == 0UL && shift < 32) {
        mask >>= 1;
        shift++;
    }
    return shift;
}

static unsigned long mio_pack_rgb(unsigned long r, unsigned long g, unsigned long b,
                                  int r_shift, int g_shift, int b_shift,
                                  unsigned long r_mask, unsigned long g_mask, unsigned long b_mask) {
    return (((r << r_shift) & r_mask) | ((g << g_shift) & g_mask) | ((b << b_shift) & b_mask));
}

/* 1. 生命周期 */

void *mio_window_create(
    const uint8_t *title_utf8,
    int64_t title_len,
    int64_t width,
    int64_t height,
    int64_t flags
) {
    if (width <= 0 || height <= 0 || title_len < 0) {
        return NULL;
    }

    Display *dpy = XOpenDisplay(NULL);
    if (dpy == NULL) {
        return NULL;
    }

    MioLinuxWindow *w = (MioLinuxWindow *)calloc(1, sizeof(MioLinuxWindow));
    if (w == NULL) {
        XCloseDisplay(dpy);
        return NULL;
    }

    w->dpy = dpy;
    w->screen = DefaultScreen(dpy);
    w->visual = DefaultVisual(dpy, w->screen);
    w->depth = DefaultDepth(dpy, w->screen);
    w->width = width;
    w->height = height;

    Window root = RootWindow(dpy, w->screen);
    unsigned long black = BlackPixel(dpy, w->screen);
    unsigned long white = WhitePixel(dpy, w->screen);

    w->xwin = XCreateSimpleWindow(
        dpy,
        root,
        0,
        0,
        (unsigned int)width,
        (unsigned int)height,
        0,
        black,
        white
    );
    if (w->xwin == 0) {
        XCloseDisplay(dpy);
        free(w);
        return NULL;
    }

    w->wm_delete = XInternAtom(dpy, "WM_DELETE_WINDOW", False);
    w->net_wm_name = XInternAtom(dpy, "_NET_WM_NAME", False);
    w->net_wm_state = XInternAtom(dpy, "_NET_WM_STATE", False);
    w->net_wm_state_above = XInternAtom(dpy, "_NET_WM_STATE_ABOVE", False);
    w->utf8_string = XInternAtom(dpy, "UTF8_STRING", False);
    XSetWMProtocols(dpy, w->xwin, &w->wm_delete, 1);

    long ev_mask = ExposureMask | StructureNotifyMask | KeyPressMask | KeyReleaseMask |
                   ButtonPressMask | ButtonReleaseMask | PointerMotionMask | FocusChangeMask;
    XSelectInput(dpy, w->xwin, ev_mask);

    if ((flags & MIO_WIN_FLAG_RESIZABLE) == 0) {
        XSizeHints *hints = XAllocSizeHints();
        if (hints != NULL) {
            hints->flags = PMinSize | PMaxSize;
            hints->min_width = (int)width;
            hints->min_height = (int)height;
            hints->max_width = (int)width;
            hints->max_height = (int)height;
            XSetWMNormalHints(dpy, w->xwin, hints);
            XFree(hints);
        }
    }

    if (title_utf8 != NULL && title_len > 0) {
        mio_apply_title(w, title_utf8, title_len);
    }

    w->gc = XCreateGC(dpy, w->xwin, 0, NULL);
    XMapWindow(dpy, w->xwin);

    if (flags & MIO_WIN_FLAG_ALWAYS_ON_TOP) {
        (void)mio_window_set_always_on_top(w, 1);
    }

    XFlush(dpy);
    return w;
}

void mio_window_destroy(void *win) {
    if (win == NULL) {
        return;
    }
    MioLinuxWindow *w = (MioLinuxWindow *)win;
    free(w->xbuf);
    w->xbuf = NULL;
    w->xbuf_cap = 0;

    if (w->dpy != NULL) {
        if (w->gc != NULL) {
            XFreeGC(w->dpy, w->gc);
            w->gc = NULL;
        }
        if (w->xwin != 0) {
            XDestroyWindow(w->dpy, w->xwin);
            w->xwin = 0;
        }
        XFlush(w->dpy);
        XCloseDisplay(w->dpy);
        w->dpy = NULL;
    }
    free(w);
}

int64_t mio_window_should_close(void *win) {
    if (win == NULL) {
        return 1;
    }
    return ((MioLinuxWindow *)win)->should_close;
}

int64_t mio_window_set_title(void *win, const uint8_t *title_utf8, int64_t title_len) {
    if (win == NULL || title_utf8 == NULL || title_len < 0) {
        return MIO_WIN_ERR_ARG;
    }
    MioLinuxWindow *w = (MioLinuxWindow *)win;
    mio_apply_title(w, title_utf8, title_len);
    XFlush(w->dpy);
    return MIO_WIN_OK;
}

/* 2. 几何、定位、层级与 HiDPI */

int64_t mio_window_width(void *win) {
    return win != NULL ? ((MioLinuxWindow *)win)->width : 0;
}

int64_t mio_window_height(void *win) {
    return win != NULL ? ((MioLinuxWindow *)win)->height : 0;
}

int64_t mio_window_fb_width(void *win) {
    return mio_window_width(win);
}

int64_t mio_window_fb_height(void *win) {
    return mio_window_height(win);
}

double mio_window_scale_factor(void *win) {
    (void)win;
    return 1.0;
}

int64_t mio_window_set_always_on_top(void *win, int64_t enabled) {
    if (win == NULL) {
        return MIO_WIN_ERR_ARG;
    }
    MioLinuxWindow *w = (MioLinuxWindow *)win;
    XEvent ev;
    memset(&ev, 0, sizeof(ev));
    ev.xclient.type = ClientMessage;
    ev.xclient.window = w->xwin;
    ev.xclient.message_type = w->net_wm_state;
    ev.xclient.format = 32;
    ev.xclient.data.l[0] = enabled ? 1L : 0L; /* _NET_WM_STATE_ADD / _REMOVE */
    ev.xclient.data.l[1] = (long)w->net_wm_state_above;
    ev.xclient.data.l[2] = 0L;
    ev.xclient.data.l[3] = 1L;
    ev.xclient.data.l[4] = 0L;

    Window root = RootWindow(w->dpy, w->screen);
    XSendEvent(w->dpy, root, False, SubstructureRedirectMask | SubstructureNotifyMask, &ev);
    XFlush(w->dpy);
    w->always_on_top = enabled ? 1 : 0;
    return MIO_WIN_OK;
}

int64_t mio_window_set_pos(void *win, int64_t x, int64_t y) {
    if (win == NULL) {
        return MIO_WIN_ERR_ARG;
    }
    MioLinuxWindow *w = (MioLinuxWindow *)win;
    XMoveWindow(w->dpy, w->xwin, (int)x, (int)y);
    XFlush(w->dpy);
    w->pos_x = x;
    w->pos_y = y;
    return MIO_WIN_OK;
}

int64_t mio_window_pos_x(void *win) {
    return win != NULL ? ((MioLinuxWindow *)win)->pos_x : 0;
}

int64_t mio_window_pos_y(void *win) {
    return win != NULL ? ((MioLinuxWindow *)win)->pos_y : 0;
}

/* 3. 非阻塞事件轮询 */

int64_t mio_window_poll_event(void *win) {
    if (win == NULL) {
        return MIO_EV_NONE;
    }
    MioLinuxWindow *w = (MioLinuxWindow *)win;
    mio_x11_reset_event(w);

    while (XPending(w->dpy) > 0) {
        XEvent ev;
        XNextEvent(w->dpy, &ev);

        switch (ev.type) {
            case ClientMessage:
                if ((Atom)ev.xclient.data.l[0] == w->wm_delete) {
                    w->should_close = 1;
                    return MIO_EV_CLOSE;
                }
                break;

            case ConfigureNotify:
                w->pos_x = (int64_t)ev.xconfigure.x;
                w->pos_y = (int64_t)ev.xconfigure.y;
                if (ev.xconfigure.width != (int)w->width ||
                    ev.xconfigure.height != (int)w->height) {
                    w->width = (int64_t)ev.xconfigure.width;
                    w->height = (int64_t)ev.xconfigure.height;
                    w->ev_w = w->width;
                    w->ev_h = w->height;
                    return MIO_EV_RESIZE;
                }
                break;

            case KeyPress:
                w->ev_key = (int64_t)XLookupKeysym(&ev.xkey, 0);
                w->ev_mods = mio_x11_mods(ev.xkey.state);
                return MIO_EV_KEY_DOWN;

            case KeyRelease:
                w->ev_key = (int64_t)XLookupKeysym(&ev.xkey, 0);
                w->ev_mods = mio_x11_mods(ev.xkey.state);
                return MIO_EV_KEY_UP;

            case MotionNotify: {
                double mx = (double)ev.xmotion.x;
                double my = (double)ev.xmotion.y;
                w->ev_x = mx;
                w->ev_y = my;
                if (w->has_last_mouse) {
                    w->ev_dx = mx - w->last_mouse_x;
                    w->ev_dy = my - w->last_mouse_y;
                }
                w->last_mouse_x = mx;
                w->last_mouse_y = my;
                w->has_last_mouse = 1;
                w->ev_mods = mio_x11_mods(ev.xmotion.state);
                return MIO_EV_MOUSE_MOVE;
            }

            case ButtonPress:
                w->ev_x = (double)ev.xbutton.x;
                w->ev_y = (double)ev.xbutton.y;
                w->ev_mods = mio_x11_mods(ev.xbutton.state);
                if (ev.xbutton.button == Button4) {
                    w->ev_dy = 1.0;
                    return MIO_EV_SCROLL;
                }
                if (ev.xbutton.button == Button5) {
                    w->ev_dy = -1.0;
                    return MIO_EV_SCROLL;
                }
                if (ev.xbutton.button == 6) {
                    w->ev_dx = -1.0;
                    return MIO_EV_SCROLL;
                }
                if (ev.xbutton.button == 7) {
                    w->ev_dx = 1.0;
                    return MIO_EV_SCROLL;
                }
                w->ev_button = (int64_t)ev.xbutton.button;
                return MIO_EV_MOUSE_DOWN;

            case ButtonRelease:
                if (ev.xbutton.button >= Button4 && ev.xbutton.button <= 7) {
                    break;
                }
                w->ev_x = (double)ev.xbutton.x;
                w->ev_y = (double)ev.xbutton.y;
                w->ev_button = (int64_t)ev.xbutton.button;
                w->ev_mods = mio_x11_mods(ev.xbutton.state);
                return MIO_EV_MOUSE_UP;

            case FocusIn:
                w->ev_key = 1;
                return MIO_EV_FOCUS;

            case FocusOut:
                w->ev_key = 0;
                return MIO_EV_FOCUS;

            default:
                break;
        }
    }

    return MIO_EV_NONE;
}

int64_t mio_event_key(void *win) {
    return win != NULL ? ((MioLinuxWindow *)win)->ev_key : 0;
}

double mio_event_x(void *win) {
    return win != NULL ? ((MioLinuxWindow *)win)->ev_x : 0.0;
}

double mio_event_y(void *win) {
    return win != NULL ? ((MioLinuxWindow *)win)->ev_y : 0.0;
}

double mio_event_dx(void *win) {
    return win != NULL ? ((MioLinuxWindow *)win)->ev_dx : 0.0;
}

double mio_event_dy(void *win) {
    return win != NULL ? ((MioLinuxWindow *)win)->ev_dy : 0.0;
}

int64_t mio_event_button(void *win) {
    return win != NULL ? ((MioLinuxWindow *)win)->ev_button : 0;
}

int64_t mio_event_mods(void *win) {
    return win != NULL ? ((MioLinuxWindow *)win)->ev_mods : 0;
}

int64_t mio_event_w(void *win) {
    return win != NULL ? ((MioLinuxWindow *)win)->ev_w : 0;
}

int64_t mio_event_h(void *win) {
    return win != NULL ? ((MioLinuxWindow *)win)->ev_h : 0;
}

/* 4. 双渲染出口 */

int64_t mio_window_present_rgba(
    void *win,
    const uint8_t *pixels,
    int64_t w_in,
    int64_t h_in,
    int64_t stride
) {
    if (win == NULL || pixels == NULL || w_in <= 0 || h_in <= 0 || stride < w_in * 4) {
        return MIO_WIN_ERR_ARG;
    }

    MioLinuxWindow *w = (MioLinuxWindow *)win;
    int64_t dst_w = w->width > 0 ? w->width : w_in;
    int64_t dst_h = w->height > 0 ? w->height : h_in;

    if (dst_w <= 0 || dst_h <= 0) {
        return MIO_WIN_ERR_ARG;
    }

    size_t needed = (size_t)dst_w * (size_t)dst_h * 4u;
    if (needed > w->xbuf_cap) {
        uint8_t *new_buf = (uint8_t *)realloc(w->xbuf, needed);
        if (new_buf == NULL) {
            return MIO_WIN_ERR_CREATE;
        }
        w->xbuf = new_buf;
        w->xbuf_cap = needed;
    }

    unsigned long r_mask = w->visual->red_mask ? w->visual->red_mask : 0x00FF0000UL;
    unsigned long g_mask = w->visual->green_mask ? w->visual->green_mask : 0x0000FF00UL;
    unsigned long b_mask = w->visual->blue_mask ? w->visual->blue_mask : 0x000000FFUL;
    int r_shift = mio_mask_shift(r_mask);
    int g_shift = mio_mask_shift(g_mask);
    int b_shift = mio_mask_shift(b_mask);

    uint32_t *dst32 = (uint32_t *)w->xbuf;
    for (int64_t y = 0; y < dst_h; ++y) {
        int64_t sy = (y * h_in) / dst_h;
        const uint8_t *row = pixels + sy * stride;
        uint32_t *out = dst32 + y * dst_w;
        for (int64_t x = 0; x < dst_w; ++x) {
            int64_t sx = (x * w_in) / dst_w;
            const uint8_t *px = row + sx * 4;
            out[x] = (uint32_t)mio_pack_rgb(
                px[0], px[1], px[2],
                r_shift, g_shift, b_shift,
                r_mask, g_mask, b_mask
            );
        }
    }

    XImage *img = XCreateImage(
        w->dpy,
        w->visual,
        (unsigned int)w->depth,
        ZPixmap,
        0,
        (char *)w->xbuf,
        (unsigned int)dst_w,
        (unsigned int)dst_h,
        32,
        (int)(dst_w * 4)
    );
    if (img == NULL) {
        return MIO_WIN_ERR_CREATE;
    }

    XPutImage(w->dpy, w->xwin, w->gc, img, 0, 0, 0, 0, (unsigned int)dst_w, (unsigned int)dst_h);
    XFlush(w->dpy);

    /* 将 data 置空后再销毁 XImage，避免释放复用的 w->xbuf。 */
    img->data = NULL;
    XDestroyImage(img);
    return MIO_WIN_OK;
}

void *mio_window_surface_handle(void *win) {
    (void)win;
    return NULL;
}

/* 5. 可选文本光栅化（Linux 首版暂未接入 FreeType/Pango） */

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
) {
    (void)text_utf8;
    (void)text_len;
    (void)font_size;
    (void)r;
    (void)g;
    (void)b;
    (void)a;
    (void)out_pixels;
    (void)out_w;
    (void)out_h;
    (void)out_stride;
    return MIO_WIN_ERR_UNSUPPORTED;
}

/* 6. 应用菜单栏与 7. 系统托盘（Linux 首版占位，返回未支持） */

void *mio_menu_create(void) {
    return NULL;
}

void mio_menu_destroy(void *menu) {
    (void)menu;
}

void *mio_menu_add_submenu(void *parent, const uint8_t *title_utf8, int64_t title_len) {
    (void)parent;
    (void)title_utf8;
    (void)title_len;
    return NULL;
}

int64_t mio_menu_add_item(
    void *menu,
    int64_t item_id,
    const uint8_t *title_utf8,
    int64_t title_len,
    const uint8_t *key_equiv_utf8,
    int64_t key_len,
    int64_t mods
) {
    (void)menu;
    (void)item_id;
    (void)title_utf8;
    (void)title_len;
    (void)key_equiv_utf8;
    (void)key_len;
    (void)mods;
    return MIO_WIN_ERR_UNSUPPORTED;
}

int64_t mio_menu_add_separator(void *menu) {
    (void)menu;
    return MIO_WIN_ERR_UNSUPPORTED;
}

int64_t mio_menu_set_item_enabled(void *menu, int64_t item_id, int64_t enabled) {
    (void)menu;
    (void)item_id;
    (void)enabled;
    return MIO_WIN_ERR_UNSUPPORTED;
}

int64_t mio_menu_set_item_checked(void *menu, int64_t item_id, int64_t checked) {
    (void)menu;
    (void)item_id;
    (void)checked;
    return MIO_WIN_ERR_UNSUPPORTED;
}

int64_t mio_app_set_menu(void *menu) {
    (void)menu;
    return MIO_WIN_ERR_UNSUPPORTED;
}

void *mio_tray_create(void) {
    return NULL;
}

void mio_tray_destroy(void *tray) {
    (void)tray;
}

int64_t mio_tray_set_title(void *tray, const uint8_t *title_utf8, int64_t title_len) {
    (void)tray;
    (void)title_utf8;
    (void)title_len;
    return MIO_WIN_ERR_UNSUPPORTED;
}

int64_t mio_tray_set_tooltip(void *tray, const uint8_t *tip_utf8, int64_t tip_len) {
    (void)tray;
    (void)tip_utf8;
    (void)tip_len;
    return MIO_WIN_ERR_UNSUPPORTED;
}

int64_t mio_tray_set_icon_rgba(
    void *tray,
    const uint8_t *pixels,
    int64_t w,
    int64_t h,
    int64_t stride,
    int64_t is_template
) {
    (void)tray;
    (void)pixels;
    (void)w;
    (void)h;
    (void)stride;
    (void)is_template;
    return MIO_WIN_ERR_UNSUPPORTED;
}

int64_t mio_tray_set_menu(void *tray, void *menu) {
    (void)tray;
    (void)menu;
    return MIO_WIN_ERR_UNSUPPORTED;
}
