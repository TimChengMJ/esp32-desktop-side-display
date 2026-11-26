#ifndef _SIM_ARDUINO_GFX_H
#define _SIM_ARDUINO_GFX_H
// 模拟器用 Arduino_GFX 兼容桩（只声明 display.h 用到的类型）
#include <stdint.h>

class Arduino_RGB_Display {
public:
  void draw16bitRGBBitmap(int16_t x, int16_t y, uint16_t *bitmap, int16_t w, int16_t h) {
    (void)x; (void)y; (void)bitmap; (void)w; (void)h;
  }
};

#endif
