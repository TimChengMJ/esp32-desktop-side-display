#include "camstream.h"
#include <WiFiClient.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <JPEGDEC.h>
#include <esp_heap_caps.h>
#include "display.h"

static char s_url[128] = "";
static volatile bool s_running = false;
static TaskHandle_t s_task = NULL;

// 帧缓冲：480x480 RGB565（已放大），双缓冲（PSRAM）
static uint16_t *s_fb[2] = {nullptr, nullptr};
static volatile int s_fb_front = 0;    // 当前可读的缓冲
static volatile bool s_has_frame = false;

static CamStats s_stats = {};
static SemaphoreHandle_t s_stat_mutex = NULL;

// JPEG 解码输出目标（420x420 帧缓冲）
static uint16_t *s_draw_fb = nullptr;
static volatile bool s_display_enabled = false;

static void cam_set_err(const char *e) {
  if (!s_stat_mutex) return;
  xSemaphoreTake(s_stat_mutex, portMAX_DELAY);
  strncpy(s_stats.err, e, sizeof(s_stats.err) - 1);
  s_stats.err[sizeof(s_stats.err) - 1] = '\0';
  xSemaphoreGive(s_stat_mutex);
}

// JPEGDEC 回调：480x480 源直接整行拷贝到帧缓冲，无缩放
static int jpeg_draw_cb(JPEGDRAW *pDraw) {
  int x = pDraw->x, y = pDraw->y;
  int w = pDraw->iWidthUsed, h = pDraw->iHeight;
  if (x + w > CAM_W) w = CAM_W - x;
  if (y + h > CAM_H) h = CAM_H - y;
  const uint16_t *src = pDraw->pPixels;
  for (int row = 0; row < h; row++)
    memcpy(s_draw_fb + (y + row) * CAM_OUT_W + x, src + row * pDraw->iWidth, (size_t)w * 2);
  return 1;
}

// 从 multipart MJPEG 流里提取一帧 JPEG（找 SOI ... EOI）
// 简化版：每次从 buf 开头扫描整段。缓冲区通常只装了不到一帧，开销可接受。
static int extract_jpeg(uint8_t *buf, int len, uint8_t **frame_start) {
  int start = -1;
  for (int i = 0; i + 1 < len; i++) {
    if (start < 0) {
      if (buf[i] == 0xFF && buf[i + 1] == 0xD8) start = i;   // SOI
    } else if (buf[i] == 0xFF && buf[i + 1] == 0xD9) {       // EOI
      *frame_start = buf + start;
      return (i + 2) - start;
    }
  }
  return 0;
}

static void cam_task(void *param) {
  // JPEGDEC 内含 JPEGIMAGE（Huffman 表 + MCU 缓冲），体积远超 8KB 栈，
  // 必须放静态/堆，不能放栈上，否则整任务栈溢出直接复位。
  JPEGDEC *jpeg = new JPEGDEC();
  if (!jpeg) { s_running = false; s_task = NULL; vTaskDelete(NULL); return; }
  // 接收缓冲：一帧 320x240 JPEG 通常 < 40KB，留 64KB（PSRAM）
  uint8_t *rxbuf = (uint8_t *)heap_caps_malloc(128 * 1024, MALLOC_CAP_SPIRAM);
  if (!rxbuf) {
    cam_set_err("rxbuf alloc fail");
    s_running = false;
    s_task = NULL;
    vTaskDelete(NULL);
    return;
  }

  unsigned long fps_window_start = millis();
  uint32_t fps_window_count = 0;
  uint32_t fps_window_bytes = 0;
  uint32_t start_ms = millis();

  while (s_running) {
    if (WiFi.status() != WL_CONNECTED) {
      cam_set_err("wifi down");
      vTaskDelay(pdMS_TO_TICKS(1000));
      continue;
    }

    HTTPClient http;
    http.setReuse(false);
    http.setTimeout(4000);
    if (!http.begin(s_url)) {
      cam_set_err("http begin fail");
      vTaskDelay(pdMS_TO_TICKS(1000));
      continue;
    }
    // 用流式读取，拿不到 Content-Length 也不会卡死
    int code = http.GET();
    if (code != HTTP_CODE_OK) {
      snprintf((char *)rxbuf, 48, "http %d", code);
      cam_set_err((char *)rxbuf);
      http.end();
      vTaskDelay(pdMS_TO_TICKS(1500));
      continue;
    }
    cam_set_err("");
    if (s_stat_mutex) {
      xSemaphoreTake(s_stat_mutex, portMAX_DELAY);
      s_stats.connected = true;
      s_stats.uptime_s = 0;
      xSemaphoreGive(s_stat_mutex);
    }

    WiFiClient *stream = http.getStreamPtr();
    int filled = 0;

    while (s_running && http.connected()) {
      size_t avail = stream->available();
      if (avail == 0) {
        // 数据没来：用短超时阻塞读，让出 CPU 但不再固定睡 2ms
        // （固定 2ms 会把吞吐锁死在约 0.4Mbps，这是之前帧率上不去的真因）
        if (!stream->connected()) break;
        vTaskDelay(1);
        continue;
      }
      int want = avail;
      if (filled + want > 128 * 1024) want = 128 * 1024 - filled;
      if (want <= 0) { filled = 0; continue; }
      int n = stream->read(rxbuf + filled, want);
      if (n <= 0) break;
      filled += n;

      // 尝试从缓冲里捞出完整帧
      uint8_t *frame = nullptr;
      int flen = extract_jpeg(rxbuf, filled, &frame);
      if (flen > 0) {
        fps_window_bytes += flen;
        // 解码到后缓冲，成功后切换
        int back = s_fb_front ^ 1;
        s_draw_fb = s_fb[back];
        uint32_t t0 = millis();
        if (jpeg->openRAM(frame, flen, jpeg_draw_cb)) {
          jpeg->setPixelType(RGB565_LITTLE_ENDIAN);
          jpeg->decode(0, 0, 0);
          // 采集码流信息（openRAM 之后、close 之前读取）
          int sw = jpeg->getWidth(), sh = jpeg->getHeight(), ss = jpeg->getSubSample();
          jpeg->close();
          s_fb_front = back;
          s_has_frame = true;
          // 解码完成后立刻写屏（在解码任务上下文，避免跨核抢 PSRAM 总线）
          if (s_display_enabled) {
            gfx->draw16bitRGBBitmap(CAM_POS_X, CAM_POS_Y, s_fb[back], CAM_OUT_W, CAM_OUT_H);
          }
          fps_window_count++;
          // 每秒结算一次帧率与码率
          unsigned long now_ms = millis();
          if (now_ms - fps_window_start >= 1000) {
            float secs = (now_ms - fps_window_start) / 1000.0f;
            float fps = fps_window_count / secs;
            if (s_stat_mutex) {
              xSemaphoreTake(s_stat_mutex, portMAX_DELAY);
              s_stats.fps_x100 = (uint32_t)(fps * 100);
              // 码率 = 本窗口字节数 * 8 / 1000 / 秒
              s_stats.bitrate_kbps = (uint16_t)(fps_window_bytes * 8 / 1000 / secs);
              xSemaphoreGive(s_stat_mutex);
            }
            fps_window_start = now_ms;
            fps_window_count = 0;
            fps_window_bytes = 0;
          }
          if (s_stat_mutex) {
            xSemaphoreTake(s_stat_mutex, portMAX_DELAY);
            s_stats.frames_ok++;
            s_stats.last_frame_ms = (int32_t)(millis() - t0);
            s_stats.src_w = (uint16_t)sw;
            s_stats.src_h = (uint16_t)sh;
            s_stats.frame_kb_x10 = (uint16_t)(flen * 10 / 1024);
            s_stats.subsample = (uint8_t)(ss == 0 ? 0 : (ss == 2 ? 2 : 1));
            s_stats.uptime_s = (millis() - start_ms) / 1000;
            xSemaphoreGive(s_stat_mutex);
          }
        } else {
          if (s_stat_mutex) {
            xSemaphoreTake(s_stat_mutex, portMAX_DELAY);
            s_stats.frames_drop++;
            xSemaphoreGive(s_stat_mutex);
          }
        }
        // 丢弃已消费的数据，保留 EOI 之后的残余
        int consumed = (int)(frame - rxbuf) + flen;
        int left = filled - consumed;
        if (left > 0) memmove(rxbuf, rxbuf + consumed, left);
        filled = left > 0 ? left : 0;
      } else if (filled >= 128 * 1024) {
        // 缓冲满还没找到完整帧，丢弃重新对齐
        if (s_stat_mutex) {
          xSemaphoreTake(s_stat_mutex, portMAX_DELAY);
          s_stats.frames_drop++;
          xSemaphoreGive(s_stat_mutex);
        }
        filled = 0;
      }
    }

    http.end();
    if (s_stat_mutex) {
      xSemaphoreTake(s_stat_mutex, portMAX_DELAY);
      s_stats.connected = false;
      xSemaphoreGive(s_stat_mutex);
    }

    if (s_running) vTaskDelay(pdMS_TO_TICKS(200));   // 断流后稍等再重连
  }

  delete jpeg;
  heap_caps_free(rxbuf);
  s_task = NULL;
  vTaskDelete(NULL);
}

void cam_set_url(const char *url) {
  strncpy(s_url, url, sizeof(s_url) - 1);
  s_url[sizeof(s_url) - 1] = '\0';
}

const char *cam_get_url() { return s_url; }

// 只置标志；实际启动在 cam_poll() 里做（loop 上下文），
// 避免在 WebServer 回调里创建任务导致重启。
static volatile bool s_start_req = false;
static volatile bool s_stop_req = false;

void cam_request_start() { s_start_req = true; }
void cam_request_stop()  { s_stop_req = true; }

bool cam_is_running() { return s_running; }

// 只有在监控页时才直接写屏幕（避免覆盖其他页面）
void cam_set_display(bool on) { s_display_enabled = on; }

// 启动阶段标记，供 /api/cam 查询定位问题
static volatile int s_stage = 0;

void cam_start() {
  if (s_running) return;
  s_stage = 1;
  if (s_url[0] == '\0') { cam_set_err("no url"); s_stage = -1; return; }

  s_stage = 2;
  if (!s_stat_mutex) s_stat_mutex = xSemaphoreCreateMutex();
  s_stage = 3;
  for (int i = 0; i < 2; i++) {
    if (!s_fb[i]) s_fb[i] = (uint16_t *)heap_caps_malloc(CAM_OUT_W * CAM_OUT_H * 2, MALLOC_CAP_SPIRAM);
    if (!s_fb[i]) { cam_set_err("fb alloc fail"); s_stage = -3; return; }
  }
  s_stage = 4;
  s_has_frame = false;
  s_running = true;
  BaseType_t ok = xTaskCreatePinnedToCore(cam_task, "cam_task", 12288, NULL, 6, &s_task, 1);
  s_stage = ok == pdPASS ? 5 : -5;
  if (ok != pdPASS) { s_running = false; cam_set_err("task create fail"); }
}

int cam_get_stage() { return s_stage; }

void cam_stop() {
  s_running = false;
}

// loop 里调用：处理 HTTP 请求标记的启停
void cam_poll() {
  if (s_stop_req) {
    s_stop_req = false;
    cam_stop();
  }
  if (s_start_req) {
    s_start_req = false;
    cam_start();
  }
}

bool cam_get_frame(const uint16_t **fb) {
  if (!s_has_frame || !fb) return false;
  *fb = s_fb[s_fb_front];
  return true;
}

uint32_t cam_frame_seq() { return s_stats.frames_ok; }

void cam_get_stats(CamStats *out) {
  if (!out) return;
  if (s_stat_mutex) {
    xSemaphoreTake(s_stat_mutex, portMAX_DELAY);
    *out = s_stats;
    xSemaphoreGive(s_stat_mutex);
  } else {
    memset(out, 0, sizeof(*out));
  }
}
