#ifndef _DISPLAY_H
#define _DISPLAY_H

#include <Arduino.h>
#include <lvgl.h>
#include <Arduino_GFX_Library.h>

// 屏幕对象（display.cpp 定义）。监控页直接写 fps 缓冲，绕过 LVGL
extern Arduino_RGB_Display *gfx;

void i2c_init();
void gfx_pre_init();
void display_diag_pattern();

void task_lvgl(void *pvParameters);

// 监控页时置 true，让 LVGL 降频，把资源让给视频
extern volatile bool g_lvgl_throttle;

#endif
