#!/usr/bin/env python3
"""MJPEG 测试推流服务器（用于在没有树莓派时验证 ESP32 端链路）

生成 320x240 测试图案：移动的色块 + 帧号 + 时间戳，便于判断延迟。
访问 http://<本机IP>:8080/stream.mjpg 即为 MJPEG 流。

依赖: pip install flask pillow
"""
import io
import time
from datetime import datetime

from flask import Flask, Response
from PIL import Image, ImageDraw

app = Flask(__name__)

W, H = 320, 240
FPS = 20


def make_frame(idx: int) -> bytes:
    img = Image.new("RGB", (W, H), (16, 18, 26))
    d = ImageDraw.Draw(img)

    # 横向滚动色条，能直观看出帧是否在更新
    for i in range(8):
        x = (idx * 6 + i * 40) % (W + 40) - 40
        color = ((i * 32) % 256, (255 - i * 30) % 256, (i * 47) % 256)
        d.rectangle([x, 0, x + 39, 60], fill=color)

    # 大号帧号
    d.text((12, 80), f"FRAME {idx}", fill=(240, 230, 220))
    d.text((12, 110), datetime.now().strftime("%H:%M:%S.%f")[:-3], fill=(120, 220, 180))
    d.text((12, 140), f"{W}x{H} @ {FPS}fps", fill=(150, 160, 180))
    d.text((12, 170), "ESP32-S3 MJPEG TEST", fill=(232, 148, 138))

    # 右下角转动的指针，判断是否卡帧
    import math
    cx, cy, r = 260, 200, 26
    ang = idx * 0.35
    d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(120, 200, 240))
    d.line([cx, cy, cx + r * math.cos(ang), cy + r * math.sin(ang)],
           fill=(232, 148, 138), width=3)

    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=70)
    return buf.getvalue()


def gen():
    idx = 0
    interval = 1.0 / FPS
    while True:
        t0 = time.time()
        jpg = make_frame(idx)
        yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
               + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
        idx += 1
        dt = interval - (time.time() - t0)
        if dt > 0:
            time.sleep(dt)


@app.route("/stream.mjpg")
def stream():
    return Response(gen(), mimetype="multipart/x-mixed-replace; boundary=frame")


@app.route("/")
def index():
    return f'<h3>MJPEG test stream</h3><p><a href="/stream.mjpg">/stream.mjpg</a></p>' \
           f'<img src="/stream.mjpg" width="{W}">'


if __name__ == "__main__":
    print(f"MJPEG test server: http://0.0.0.0:8080/stream.mjpg  ({W}x{H} @ {FPS}fps)")
    app.run(host="0.0.0.0", port=8080, threaded=True)
