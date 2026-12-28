// Linux X11 kiso/window 冒烟测试（可在 Xvfb 无头环境下运行）。
#include "mio_window.h"

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int main(void) {
    const char *title = "Mio Linux X11 Smoke";
    void *win = mio_window_create(
        (const uint8_t *)title,
        (int64_t)strlen(title),
        320,
        240,
        MIO_WIN_FLAG_RESIZABLE
    );
    if (win == NULL) {
        fprintf(stderr, "FAIL: mio_window_create returned NULL (is DISPLAY / Xvfb set?)\n");
        return 1;
    }

    if (mio_window_width(win) != 320 || mio_window_height(win) != 240) {
        fprintf(stderr, "FAIL: unexpected size %lldx%lld\n",
                (long long)mio_window_width(win),
                (long long)mio_window_height(win));
        mio_window_destroy(win);
        return 1;
    }

    if (mio_window_set_title(win, (const uint8_t *)"Mio Smoke Updated", 17) != MIO_WIN_OK) {
        fprintf(stderr, "FAIL: mio_window_set_title\n");
        mio_window_destroy(win);
        return 1;
    }

    if (mio_window_set_pos(win, 40, 40) != MIO_WIN_OK) {
        fprintf(stderr, "FAIL: mio_window_set_pos\n");
        mio_window_destroy(win);
        return 1;
    }

    if (mio_window_set_always_on_top(win, 1) != MIO_WIN_OK) {
        fprintf(stderr, "FAIL: mio_window_set_always_on_top\n");
        mio_window_destroy(win);
        return 1;
    }

    const int64_t w = 160;
    const int64_t h = 120;
    uint8_t *rgba = (uint8_t *)calloc((size_t)(w * h * 4), 1);
    if (rgba == NULL) {
        mio_window_destroy(win);
        return 1;
    }
    for (int64_t y = 0; y < h; ++y) {
        for (int64_t x = 0; x < w; ++x) {
            uint8_t *px = rgba + (y * w + x) * 4;
            px[0] = (uint8_t)((x * 255) / w);
            px[1] = (uint8_t)((y * 255) / h);
            px[2] = 0xF6;
            px[3] = 0xFF;
        }
    }

    if (mio_window_present_rgba(win, rgba, w, h, w * 4) != MIO_WIN_OK) {
        fprintf(stderr, "FAIL: mio_window_present_rgba\n");
        free(rgba);
        mio_window_destroy(win);
        return 1;
    }
    free(rgba);

    if (mio_window_surface_handle(win) != NULL) {
        fprintf(stderr, "FAIL: expected NULL surface handle in X11 Phase 1\n");
        mio_window_destroy(win);
        return 1;
    }

    if (mio_window_should_close(win) != 0) {
        fprintf(stderr, "FAIL: unexpected should_close=1\n");
        mio_window_destroy(win);
        return 1;
    }

    if (mio_window_raster_text_rgba(NULL, 0, 14.0, 0, 0, 0, 255, NULL, 0, 0, 0) != MIO_WIN_ERR_UNSUPPORTED) {
        fprintf(stderr, "FAIL: expected MIO_WIN_ERR_UNSUPPORTED for raster_text\n");
        mio_window_destroy(win);
        return 1;
    }

    for (int i = 0; i < 4; ++i) {
        (void)mio_window_poll_event(win);
    }

    mio_window_destroy(win);
    printf("LINUX_X11_WINDOW_SMOKE_OK\n");
    return 0;
}
