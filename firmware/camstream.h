#ifndef _CAMSTREAM_H_
#define _CAMSTREAM_H_

#include <Arduino.h>

// 摄像头 MJPEG 拉流：从树莓派的 HTTP 端点拉 MJPEG，解码到 PSRAM 帧缓冲
// 帧格式：480x320 RGB565（横向铺满屏宽）
// 屏幕 480x480：画面放在 y=56（上方留出标题行，下方留给数据胶囊）

#define CAM_W 480
#define CAM_H 320
#define CAM_OUT_W 480
#define CAM_OUT_H 320
#define CAM_POS_X 0
#define CAM_POS_Y 64          // 让出顶部标题条（8+48+8）

// 设置推流地址，如 "http://192.168.1.50:8080/stream.mjpg"
void cam_set_url(const char *url);
const char *cam_get_url();

// 启动/停止拉流任务（必须在 loop 上下文调用，不能在 HTTP 回调里调用）
void cam_start();
void cam_stop();
bool cam_is_running();

// HTTP 回调里只置标志，由 cam_poll() 在 loop 里真正执行
void cam_request_start();
void cam_request_stop();
void cam_poll();

// 取一帧：返回真表示有新帧，fb 指向 320x240 RGB565 缓冲（PSRAM）
bool cam_get_frame(const uint16_t **fb);

// 帧序号（每解码成功一帧 +1），用于避免重复贴同一帧
uint32_t cam_frame_seq();

// 控制是否把解码结果直接写屏幕（只在监控页开启）
void cam_set_display(bool on);

// 统计（供 /api/cam 查询与监控页显示）
struct CamStats {
  uint32_t frames_ok;      // 成功解码帧数
  uint32_t frames_drop;    // 超时/坏帧丢弃数
  uint32_t fps_x100;       // 最近1秒帧率*100
  int32_t  last_frame_ms;  // 单帧解码耗时
  bool     connected;      // 当前是否连着流
  char     err[48];        // 最近一次错误
  // 摄像头/码流信息（G 方案数据卡片用）
  uint16_t src_w, src_h;   // JPEG 实际分辨率
  uint16_t frame_kb_x10;   // 最近一帧大小 *10（KB）
  uint16_t bitrate_kbps;   // 平均码率 Kbps
  uint8_t  subsample;      // 0=4:4:4 1=4:2:2 2=4:2:0
  uint32_t uptime_s;       // 本次拉流持续秒数
};
void cam_get_stats(CamStats *out);

// 启动阶段标记（诊断用）：5=任务已创建，<0=失败
int cam_get_stage();

#endif
