#!/usr/bin/env python3
"""树莓派 MJPEG 推流服务（给 ESP32 副屏拉流）

用 rpicam-vid 硬件编码 MJPEG，通过 HTTP multipart 流提供。

部署:
    scp pi_stream.py timcheng@<IP>:~/
    ssh timcheng@<IP> "python3 pi_stream.py"

ESP32 端地址: http://<树莓派IP>:8080/stream.mjpg
浏览器预览:   http://<树莓派IP>:8080/
"""
import argparse
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ARGS = None
latest = None
lock = threading.Lock()
stats = {"fps": 0.0, "frames": 0, "err": "", "size_kb": 0.0}


def capture_loop():
    """持续从 rpicam-vid 读 MJPEG 帧，只保留最新一帧"""
    global latest
    cmd = [
        "rpicam-vid", "-t", "0", "--codec", "mjpeg",
        "--width", str(ARGS.w), "--height", str(ARGS.h),
        "--framerate", str(ARGS.fps),
        "--quality", str(ARGS.quality),
        "--inline", "--nopreview", "-o", "-",
    ]
    print("启动:", " ".join(cmd))
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    buf = bytearray()
    n = 0
    t_prev = time.time()
    while True:
        chunk = p.stdout.read(8192)
        if not chunk:
            stats["err"] = "rpicam-vid 退出"
            break
        buf += chunk
        while True:
            s = buf.find(b"\xff\xd8")
            e = buf.find(b"\xff\xd9", s + 2) if s >= 0 else -1
            if s >= 0 and e > s:
                with lock:
                    latest = bytes(buf[s:e + 2])
                    stats["size_kb"] = len(latest) / 1024
                del buf[:e + 2]
                n += 1
                stats["frames"] += 1
            else:
                break
        now = time.time()
        if now - t_prev >= 1.0:
            stats["fps"] = n / (now - t_prev)
            n = 0
            t_prev = now


BOUNDARY = "frame"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/stream.mjpg"):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=" + BOUNDARY)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            last = None
            try:
                while True:
                    with lock:
                        d = latest
                    if d is None or d is last:
                        time.sleep(0.003)
                        continue
                    last = d
                    self.wfile.write(
                        b"--" + BOUNDARY.encode() + b"\r\nContent-Type: image/jpeg\r\nContent-Length: "
                        + str(len(d)).encode() + b"\r\n\r\n" + d + b"\r\n"
                    )
            except (BrokenPipeError, ConnectionResetError):
                return
        elif self.path.startswith("/stats"):
            body = ('{"fps":%.2f,"frames":%d,"size_kb":%.1f,"err":"%s"}'
                    % (stats["fps"], stats["frames"], stats["size_kb"], stats["err"])).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            body = b"<html><body style='background:#111;color:#ddd;font-family:sans-serif'>" \
                   b"<h2>Pi MJPEG</h2><p>/stream.mjpg</p><img src='/stream.mjpg' width='480'></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--w", type=int, default=480)
    ap.add_argument("--h", type=int, default=320)
    ap.add_argument("--fps", type=int, default=20)
    ap.add_argument("--quality", type=int, default=60)
    ARGS = ap.parse_args()

    threading.Thread(target=capture_loop, daemon=True).start()
    time.sleep(2)
    print(f"HTTP :{ARGS.port}  {ARGS.w}x{ARGS.h}@{ARGS.fps}fps")
    ThreadingHTTPServer(("0.0.0.0", ARGS.port), Handler).serve_forever()
