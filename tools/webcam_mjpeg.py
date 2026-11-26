#!/usr/bin/env python3
"""Windows 摄像头 → MJPEG 推流服务器（供 ESP32 副屏拉流）

用 OpenCV 抓本机摄像头，缩放到 320x240，JPEG 压缩后以 MJPEG 流提供。

用法:
    pip install opencv-python flask
    python webcam_mjpeg.py              # 默认摄像头 0，端口 8080
    python webcam_mjpeg.py --cam 1      # 指定第二个摄像头
    python webcam_mjpeg.py --port 8080 --fps 20 --quality 70

ESP32 端地址: http://<本机局域网IP>:8080/stream.mjpg
浏览器预览: http://localhost:8080/
"""
import argparse
import threading
import time

import cv2
from flask import Flask, Response, render_template_string

app = Flask(__name__)

W, H = 320, 240          # 推给 ESP32 的分辨率（由 --w/--h 覆盖）
latest_jpeg = None
jpeg_lock = threading.Lock()
stats = {"fps": 0.0, "frames": 0, "err": ""}

ARGS = None


def capture_loop():
    """独立线程持续抓帧，始终保持最新一帧，避免网络慢时积压"""
    global latest_jpeg
    cap = cv2.VideoCapture(ARGS.cam, cv2.CAP_DSHOW if hasattr(cv2, "CAP_DSHOW") else 0)
    if not cap.isOpened():
        stats["err"] = f"无法打开摄像头 {ARGS.cam}"
        print(stats["err"])
        return
    # 请求摄像头高一些的分辨率，再自己缩放到 320x240
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
    cap.set(cv2.CAP_PROP_FPS, ARGS.fps)
    print(f"摄像头 {ARGS.cam} 已打开, 输出 {W}x{H} @ {ARGS.fps}fps Q={ARGS.quality}")

    interval = 1.0 / ARGS.fps
    t_prev = time.time()
    cnt = 0
    while True:
        t0 = time.time()
        ok, frame = cap.read()
        if not ok:
            stats["err"] = "读帧失败"
            time.sleep(0.1)
            continue
        stats["err"] = ""
        frame = cv2.resize(frame, (W, H), interpolation=cv2.INTER_AREA)
        ok, enc = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, ARGS.quality])
        if ok:
            with jpeg_lock:
                latest_jpeg = enc.tobytes()
            stats["frames"] += 1
            cnt += 1

        now = time.time()
        if now - t_prev >= 1.0:
            stats["fps"] = cnt / (now - t_prev)
            cnt = 0
            t_prev = now

        dt = interval - (time.time() - t0)
        if dt > 0:
            time.sleep(dt)


def gen():
    last = None
    while True:
        with jpeg_lock:
            data = latest_jpeg
        if data is None or data is last:
            time.sleep(0.005)
            continue
        last = data
        yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
               + str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n")


@app.route("/stream.mjpg")
def stream():
    return Response(gen(), mimetype="multipart/x-mixed-replace; boundary=frame")


@app.route("/stats")
def get_stats():
    from flask import jsonify
    return jsonify(stats)


INDEX = """<html><body style="background:#111;color:#ddd;font-family:sans-serif;padding:16px">
<h3>Windows 摄像头 MJPEG 推流</h3>
<p>ESP32 拉流地址: <code style="color:#8fd8a0">http://{{ip}}:{{port}}/stream.mjpg</code></p>
<p>捕获帧率: <b style="color:#7fd8c8">{{fps}}</b> fps</p>
<img src="/stream.mjpg" width="480" style="border:1px solid #333">
</body></html>"""


@app.route("/")
def index():
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
    except Exception:
        ip = "本机IP"
    return render_template_string(INDEX, ip=ip, port=ARGS.port, fps=f'{stats["fps"]:.1f}')


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--cam", type=int, default=0)
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--fps", type=int, default=20)
    ap.add_argument("--quality", type=int, default=70)
    ap.add_argument("--w", type=int, default=320)
    ap.add_argument("--h", type=int, default=240)
    ap.add_argument("--quality2", type=int, default=0)
    ARGS = ap.parse_args()
    W, H = ARGS.w, ARGS.h

    threading.Thread(target=capture_loop, daemon=True).start()
    time.sleep(1.5)
    print(f"服务启动: http://0.0.0.0:{ARGS.port}/stream.mjpg")
    app.run(host="0.0.0.0", port=ARGS.port, threaded=True, debug=False)
