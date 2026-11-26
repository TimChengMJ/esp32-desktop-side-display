#!/usr/bin/env python3
"""Windows 摄像头 → MJPEG 推流（依赖最少版）

优先用 OpenCV；没装 OpenCV 时尝试 ffmpeg 命令行。
比 webcam_mjpeg.py 更轻量，适合快速验证。

    pip install flask
    python cam_simple.py

若提示没有解码器，安装任一:
    pip install opencv-python-headless
    或  winget install Gyan.FFmpeg
"""
import argparse
import shutil
import subprocess
import threading
import time

from flask import Flask, Response

app = Flask(__name__)
latest = None
lock = threading.Lock()
stats = {"mode": "", "fps": 0.0, "frames": 0, "err": ""}
ARGS = None


def run_opencv():
    import cv2
    cap = cv2.VideoCapture(ARGS.cam, cv2.CAP_DSHOW)
    if not cap.isOpened():
        return False
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
    print("使用 OpenCV 抓取")
    stats["mode"] = "opencv"
    global latest
    n, t_prev = 0, time.time()
    while True:
        ok, f = cap.read()
        if not ok:
            time.sleep(0.05)
            continue
        f = cv2.resize(f, (320, 240), interpolation=cv2.INTER_AREA)
        ok, enc = cv2.imencode(".jpg", f, [cv2.IMWRITE_JPEG_QUALITY, ARGS.quality])
        if ok:
            with lock:
                latest = enc.tobytes()
            n += 1
            stats["frames"] += 1
        now = time.time()
        if now - t_prev >= 1:
            stats["fps"] = n / (now - t_prev)
            n, t_prev = 0, now


def run_ffmpeg():
    if not shutil.which("ffmpeg"):
        return False
    print("使用 ffmpeg 抓取")
    stats["mode"] = "ffmpeg"
    # ffmpeg 直接输出 mjpeg，按 SOI/EOI 切帧
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "dshow",
           "-i", f"video={ARGS.device}", "-vf", f"scale=320:240,fps={ARGS.fps}",
           "-q:v", str(max(2, min(31, int((100 - ARGS.quality) / 3) + 2))),
           "-f", "mjpeg", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=0)
    buf = bytearray()
    n, t_prev = 0, time.time()
    global latest
    while True:
        chunk = p.stdout.read(4096)
        if not chunk:
            stats["err"] = "ffmpeg 结束"
            break
        buf += chunk
        while True:
            s = buf.find(b"\xff\xd8")
            e = buf.find(b"\xff\xd9", s + 2) if s >= 0 else -1
            if s >= 0 and e > s:
                with lock:
                    latest = bytes(buf[s:e + 2])
                del buf[:e + 2]
                n += 1
                stats["frames"] += 1
            else:
                break
        now = time.time()
        if now - t_prev >= 1:
            stats["fps"] = n / (now - t_prev)
            n, t_prev = 0, now
    return True


def gen():
    last = None
    while True:
        with lock:
            d = latest
        if d is None or d is last:
            time.sleep(0.005)
            continue
        last = d
        yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
               + str(len(d)).encode() + b"\r\n\r\n" + d + b"\r\n")


@app.route("/stream.mjpg")
def stream():
    return Response(gen(), mimetype="multipart/x-mixed-replace; boundary=frame")


@app.route("/stats")
def get_stats():
    return stats


@app.route("/")
def index():
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]; s.close()
    except Exception:
        ip = "?"
    return (f'<body style="background:#111;color:#ddd;font-family:sans-serif;padding:16px">'
            f'<h3>摄像头推流</h3><p>模式 {stats["mode"]} · {stats["fps"]:.1f}fps</p>'
            f'<p>ESP32 地址: <code style="color:#8fd8a0">http://{ip}:{ARGS.port}/stream.mjpg</code></p>'
            f'<img src="/stream.mjpg" width="480"></body>')


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--cam", type=int, default=0)
    ap.add_argument("--device", default="USB Camera")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--fps", type=int, default=20)
    ap.add_argument("--quality", type=int, default=70)
    ARGS = ap.parse_args()

    def worker():
        try:
            run_opencv()
        except ImportError:
            if not run_ffmpeg():
                stats["err"] = "需要 OpenCV 或 ffmpeg"
                print("需要 OpenCV 或 ffmpeg，见文件头注释")

    threading.Thread(target=worker, daemon=True).start()
    time.sleep(2)
    print(f"http://0.0.0.0:{ARGS.port}/stream.mjpg  模式={stats['mode']} 错误={stats['err']}")
    app.run(host="0.0.0.0", port=ARGS.port, threaded=True)
