/*
 * mio_window_macos.m — macOS AppKit / QuartzCore 薄 C ABI 垫片。
 * 无全局窗口单例：每个窗口持有独立的 NSWindow、View、CALayer/CAMetalLayer 与事件环形缓冲。
 */

#import <AppKit/AppKit.h>
#import <CoreGraphics/CoreGraphics.h>
#import <CoreText/CoreText.h>
#import <Metal/Metal.h>
#import <QuartzCore/CAMetalLayer.h>
#import <QuartzCore/QuartzCore.h>

#include <limits.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>

#include "mio_window.h"

#define MIO_EVENT_QUEUE_CAP 256

typedef struct {
    int64_t type;
    int64_t key;
    double x;
    double y;
    double dx;
    double dy;
    int64_t button;
    int64_t mods;
    int64_t w;
    int64_t h;
} MioWindowEvent;

typedef struct MioWindowState MioWindowState;

@interface MioWindowDelegate : NSObject <NSWindowDelegate>
@property(nonatomic, assign) MioWindowState *state;
@end

@interface MioWindowView : NSView
@property(nonatomic, assign) MioWindowState *state;
@end

struct MioWindowState {
    __strong NSWindow *window;
    __strong MioWindowDelegate *delegate;
    __strong MioWindowView *view;
    __strong CALayer *software_layer;
    __strong CAMetalLayer *metal_layer;

    int64_t should_close;
    int64_t flags;
    int64_t last_w;
    int64_t last_h;
    int64_t last_fb_w;
    int64_t last_fb_h;
    double scale_factor;

    MioWindowEvent queue[MIO_EVENT_QUEUE_CAP];
    int64_t q_head;
    int64_t q_tail;
    int64_t q_count;
    MioWindowEvent current_event;
};

static void mio_ensure_app_initialized(void) {
    static BOOL s_initialized = NO;
    if (s_initialized) {
        return;
    }
    @autoreleasepool {
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
        [NSApp finishLaunching];
    }
    s_initialized = YES;
}

static int64_t mio_translate_mods(NSEventModifierFlags flags) {
    int64_t mods = 0;
    if (flags & NSEventModifierFlagShift) {
        mods |= MIO_MOD_SHIFT;
    }
    if (flags & NSEventModifierFlagControl) {
        mods |= MIO_MOD_CTRL;
    }
    if (flags & NSEventModifierFlagOption) {
        mods |= MIO_MOD_ALT;
    }
    if (flags & NSEventModifierFlagCommand) {
        mods |= MIO_MOD_SUPER;
    }
    return mods;
}

static void mio_push_event(MioWindowState *st, MioWindowEvent ev) {
    if (!st) {
        return;
    }
    if (st->q_count >= MIO_EVENT_QUEUE_CAP) {
        /* 队列满时丢弃最旧事件，保留最新输入反馈 */
        st->q_head = (st->q_head + 1) % MIO_EVENT_QUEUE_CAP;
        st->q_count -= 1;
    }
    st->queue[st->q_tail] = ev;
    st->q_tail = (st->q_tail + 1) % MIO_EVENT_QUEUE_CAP;
    st->q_count += 1;
}

static void mio_sync_geometry(MioWindowState *st) {
    if (!st || !st->view || !st->window) {
        return;
    }
    NSRect bounds = [st->view bounds];
    NSRect backing = [st->view convertRectToBacking:bounds];
    CGFloat scale = [st->window backingScaleFactor];
    if (scale <= 0.0) {
        scale = 1.0;
    }

    st->last_w = (int64_t)(bounds.size.width + 0.5);
    st->last_h = (int64_t)(bounds.size.height + 0.5);
    st->last_fb_w = (int64_t)(backing.size.width + 0.5);
    st->last_fb_h = (int64_t)(backing.size.height + 0.5);
    st->scale_factor = (double)scale;

    if (st->software_layer) {
        st->software_layer.contentsScale = scale;
        st->software_layer.frame = bounds;
    }
    if (st->metal_layer) {
        st->metal_layer.contentsScale = scale;
        st->metal_layer.frame = bounds;
        CGFloat dw = backing.size.width > 1.0 ? backing.size.width : 1.0;
        CGFloat dh = backing.size.height > 1.0 ? backing.size.height : 1.0;
        st->metal_layer.drawableSize = CGSizeMake(dw, dh);
    }
}

static void mio_free_rgba_copy(void *info, const void *data, size_t size) {
    (void)info;
    (void)size;
    free((void *)data);
}

@implementation MioWindowDelegate

- (BOOL)windowShouldClose:(NSWindow *)sender {
    (void)sender;
    MioWindowState *st = self.state;
    if (st) {
        st->should_close = 1;
        MioWindowEvent ev = {0};
        ev.type = MIO_EV_CLOSE;
        mio_push_event(st, ev);
    }
    return NO;
}

- (void)windowDidResize:(NSNotification *)notification {
    (void)notification;
    MioWindowState *st = self.state;
    if (st) {
        mio_sync_geometry(st);
        MioWindowEvent ev = {0};
        ev.type = MIO_EV_RESIZE;
        ev.w = st->last_w;
        ev.h = st->last_h;
        mio_push_event(st, ev);
    }
}

- (void)windowDidChangeBackingProperties:(NSNotification *)notification {
    (void)notification;
    MioWindowState *st = self.state;
    if (st) {
        mio_sync_geometry(st);
        MioWindowEvent ev = {0};
        ev.type = MIO_EV_RESIZE;
        ev.w = st->last_w;
        ev.h = st->last_h;
        mio_push_event(st, ev);
    }
}

- (void)windowDidBecomeKey:(NSNotification *)notification {
    (void)notification;
    MioWindowState *st = self.state;
    if (st) {
        MioWindowEvent ev = {0};
        ev.type = MIO_EV_FOCUS;
        ev.key = 1;
        mio_push_event(st, ev);
    }
}

- (void)windowDidResignKey:(NSNotification *)notification {
    (void)notification;
    MioWindowState *st = self.state;
    if (st) {
        MioWindowEvent ev = {0};
        ev.type = MIO_EV_FOCUS;
        ev.key = 0;
        mio_push_event(st, ev);
    }
}

@end

@implementation MioWindowView

- (BOOL)acceptsFirstResponder {
    return YES;
}

- (BOOL)isFlipped {
    /* 统一使用左上角为原点的逻辑坐标，便于与 Windows/Linux 和软件帧缓冲对齐 */
    return YES;
}

- (void)mioPushMouseEvent:(NSEvent *)event type:(int64_t)type button:(int64_t)button {
    MioWindowState *st = self.state;
    if (!st) {
        return;
    }
    NSPoint p = [self convertPoint:[event locationInWindow] fromView:nil];
    MioWindowEvent ev = {0};
    ev.type = type;
    ev.x = (double)p.x;
    ev.y = (double)p.y;
    ev.dx = (double)[event deltaX];
    ev.dy = (double)[event deltaY];
    ev.button = button;
    ev.mods = mio_translate_mods([event modifierFlags]);
    mio_push_event(st, ev);
}

- (void)keyDown:(NSEvent *)event {
    MioWindowState *st = self.state;
    if (!st) {
        return;
    }
    MioWindowEvent ev = {0};
    ev.type = MIO_EV_KEY_DOWN;
    ev.key = (int64_t)[event keyCode];
    ev.mods = mio_translate_mods([event modifierFlags]);
    mio_push_event(st, ev);
}

- (void)keyUp:(NSEvent *)event {
    MioWindowState *st = self.state;
    if (!st) {
        return;
    }
    MioWindowEvent ev = {0};
    ev.type = MIO_EV_KEY_UP;
    ev.key = (int64_t)[event keyCode];
    ev.mods = mio_translate_mods([event modifierFlags]);
    mio_push_event(st, ev);
}

- (void)mouseMoved:(NSEvent *)event {
    [self mioPushMouseEvent:event type:MIO_EV_MOUSE_MOVE button:0];
}

- (void)mouseDragged:(NSEvent *)event {
    [self mioPushMouseEvent:event type:MIO_EV_MOUSE_MOVE button:1];
}

- (void)rightMouseDragged:(NSEvent *)event {
    [self mioPushMouseEvent:event type:MIO_EV_MOUSE_MOVE button:2];
}

- (void)mouseDown:(NSEvent *)event {
    [self mioPushMouseEvent:event type:MIO_EV_MOUSE_DOWN button:1];
}

- (void)mouseUp:(NSEvent *)event {
    [self mioPushMouseEvent:event type:MIO_EV_MOUSE_UP button:1];
}

- (void)rightMouseDown:(NSEvent *)event {
    [self mioPushMouseEvent:event type:MIO_EV_MOUSE_DOWN button:2];
}

- (void)rightMouseUp:(NSEvent *)event {
    [self mioPushMouseEvent:event type:MIO_EV_MOUSE_UP button:2];
}

- (void)otherMouseDown:(NSEvent *)event {
    [self mioPushMouseEvent:event type:MIO_EV_MOUSE_DOWN button:(int64_t)[event buttonNumber] + 1];
}

- (void)otherMouseUp:(NSEvent *)event {
    [self mioPushMouseEvent:event type:MIO_EV_MOUSE_UP button:(int64_t)[event buttonNumber] + 1];
}

- (void)scrollWheel:(NSEvent *)event {
    MioWindowState *st = self.state;
    if (!st) {
        return;
    }
    NSPoint p = [self convertPoint:[event locationInWindow] fromView:nil];
    MioWindowEvent ev = {0};
    ev.type = MIO_EV_SCROLL;
    ev.x = (double)p.x;
    ev.y = (double)p.y;
    ev.dx = (double)[event scrollingDeltaX];
    ev.dy = (double)[event scrollingDeltaY];
    ev.mods = mio_translate_mods([event modifierFlags]);
    mio_push_event(st, ev);
}

@end

static NSString *mio_utf8_to_nsstring(const uint8_t *bytes, int64_t len) {
    if (!bytes || len <= 0) {
        return @"";
    }
    NSString *s = [[NSString alloc] initWithBytes:bytes
                                           length:(NSUInteger)len
                                         encoding:NSUTF8StringEncoding];
    return s ? s : @"";
}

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

    @autoreleasepool {
        mio_ensure_app_initialized();

        MioWindowState *st = (MioWindowState *)calloc(1, sizeof(MioWindowState));
        if (!st) {
            return NULL;
        }
        st->flags = flags;

        NSWindowStyleMask mask =
            NSWindowStyleMaskTitled |
            NSWindowStyleMaskClosable |
            NSWindowStyleMaskMiniaturizable;
        if (flags & MIO_WIN_FLAG_RESIZABLE) {
            mask |= NSWindowStyleMaskResizable;
        }

        NSRect rect = NSMakeRect(0, 0, (CGFloat)width, (CGFloat)height);
        NSWindow *window = [[NSWindow alloc] initWithContentRect:rect
                                                       styleMask:mask
                                                         backing:NSBackingStoreBuffered
                                                           defer:NO];
        if (!window) {
            free(st);
            return NULL;
        }

        MioWindowDelegate *delegate = [[MioWindowDelegate alloc] init];
        delegate.state = st;

        MioWindowView *view = [[MioWindowView alloc] initWithFrame:rect];
        view.state = st;
        view.wantsLayer = YES;

        CALayer *software_layer = [CALayer layer];
        software_layer.contentsGravity = kCAGravityResize;
        software_layer.magnificationFilter = kCAFilterLinear;
        software_layer.minificationFilter = kCAFilterLinear;
        view.layer = software_layer;

        [window setReleasedWhenClosed:NO];
        [window setDelegate:delegate];
        [window setContentView:view];
        [window setAcceptsMouseMovedEvents:YES];
        [window setTitle:mio_utf8_to_nsstring(title_utf8, title_len)];
        if (flags & MIO_WIN_FLAG_ALWAYS_ON_TOP) {
            [window setLevel:NSFloatingWindowLevel];
        } else {
            [window setLevel:NSNormalWindowLevel];
        }
        [window center];
        [window makeFirstResponder:view];
        [window makeKeyAndOrderFront:nil];
        [NSApp activateIgnoringOtherApps:YES];

        st->window = window;
        st->delegate = delegate;
        st->view = view;
        st->software_layer = software_layer;
        st->metal_layer = nil;

        mio_sync_geometry(st);
        return (void *)st;
    }
}

void mio_window_destroy(void *win) {
    if (!win) {
        return;
    }
    @autoreleasepool {
        MioWindowState *st = (MioWindowState *)win;
        if (st->delegate) {
            st->delegate.state = NULL;
        }
        if (st->view) {
            st->view.state = NULL;
        }
        if (st->window) {
            [st->window setDelegate:nil];
            [st->window orderOut:nil];
            [st->window close];
        }
        st->metal_layer = nil;
        st->software_layer = nil;
        st->view = nil;
        st->delegate = nil;
        st->window = nil;
        free(st);
    }
}

int64_t mio_window_should_close(void *win) {
    if (!win) {
        return MIO_WIN_ERR_ARG;
    }
    return ((MioWindowState *)win)->should_close ? 1 : 0;
}

int64_t mio_window_set_title(void *win, const uint8_t *title_utf8, int64_t title_len) {
    if (!win || title_len < 0 || (title_len > 0 && !title_utf8)) {
        return MIO_WIN_ERR_ARG;
    }
    @autoreleasepool {
        MioWindowState *st = (MioWindowState *)win;
        if (!st->window) {
            return MIO_WIN_ERR_CREATE;
        }
        [st->window setTitle:mio_utf8_to_nsstring(title_utf8, title_len)];
    }
    return MIO_WIN_OK;
}

int64_t mio_window_width(void *win) {
    if (!win) {
        return MIO_WIN_ERR_ARG;
    }
    return ((MioWindowState *)win)->last_w;
}

int64_t mio_window_height(void *win) {
    if (!win) {
        return MIO_WIN_ERR_ARG;
    }
    return ((MioWindowState *)win)->last_h;
}

int64_t mio_window_fb_width(void *win) {
    if (!win) {
        return MIO_WIN_ERR_ARG;
    }
    return ((MioWindowState *)win)->last_fb_w;
}

int64_t mio_window_fb_height(void *win) {
    if (!win) {
        return MIO_WIN_ERR_ARG;
    }
    return ((MioWindowState *)win)->last_fb_h;
}

double mio_window_scale_factor(void *win) {
    if (!win) {
        return 0.0;
    }
    return ((MioWindowState *)win)->scale_factor;
}

static CGFloat mio_primary_screen_height(void) {
    NSArray<NSScreen *> *screens = [NSScreen screens];
    if ([screens count] > 0) {
        return [screens[0] frame].size.height;
    }
    return 0.0;
}

int64_t mio_window_set_always_on_top(void *win, int64_t enabled) {
    if (!win) {
        return MIO_WIN_ERR_ARG;
    }
    @autoreleasepool {
        MioWindowState *st = (MioWindowState *)win;
        if (!st->window) {
            return MIO_WIN_ERR_CREATE;
        }
        if (enabled) {
            st->flags |= MIO_WIN_FLAG_ALWAYS_ON_TOP;
            [st->window setLevel:NSFloatingWindowLevel];
            [st->window orderFrontRegardless];
        } else {
            st->flags &= ~MIO_WIN_FLAG_ALWAYS_ON_TOP;
            [st->window setLevel:NSNormalWindowLevel];
        }
    }
    return MIO_WIN_OK;
}

int64_t mio_window_set_pos(void *win, int64_t x, int64_t y) {
    if (!win) {
        return MIO_WIN_ERR_ARG;
    }
    @autoreleasepool {
        MioWindowState *st = (MioWindowState *)win;
        if (!st->window) {
            return MIO_WIN_ERR_CREATE;
        }
        NSRect frame = [st->window frame];
        CGFloat screen_h = mio_primary_screen_height();
        CGFloat mac_y = screen_h > 0.0 ? (screen_h - (CGFloat)y - frame.size.height) : (CGFloat)y;
        [st->window setFrameOrigin:NSMakePoint((CGFloat)x, mac_y)];
    }
    return MIO_WIN_OK;
}

int64_t mio_window_pos_x(void *win) {
    if (!win) {
        return MIO_WIN_ERR_ARG;
    }
    @autoreleasepool {
        MioWindowState *st = (MioWindowState *)win;
        if (!st->window) {
            return MIO_WIN_ERR_CREATE;
        }
        return (int64_t)llround([st->window frame].origin.x);
    }
}

int64_t mio_window_pos_y(void *win) {
    if (!win) {
        return MIO_WIN_ERR_ARG;
    }
    @autoreleasepool {
        MioWindowState *st = (MioWindowState *)win;
        if (!st->window) {
            return MIO_WIN_ERR_CREATE;
        }
        NSRect frame = [st->window frame];
        CGFloat screen_h = mio_primary_screen_height();
        if (screen_h > 0.0) {
            return (int64_t)llround(screen_h - (frame.origin.y + frame.size.height));
        }
        return (int64_t)llround(frame.origin.y);
    }
}

int64_t mio_window_poll_event(void *win) {
    if (!win) {
        return MIO_WIN_ERR_ARG;
    }
    MioWindowState *st = (MioWindowState *)win;
    @autoreleasepool {
        /* 仅当窗口队列为空时泵一次 AppKit 事件，避免每次循环丢事件 */
        if (st->q_count == 0) {
            NSEvent *ns_ev = nil;
            while ((ns_ev = [NSApp nextEventMatchingMask:NSEventMaskAny
                                               untilDate:[NSDate distantPast]
                                                  inMode:NSDefaultRunLoopMode
                                                 dequeue:YES]) != nil) {
                [NSApp sendEvent:ns_ev];
            }
            [NSApp updateWindows];
        }
    }

    if (st->q_count == 0) {
        memset(&st->current_event, 0, sizeof(st->current_event));
        return MIO_EV_NONE;
    }

    st->current_event = st->queue[st->q_head];
    st->q_head = (st->q_head + 1) % MIO_EVENT_QUEUE_CAP;
    st->q_count -= 1;
    return st->current_event.type;
}

int64_t mio_event_key(void *win) {
    return win ? ((MioWindowState *)win)->current_event.key : 0;
}

double mio_event_x(void *win) {
    return win ? ((MioWindowState *)win)->current_event.x : 0.0;
}

double mio_event_y(void *win) {
    return win ? ((MioWindowState *)win)->current_event.y : 0.0;
}

double mio_event_dx(void *win) {
    return win ? ((MioWindowState *)win)->current_event.dx : 0.0;
}

double mio_event_dy(void *win) {
    return win ? ((MioWindowState *)win)->current_event.dy : 0.0;
}

int64_t mio_event_button(void *win) {
    return win ? ((MioWindowState *)win)->current_event.button : 0;
}

int64_t mio_event_mods(void *win) {
    return win ? ((MioWindowState *)win)->current_event.mods : 0;
}

int64_t mio_event_w(void *win) {
    return win ? ((MioWindowState *)win)->current_event.w : 0;
}

int64_t mio_event_h(void *win) {
    return win ? ((MioWindowState *)win)->current_event.h : 0;
}

int64_t mio_window_present_rgba(
    void *win,
    const uint8_t *pixels,
    int64_t w,
    int64_t h,
    int64_t stride
) {
    if (!win || !pixels || w <= 0 || h <= 0) {
        return MIO_WIN_ERR_ARG;
    }
    if (w > INT64_MAX / 4 || stride < w * 4 || h > INT64_MAX / stride) {
        return MIO_WIN_ERR_ARG;
    }

    size_t total_bytes = (size_t)(stride * h);
    uint8_t *copy = (uint8_t *)malloc(total_bytes);
    if (!copy) {
        return MIO_WIN_ERR_CREATE;
    }
    memcpy(copy, pixels, total_bytes);

    @autoreleasepool {
        MioWindowState *st = (MioWindowState *)win;
        if (!st->software_layer || !st->view) {
            free(copy);
            return MIO_WIN_ERR_CREATE;
        }
        /* 若之前切到了 CAMetalLayer，切回软件绘制 layer */
        if (st->view.layer != st->software_layer) {
            st->view.layer = st->software_layer;
        }

        CGColorSpaceRef cs = CGColorSpaceCreateDeviceRGB();
        if (!cs) {
            free(copy);
            return MIO_WIN_ERR_CREATE;
        }

        CGDataProviderRef provider = CGDataProviderCreateWithData(
            NULL,
            copy,
            total_bytes,
            mio_free_rgba_copy
        );
        if (!provider) {
            CGColorSpaceRelease(cs);
            free(copy);
            return MIO_WIN_ERR_CREATE;
        }

        CGBitmapInfo bitmap_info =
            kCGBitmapByteOrderDefault | (CGBitmapInfo)kCGImageAlphaPremultipliedLast;
        CGImageRef img = CGImageCreate(
            (size_t)w,
            (size_t)h,
            8,
            32,
            (size_t)stride,
            cs,
            bitmap_info,
            provider,
            NULL,
            false,
            kCGRenderingIntentDefault
        );

        CGDataProviderRelease(provider);
        CGColorSpaceRelease(cs);

        if (!img) {
            return MIO_WIN_ERR_CREATE;
        }

        [CATransaction begin];
        [CATransaction setDisableActions:YES];
        st->software_layer.contents = (__bridge id)img;
        [CATransaction commit];

        CGImageRelease(img);
    }

    return MIO_WIN_OK;
}

void *mio_window_surface_handle(void *win) {
    if (!win) {
        return NULL;
    }
    @autoreleasepool {
        MioWindowState *st = (MioWindowState *)win;
        if (!st->view) {
            return NULL;
        }
        if (st->metal_layer) {
            return (__bridge void *)st->metal_layer;
        }

        id<MTLDevice> dev = MTLCreateSystemDefaultDevice();
        if (!dev) {
            return NULL;
        }

        CAMetalLayer *layer = [CAMetalLayer layer];
        layer.device = dev;
        layer.pixelFormat = MTLPixelFormatBGRA8Unorm;
        layer.framebufferOnly = YES;
        st->metal_layer = layer;
        st->view.wantsLayer = YES;
        st->view.layer = layer;

        mio_sync_geometry(st);
        return (__bridge void *)layer;
    }
}

static CGFloat mio_clamp_norm_u8(int64_t v) {
    if (v < 0) {
        return 0.0;
    }
    if (v > 255) {
        return 1.0;
    }
    return (CGFloat)v / 255.0;
}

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
    if (!out_pixels || out_w <= 0 || out_h <= 0 || text_len < 0) {
        return MIO_WIN_ERR_ARG;
    }
    if (text_len > 0 && !text_utf8) {
        return MIO_WIN_ERR_ARG;
    }
    if (out_w > INT64_MAX / 4 || out_stride < out_w * 4 || out_h > INT64_MAX / out_stride) {
        return MIO_WIN_ERR_ARG;
    }
    if (font_size <= 0.0) {
        font_size = 14.0;
    }

    memset(out_pixels, 0, (size_t)(out_stride * out_h));
    if (text_len == 0) {
        return 0;
    }

    @autoreleasepool {
        NSString *str = mio_utf8_to_nsstring(text_utf8, text_len);
        if (!str || [str length] == 0) {
            return 0;
        }

        CGColorSpaceRef cs = CGColorSpaceCreateDeviceRGB();
        if (!cs) {
            return MIO_WIN_ERR_CREATE;
        }

        CGBitmapInfo bitmap_info =
            kCGBitmapByteOrderDefault | (CGBitmapInfo)kCGImageAlphaPremultipliedLast;
        CGContextRef ctx = CGBitmapContextCreate(
            out_pixels,
            (size_t)out_w,
            (size_t)out_h,
            8,
            (size_t)out_stride,
            cs,
            bitmap_info
        );
        if (!ctx) {
            CGColorSpaceRelease(cs);
            return MIO_WIN_ERR_CREATE;
        }

        CTFontRef font = CTFontCreateUIFontForLanguage(
            kCTFontUIFontSystem,
            (CGFloat)font_size,
            NULL
        );
        if (!font) {
            font = CTFontCreateWithName(CFSTR("Helvetica"), (CGFloat)font_size, NULL);
        }
        if (!font) {
            CGContextRelease(ctx);
            CGColorSpaceRelease(cs);
            return MIO_WIN_ERR_CREATE;
        }

        CGFloat rgba[4] = {
            mio_clamp_norm_u8(r),
            mio_clamp_norm_u8(g),
            mio_clamp_norm_u8(b),
            mio_clamp_norm_u8(a)
        };
        CGColorRef color = CGColorCreate(cs, rgba);
        NSDictionary *attrs = @{
            (__bridge id)kCTFontAttributeName: (__bridge id)font,
            (__bridge id)kCTForegroundColorAttributeName: (__bridge id)color
        };
        NSAttributedString *attr_str =
            [[NSAttributedString alloc] initWithString:str attributes:attrs];
        CTLineRef line = CTLineCreateWithAttributedString((__bridge CFAttributedStringRef)attr_str);

        CGFloat ascent = 0.0;
        CGFloat descent = 0.0;
        CGFloat leading = 0.0;
        double line_w = CTLineGetTypographicBounds(line, &ascent, &descent, &leading);

        /* CGBitmapContext 默认原点在左下角，row 0 在内存顶部；baseline 放顶部下沉 ascent 处保证文字正向 */
        CGFloat baseline_y = (CGFloat)out_h - ceil(ascent);
        if (baseline_y < ceil(descent)) {
            baseline_y = ceil(descent);
        }
        CGContextSetTextMatrix(ctx, CGAffineTransformIdentity);
        CGContextSetTextPosition(ctx, 0.0, baseline_y);
        CGContextSetShouldAntialias(ctx, true);
        CGContextSetAllowsFontSmoothing(ctx, true);
        CGContextSetShouldSmoothFonts(ctx, true);
        CGContextSetAllowsFontSubpixelPositioning(ctx, true);
        CGContextSetShouldSubpixelPositionFonts(ctx, true);
        CTLineDraw(line, ctx);

        CFRelease(line);
        CGColorRelease(color);
        CFRelease(font);
        CGContextRelease(ctx);
        CGColorSpaceRelease(cs);

        int64_t drawn_w = (int64_t)ceil(line_w);
        if (drawn_w < 0) {
            drawn_w = 0;
        }
        if (drawn_w > out_w) {
            drawn_w = out_w;
        }
        return drawn_w;
    }
}

/* ---------------------------------------------------------------------------
 * 6. 应用顶部菜单栏（NSMenu / NSApp.mainMenu）
 * --------------------------------------------------------------------------- */

typedef struct MioMenuState {
    __strong NSMenu *menu;
} MioMenuState;

@interface MioMenuTarget : NSObject
- (void)mioMenuItemAction:(NSMenuItem *)sender;
@end

static __strong NSMenu *s_installed_main_menu = nil;

static MioWindowState *mio_find_menu_target_window(void) {
    NSWindow *candidates[2] = { [NSApp keyWindow], [NSApp mainWindow] };
    for (int i = 0; i < 2; i++) {
        NSWindow *w = candidates[i];
        if (w && [[w contentView] isKindOfClass:[MioWindowView class]]) {
            MioWindowView *v = (MioWindowView *)[w contentView];
            if (v.state) {
                return v.state;
            }
        }
    }
    NSArray<NSWindow *> *ordered = [NSApp orderedWindows];
    for (NSWindow *w in ordered) {
        if (w && [[w contentView] isKindOfClass:[MioWindowView class]]) {
            MioWindowView *v = (MioWindowView *)[w contentView];
            if (v.state) {
                return v.state;
            }
        }
    }
    return NULL;
}

@implementation MioMenuTarget

- (void)mioMenuItemAction:(NSMenuItem *)sender {
    if (!sender) {
        return;
    }
    MioWindowState *st = mio_find_menu_target_window();
    if (!st) {
        return;
    }
    MioWindowEvent ev = {0};
    ev.type = MIO_EV_MENU_ITEM;
    ev.key = (int64_t)[sender tag];
    mio_push_event(st, ev);
}

@end

static MioMenuTarget *mio_shared_menu_target(void) {
    static __strong MioMenuTarget *s_target = nil;
    if (!s_target) {
        s_target = [[MioMenuTarget alloc] init];
    }
    return s_target;
}

static NSEventModifierFlags mio_mods_to_ns_flags(int64_t mods) {
    NSEventModifierFlags flags = 0;
    if (mods & MIO_MOD_SHIFT) {
        flags |= NSEventModifierFlagShift;
    }
    if (mods & MIO_MOD_CTRL) {
        flags |= NSEventModifierFlagControl;
    }
    if (mods & MIO_MOD_ALT) {
        flags |= NSEventModifierFlagOption;
    }
    if (mods & MIO_MOD_SUPER) {
        flags |= NSEventModifierFlagCommand;
    }
    return flags;
}

static NSMenuItem *mio_find_menu_item_recursive(NSMenu *menu, int64_t item_id) {
    if (!menu) {
        return nil;
    }
    for (NSMenuItem *item in [menu itemArray]) {
        if ([item isSeparatorItem]) {
            continue;
        }
        if ([item hasSubmenu]) {
            NSMenuItem *found = mio_find_menu_item_recursive([item submenu], item_id);
            if (found) {
                return found;
            }
            continue;
        }
        if ((int64_t)[item tag] == item_id) {
            return item;
        }
    }
    return nil;
}

void *mio_menu_create(void) {
    @autoreleasepool {
        mio_ensure_app_initialized();
        MioMenuState *ms = (MioMenuState *)calloc(1, sizeof(MioMenuState));
        if (!ms) {
            return NULL;
        }
        NSMenu *menu = [[NSMenu alloc] initWithTitle:@""];
        if (!menu) {
            free(ms);
            return NULL;
        }
        [menu setAutoenablesItems:NO];
        ms->menu = menu;
        return (void *)ms;
    }
}

void mio_menu_destroy(void *menu) {
    if (!menu) {
        return;
    }
    @autoreleasepool {
        MioMenuState *ms = (MioMenuState *)menu;
        ms->menu = nil;
        free(ms);
    }
}

void *mio_menu_add_submenu(void *parent, const uint8_t *title_utf8, int64_t title_len) {
    if (!parent || title_len < 0 || (title_len > 0 && !title_utf8)) {
        return NULL;
    }
    @autoreleasepool {
        MioMenuState *pms = (MioMenuState *)parent;
        if (!pms->menu) {
            return NULL;
        }
        MioMenuState *sms = (MioMenuState *)calloc(1, sizeof(MioMenuState));
        if (!sms) {
            return NULL;
        }
        NSString *title = mio_utf8_to_nsstring(title_utf8, title_len);
        NSMenu *submenu = [[NSMenu alloc] initWithTitle:title];
        if (!submenu) {
            free(sms);
            return NULL;
        }
        [submenu setAutoenablesItems:NO];

        NSMenuItem *holder = [[NSMenuItem alloc] initWithTitle:title
                                                        action:nil
                                                 keyEquivalent:@""];
        [holder setSubmenu:submenu];
        [pms->menu addItem:holder];

        sms->menu = submenu;
        return (void *)sms;
    }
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
    if (!menu || title_len < 0 || key_len < 0) {
        return MIO_WIN_ERR_ARG;
    }
    if ((title_len > 0 && !title_utf8) || (key_len > 0 && !key_equiv_utf8)) {
        return MIO_WIN_ERR_ARG;
    }
    @autoreleasepool {
        MioMenuState *ms = (MioMenuState *)menu;
        if (!ms->menu) {
            return MIO_WIN_ERR_ARG;
        }
        NSString *title = mio_utf8_to_nsstring(title_utf8, title_len);
        NSString *key_equiv = mio_utf8_to_nsstring(key_equiv_utf8, key_len);
        MioMenuTarget *target = mio_shared_menu_target();

        NSMenuItem *item = [[NSMenuItem alloc] initWithTitle:title
                                                      action:@selector(mioMenuItemAction:)
                                               keyEquivalent:key_equiv];
        if (!item) {
            return MIO_WIN_ERR_CREATE;
        }
        [item setTarget:target];
        [item setTag:(NSInteger)item_id];
        [item setEnabled:YES];
        if ([key_equiv length] > 0) {
            NSEventModifierFlags ns_mods = mio_mods_to_ns_flags(mods);
            if (ns_mods == 0) {
                /* macOS 菜单快捷键默认使用 Cmd */
                ns_mods = NSEventModifierFlagCommand;
            }
            [item setKeyEquivalentModifierMask:ns_mods];
        } else {
            [item setKeyEquivalentModifierMask:0];
        }
        [ms->menu addItem:item];
    }
    return MIO_WIN_OK;
}

int64_t mio_menu_add_separator(void *menu) {
    if (!menu) {
        return MIO_WIN_ERR_ARG;
    }
    @autoreleasepool {
        MioMenuState *ms = (MioMenuState *)menu;
        if (!ms->menu) {
            return MIO_WIN_ERR_ARG;
        }
        [ms->menu addItem:[NSMenuItem separatorItem]];
    }
    return MIO_WIN_OK;
}

int64_t mio_menu_set_item_enabled(void *menu, int64_t item_id, int64_t enabled) {
    if (!menu) {
        return MIO_WIN_ERR_ARG;
    }
    @autoreleasepool {
        MioMenuState *ms = (MioMenuState *)menu;
        NSMenuItem *item = mio_find_menu_item_recursive(ms->menu, item_id);
        if (!item) {
            return MIO_WIN_ERR_ARG;
        }
        [item setEnabled:(enabled != 0)];
    }
    return MIO_WIN_OK;
}

int64_t mio_menu_set_item_checked(void *menu, int64_t item_id, int64_t checked) {
    if (!menu) {
        return MIO_WIN_ERR_ARG;
    }
    @autoreleasepool {
        MioMenuState *ms = (MioMenuState *)menu;
        NSMenuItem *item = mio_find_menu_item_recursive(ms->menu, item_id);
        if (!item) {
            return MIO_WIN_ERR_ARG;
        }
        [item setState:(checked != 0 ? NSControlStateValueOn : NSControlStateValueOff)];
    }
    return MIO_WIN_OK;
}

int64_t mio_app_set_menu(void *menu) {
    @autoreleasepool {
        mio_ensure_app_initialized();
        if (!menu) {
            [NSApp setMainMenu:nil];
            s_installed_main_menu = nil;
            return MIO_WIN_OK;
        }
        MioMenuState *ms = (MioMenuState *)menu;
        if (!ms->menu) {
            return MIO_WIN_ERR_ARG;
        }
        s_installed_main_menu = ms->menu;
        [NSApp setMainMenu:s_installed_main_menu];
    }
    return MIO_WIN_OK;
}

/* ---------------------------------------------------------------------------
 * 7. 系统状态栏托盘图标（NSStatusItem / Tray）
 * --------------------------------------------------------------------------- */

typedef struct MioTrayState {
    __strong NSStatusItem *item;
    __strong NSMenu *menu;
} MioTrayState;

void *mio_tray_create(void) {
    @autoreleasepool {
        mio_ensure_app_initialized();
        MioTrayState *ts = (MioTrayState *)calloc(1, sizeof(MioTrayState));
        if (!ts) {
            return NULL;
        }
        NSStatusItem *item =
            [[NSStatusBar systemStatusBar] statusItemWithLength:NSVariableStatusItemLength];
        if (!item) {
            free(ts);
            return NULL;
        }
        ts->item = item;
        ts->menu = nil;
        return (void *)ts;
    }
}

void mio_tray_destroy(void *tray) {
    if (!tray) {
        return;
    }
    @autoreleasepool {
        MioTrayState *ts = (MioTrayState *)tray;
        if (ts->item) {
            [ts->item setMenu:nil];
            [[NSStatusBar systemStatusBar] removeStatusItem:ts->item];
        }
        ts->menu = nil;
        ts->item = nil;
        free(ts);
    }
}

int64_t mio_tray_set_title(void *tray, const uint8_t *title_utf8, int64_t title_len) {
    if (!tray || title_len < 0 || (title_len > 0 && !title_utf8)) {
        return MIO_WIN_ERR_ARG;
    }
    @autoreleasepool {
        MioTrayState *ts = (MioTrayState *)tray;
        if (!ts->item || !ts->item.button) {
            return MIO_WIN_ERR_CREATE;
        }
        ts->item.button.title = mio_utf8_to_nsstring(title_utf8, title_len);
    }
    return MIO_WIN_OK;
}

int64_t mio_tray_set_tooltip(void *tray, const uint8_t *tip_utf8, int64_t tip_len) {
    if (!tray || tip_len < 0 || (tip_len > 0 && !tip_utf8)) {
        return MIO_WIN_ERR_ARG;
    }
    @autoreleasepool {
        MioTrayState *ts = (MioTrayState *)tray;
        if (!ts->item || !ts->item.button) {
            return MIO_WIN_ERR_CREATE;
        }
        ts->item.button.toolTip = mio_utf8_to_nsstring(tip_utf8, tip_len);
    }
    return MIO_WIN_OK;
}

int64_t mio_tray_set_icon_rgba(
    void *tray,
    const uint8_t *pixels,
    int64_t w,
    int64_t h,
    int64_t stride,
    int64_t is_template
) {
    if (!tray || !pixels || w <= 0 || h <= 0) {
        return MIO_WIN_ERR_ARG;
    }
    if (w > INT64_MAX / 4 || stride < w * 4 || h > INT64_MAX / stride) {
        return MIO_WIN_ERR_ARG;
    }

    size_t total_bytes = (size_t)(stride * h);
    uint8_t *copy = (uint8_t *)malloc(total_bytes);
    if (!copy) {
        return MIO_WIN_ERR_CREATE;
    }
    memcpy(copy, pixels, total_bytes);

    @autoreleasepool {
        MioTrayState *ts = (MioTrayState *)tray;
        if (!ts->item || !ts->item.button) {
            free(copy);
            return MIO_WIN_ERR_CREATE;
        }

        CGColorSpaceRef cs = CGColorSpaceCreateDeviceRGB();
        if (!cs) {
            free(copy);
            return MIO_WIN_ERR_CREATE;
        }

        CGDataProviderRef provider = CGDataProviderCreateWithData(
            NULL,
            copy,
            total_bytes,
            mio_free_rgba_copy
        );
        if (!provider) {
            CGColorSpaceRelease(cs);
            free(copy);
            return MIO_WIN_ERR_CREATE;
        }

        CGBitmapInfo bitmap_info =
            kCGBitmapByteOrderDefault | (CGBitmapInfo)kCGImageAlphaPremultipliedLast;
        CGImageRef img = CGImageCreate(
            (size_t)w,
            (size_t)h,
            8,
            32,
            (size_t)stride,
            cs,
            bitmap_info,
            provider,
            NULL,
            false,
            kCGRenderingIntentDefault
        );

        CGDataProviderRelease(provider);
        CGColorSpaceRelease(cs);

        if (!img) {
            return MIO_WIN_ERR_CREATE;
        }

        /* 系统状态栏标准图标高度为 18pt；小图保持原始逻辑尺寸 */
        CGFloat pt_h = h <= 18 ? (CGFloat)h : 18.0;
        CGFloat pt_w = (CGFloat)w * (pt_h / (CGFloat)h);
        NSImage *ns_img = [[NSImage alloc] initWithCGImage:img size:NSMakeSize(pt_w, pt_h)];
        CGImageRelease(img);
        if (!ns_img) {
            return MIO_WIN_ERR_CREATE;
        }

        [ns_img setTemplate:(is_template != 0)];
        ts->item.button.image = ns_img;
        ts->item.button.imagePosition = NSImageLeading;
    }
    return MIO_WIN_OK;
}

int64_t mio_tray_set_menu(void *tray, void *menu) {
    if (!tray) {
        return MIO_WIN_ERR_ARG;
    }
    @autoreleasepool {
        MioTrayState *ts = (MioTrayState *)tray;
        if (!ts->item) {
            return MIO_WIN_ERR_CREATE;
        }
        if (!menu) {
            [ts->item setMenu:nil];
            ts->menu = nil;
            return MIO_WIN_OK;
        }
        MioMenuState *ms = (MioMenuState *)menu;
        if (!ms->menu) {
            return MIO_WIN_ERR_ARG;
        }
        ts->menu = ms->menu;
        [ts->item setMenu:ts->menu];
    }
    return MIO_WIN_OK;
}
