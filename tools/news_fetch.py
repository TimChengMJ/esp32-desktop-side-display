#!/usr/bin/env python3
"""嵌入式资讯抓取模块（可独立运行测试）

从多个 RSS/API 源抓取嵌入式、硬件、RTOS 相关新闻，
合并去重、按时间倒序，并下载头图转成屏幕可用的 JPEG。

独立测试:
    python tools/news_fetch.py            # 抓取并在终端打印
    python tools/news_fetch.py --web      # 启动网页预览 http://localhost:5001
"""
import argparse
import hashlib
import html
import io
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

# ── 新闻源清单 ──
# kind: rss 解析 RSS/Atom；hn 解析 HN Algolia JSON
SOURCES = [
    # ══════ 中文源（7 个，占 70%）══════
    {"name": "IT之家",    "tag": "IT",  "kind": "rss", "url": "https://www.ithome.com/rss/",
     "color": "#e8746a", "weight": 1.0, "lang": "cn"},
    {"name": "cnBeta",    "tag": "CB",  "kind": "rss", "url": "https://www.cnbeta.com.tw/backend.php",
     "color": "#8fc0e8", "weight": 1.0, "lang": "cn"},
    {"name": "开源中国",  "tag": "OSC", "kind": "rss", "url": "https://www.oschina.net/news/rss",
     "color": "#8fd8a0", "weight": 0.9, "lang": "cn"},
    {"name": "量子位",    "tag": "QB",  "kind": "rss", "url": "https://www.qbitai.com/feed",
     "color": "#b8a0e8", "weight": 0.9, "lang": "cn"},
    {"name": "InfoQ",     "tag": "IQ",  "kind": "rss", "url": "https://www.infoq.cn/feed",
     "color": "#7fd8c8", "weight": 0.8, "lang": "cn"},
    {"name": "V2EX",      "tag": "V2",  "kind": "rss", "url": "https://www.v2ex.com/feed/tab/tech.xml",
     "color": "#e8c07a", "weight": 0.7, "lang": "cn"},
    {"name": "Solidot",   "tag": "SLD", "kind": "rss", "url": "https://www.solidot.org/index.rss",
     "color": "#e8948a", "weight": 0.7, "lang": "cn"},
    {"name": "掘金",      "tag": "JJ",  "kind": "juejin", "url": "",
     "color": "#8fc0e8", "weight": 0.8, "lang": "cn"},
    {"name": "博客园",    "tag": "CNB", "kind": "rss", "url": "https://feed.cnblogs.com/blog/sitehome/rss",
     "color": "#8fd8a0", "weight": 0.7, "lang": "cn"},
    {"name": "少数派",    "tag": "SSP", "kind": "rss", "url": "https://sspai.com/feed",
     "color": "#b8a0e8", "weight": 0.6, "lang": "cn"},

    # ══════ 英文源（精选 6 个，占 30%）══════
    {"name": "Hackaday",  "tag": "HAD", "kind": "rss", "url": "https://hackaday.com/feed/",
     "color": "#e8c07a", "weight": 1.0, "lang": "en"},
    {"name": "EE Times",  "tag": "EET", "kind": "rss", "url": "https://www.eetimes.com/feed/",
     "color": "#e8c07a", "weight": 1.0, "lang": "en"},
    {"name": "CNX Software", "tag": "CNX", "kind": "rss", "url": "https://www.cnx-software.com/feed/",
     "color": "#7fd8c8", "weight": 1.0, "lang": "en"},
    {"name": "Embedded.com", "tag": "EMB", "kind": "rss", "url": "https://www.embedded.com/feed/",
     "color": "#8fc0e8", "weight": 1.0, "lang": "en"},
    {"name": "Espressif", "tag": "ESP", "kind": "rss", "url": "https://www.espressif.com/en/rss.xml",
     "color": "#e8948a", "weight": 1.0, "lang": "en"},
    {"name": "HN ESP32",  "tag": "HN",  "kind": "hn",  "query": "esp32",
     "color": "#e8c07a", "weight": 0.8, "lang": "en"},
]

MAX_ITEMS = 20            # 最终保留条数
THUMB_W, THUMB_H = 96, 54       # 列表缩略图
HERO_W, HERO_H = 480, 270       # 详情大图
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "news_cache")

_lock = threading.Lock()
STATE = {
    "items": [],           # 新闻列表
    "thumbs": {},          # id -> JPEG bytes（缩略图）
    "heroes": {},          # id -> JPEG bytes（大图）
    "last_fetch": 0,
    "last_error": "",
    "fetching": False,
}


def _get(url, timeout=12, binary=False):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read() if binary else r.read().decode("utf-8", "replace")


def _clean(text):
    """去 HTML 标签、去实体、压缩空白"""
    if not text:
        return ""
    t = re.sub(r"<[^>]+>", " ", text)
    t = html.unescape(t)
    return re.sub(r"\s+", " ", t).strip()


def _parse_time(s):
    """解析 RSS(pubDate) / Atom(ISO8601) 时间，返回 epoch 秒"""
    if not s:
        return 0
    s = s.strip()
    from email.utils import parsedate_to_datetime
    try:
        return parsedate_to_datetime(s).timestamp()
    except Exception:
        pass
    # ISO8601: 2026-11-24T01:06:20Z / +08:00
    iso = s.replace("Z", "+00:00")
    try:
        from datetime import datetime
        return datetime.fromisoformat(iso).timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            from datetime import datetime
            return datetime.strptime(s[:len(fmt) + 2], fmt).timestamp()
        except Exception:
            continue
    return 0


def _parse_rss(xml):
    """解析 RSS 2.0 / Atom，返回 [(title, link, summary, img, ts)]"""
    items = []
    tag = "entry" if "<entry" in xml[:3000] else "item"
    for blob in re.findall(r"<%s[^>]*>(.*?)</%s>" % (tag, tag), xml, re.S)[:12]:
        m = re.search(r"<title[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", blob, re.S)
        if not m:
            continue
        title = _clean(m.group(1))
        if len(title) < 8:
            continue
        link = ""
        lm = re.search(r'<link[^>]*href="([^"]+)"', blob) or \
             re.search(r"<link>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>", blob, re.S)
        if lm:
            link = lm.group(1).strip()
        desc = ""
        dm = re.search(r"<description[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</description>", blob, re.S) or \
             re.search(r"<summary[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</summary>", blob, re.S)
        if dm:
            desc = _clean(dm.group(1))[:300]
        # 头图：media:content / enclosure / 正文首个 img
        img = ""
        for pat in (r'<media:content[^>]*url="([^"]+)"',
                    r'<enclosure[^>]*url="([^"]+)"',
                    r'<media:thumbnail[^>]*url="([^"]+)"',
                    r'src="([^"]+\.(?:jpg|jpeg|png|webp)[^"]*)"'):
            im = re.search(pat, blob)
            if im:
                img = im.group(1)
                break
        t = ""
        tm = re.search(r"<pubDate>(.*?)</pubDate>", blob, re.S) or \
             re.search(r"<updated[^>]*>(.*?)</updated>", blob, re.S) or \
             re.search(r"<published[^>]*>(.*?)</published>", blob, re.S)
        if tm:
            t = tm.group(1).strip()
        items.append((title, link, desc, img, _parse_time(t)))
    return items


def _parse_juejin():
    """掘金推荐 API（需 POST JSON）"""
    out = []
    try:
        body = json.dumps({"id_type": 2, "client_type": 2608, "sort_type": 200,
                           "cursor": "0", "limit": 12}).encode()
        req = urllib.request.Request(
            "https://api.juejin.cn/recommend_api/v1/article/recommend_all_feed",
            data=body,
            headers={"User-Agent": UA["User-Agent"], "Content-Type": "application/json"})
        j = json.loads(urllib.request.urlopen(req, timeout=12).read())
        for it in (j.get("data") or [])[:10]:
            info = it.get("item_info", {}).get("article_info", {})
            title = (info.get("title") or "").strip()
            if len(title) < 6 or info.get("is_advertise_info"):
                continue
            aid = info.get("article_id", "")
            link = "https://juejin.cn/post/%s" % aid if aid else "https://juejin.cn/"
            brief = (info.get("brief_content") or "")[:200]
            ts = int(info.get("ctime") or 0)
            out.append((title, link, brief, "", ts))
    except Exception:
        pass
    return out


def _parse_hn(js):
    """解析 HN Algolia 搜索结果"""
    out = []
    try:
        hits = json.loads(js).get("hits", [])
    except Exception:
        return out
    for h in hits[:8]:
        title = _clean(h.get("title") or "")
        if len(title) < 8:
            continue
        link = h.get("url") or ("https://news.ycombinator.com/item?id=%s" % h.get("objectID", ""))
        ts = _parse_time(h.get("created_at") or "")
        pts = h.get("points") or 0
        out.append((title, link, "HN %s points" % pts, "", ts))
    return out


def _norm_key(title):
    """归一化标题用于去重"""
    return re.sub(r"[^a-z0-9]+", "", title.lower())[:60]


# 技术相关关键词（中文源内容杂，用这个过滤；英文源不过滤）
CN_KEYWORDS = [
    "芯片", "半导体", "嵌入", "单片机", "开发板", "传感器", "晶体管", "晶圆", "制程",
    "处理器", "内存", "存储", "GPU", "CPU", "NPU", "ARM", "RISC", "x86", "开源硬件",
    "物联网", "IoT", "边缘计算", "机器人", "自动驾驶", "算力", "模型", "算法",
    "ESP32", "Arduino", "树莓派", "Raspberry", "STM32", "Keil", "RTOS", "Linux",
    "固件", "驱动", "编译器", "调试", "内核", "协议", "总线", "接口", "电源", "电池",
    "信号", "射频", "蓝牙", "WiFi", "5G", "6G", "光刻", "封装", "测试",
    "AI", "人工智能", "大模型", "深度学习", "推理", "训练", "神经网络",
    "硬件", "电路", "PCB", "EDA", "仿真", "功耗", "散热", "显示器", "屏幕",
]

# 明确无关的板块（cnBeta 等大众站常见噪音）
CN_BLOCKLIST = [
    "优惠", "促销", "双11", "双11", "618", "折扣", "秒杀", "领取",
    "明星", "绯闻", "综艺", "电影", "电视剧", "演唱会",
    "监管", "起诉", "判决", "诉讼", "罚款", "反垄断",
    "热搜", "爆雷", "股价", "涨停", "跌停",
]


def _is_cn_relevant(title, summary):
    """中文源内容过滤：命中关键词且不含黑名单词"""
    text = (title + " " + summary).lower()
    if any(b in text for b in CN_BLOCKLIST):
        return False
    # 英文技术词直接匹配；中文关键词匹配原文
    raw = title + " " + summary
    return any(k.lower() in text or k in raw for k in CN_KEYWORDS)


def _to_jpeg(data, w, h):
    """把任意图片字节裁切缩放成 w×h JPEG"""
    try:
        from PIL import Image, ImageOps
        im = Image.open(io.BytesIO(data))
        im = ImageOps.exif_transpose(im).convert("RGB")
        im = ImageOps.fit(im, (w, h), method=Image.LANCZOS, centering=(0.5, 0.4))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=72, optimize=True)
        return buf.getvalue()
    except Exception:
        return None


def _placeholder(src_color, src_tag):
    """无图源的占位图：纯色块 + 来源简称"""
    try:
        from PIL import Image, ImageDraw
        c = src_color.lstrip("#")
        rgb = tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))
        im = Image.new("RGB", (THUMB_W, THUMB_H), tuple(int(v * 0.25) for v in rgb))
        d = ImageDraw.Draw(im)
        d.text((6, THUMB_H // 2 - 5), src_tag, fill=rgb)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=80)
        return buf.getvalue()
    except Exception:
        return None


def fetch_all(progress=None):
    """抓取全部源，合并去重排序，下载图片。返回 items 列表。"""
    if not os.path.isdir(CACHE_DIR):
        os.makedirs(CACHE_DIR, exist_ok=True)

    # 并行抓取全部源
    import urllib.parse as _up
    from concurrent.futures import ThreadPoolExecutor

    def _fetch_src(src):
        try:
            if src["kind"] == "juejin":
                return src, _parse_juejin()
            if src["kind"] == "hn":
                url = ("https://hn.algolia.com/api/v1/search_by_date"
                       "?tags=story&hitsPerPage=8&query=" + _up.quote(src["query"]))
                return src, _parse_hn(_get(url))
            return src, _parse_rss(_get(src["url"]))
        except Exception:
            return src, []

    raw = []
    with ThreadPoolExecutor(max_workers=10) as ex:
        for src, entries in ex.map(_fetch_src, SOURCES):
            for (title, link, desc, img, ts) in entries[:(8 if src.get("lang") == "cn" else 3)]:
                # 只有大众综合站需要关键词过滤；垂直技术社区（掘金/博客园/少数派/V2EX/
                # 开源中国/InfoQ/量子位/Solidot/IT之家）本身就是技术向，不过滤
                need_filter = src["tag"] in ("CB",)
                if need_filter and not _is_cn_relevant(title, desc):
                    continue
                raw.append({
                    "title": title, "link": link, "summary": desc,
                    "img": img, "ts": ts,
                    "src": src["tag"], "src_name": src["name"],
                    "color": src["color"], "weight": src["weight"],
                    "lang": src.get("lang", "en"),
                })
            if progress:
                progress("%s: %d 条" % (src["name"], len(entries)))

    # 去重：标题归一化后相同则保留先出现的
    seen = {}
    for it in raw:
        k = _norm_key(it["title"])
        if k and k not in seen:
            seen[k] = it
    uniq = list(seen.values())

    # 按语言配额：中文 14 条，英文 6 条
    uniq.sort(key=lambda x: (-x["ts"], -x["weight"]))
    cn_all = [x for x in uniq if x.get("lang") == "cn"]
    en_all = [x for x in uniq if x.get("lang") != "cn"]

    # 每个源保底 1 条，避免靠前的源霸占全部名额
    def pick_balanced(pool, limit):
        seen_src, first, rest = set(), [], []
        for x in pool:
            if x["src"] not in seen_src:
                seen_src.add(x["src"])
                first.append(x)
            else:
                rest.append(x)
        return (first + rest)[:limit]

    cn = pick_balanced(cn_all, 14)
    en = pick_balanced(en_all, 6)

    # 交错合并：每 2 条中文插 1 条英文，避免列表前半全是中文
    items, ci, ei = [], 0, 0
    while len(items) < MAX_ITEMS and (ci < len(cn) or ei < len(en)):
        for _ in range(2):
            if ci < len(cn) and len(items) < MAX_ITEMS:
                items.append(cn[ci]); ci += 1
        if ei < len(en) and len(items) < MAX_ITEMS:
            items.append(en[ei]); ei += 1
        if ci >= len(cn) and ei >= len(en):
            break

    # 生成 id
    for it in items:
        it["id"] = hashlib.md5(it["title"].encode("utf-8")).hexdigest()[:10]

    # 并行下载缩略图（串行太慢，9 个源 15 张图要 50s+）
    from concurrent.futures import ThreadPoolExecutor

    def _dl(it):
        if not it["img"]:
            return it["id"], _placeholder(it["color"], it["src"])
        try:
            return it["id"], _to_jpeg(_get(it["img"], binary=True, timeout=10), THUMB_W, THUMB_H)
        except Exception:
            return it["id"], _placeholder(it["color"], it["src"])

    thumbs, heroes = {}, {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for iid, blob in ex.map(_dl, items):
            if blob:
                thumbs[iid] = blob

    with _lock:
        STATE["items"] = items
        STATE["thumbs"] = thumbs
        STATE["heroes"] = heroes
        STATE["last_fetch"] = time.time()
        STATE["last_error"] = ""
    return items


def get_hero(item_id):
    """按需抓取某条的大图（进详情页时）"""
    with _lock:
        if item_id in STATE["heroes"]:
            return STATE["heroes"][item_id]
        item = next((x for x in STATE["items"] if x["id"] == item_id), None)
    if not item or not item.get("img"):
        return None
    try:
        blob = _to_jpeg(_get(item["img"], binary=True, timeout=15), HERO_W, HERO_H)
        if blob:
            with _lock:
                STATE["heroes"][item_id] = blob
            return blob
    except Exception:
        pass
    return None


def get_thumbs():
    with _lock:
        return dict(STATE["thumbs"])


def get_items():
    with _lock:
        return list(STATE["items"])


def get_stats():
    with _lock:
        return {
            "count": len(STATE["items"]),
            "thumbs": len(STATE["thumbs"]),
            "heroes": len(STATE["heroes"]),
            "last_fetch": STATE["last_fetch"],
            "age_s": int(time.time() - STATE["last_fetch"]) if STATE["last_fetch"] else -1,
        }


# ── 独立测试 ──
def _cli():
    ap = argparse.ArgumentParser()
    ap.add_argument("--web", action="store_true", help="启动网页预览")
    ap.add_argument("--port", type=int, default=5001)
    a = ap.parse_args()

    print("开始抓取...")
    t0 = time.time()
    items = fetch_all(progress=print)
    print("\n抓取完成 %.1fs，共 %d 条\n" % (time.time() - t0, len(items)))
    for i, it in enumerate(items):
        has = "图" if it["id"] in STATE["thumbs"] else "无"
        tb = STATE["thumbs"].get(it["id"], b"")
        print("[%2d] %-4s %s  %s  (%dKB)" % (i + 1, it["src"], it["title"][:52], has, len(tb) // 1024))
    print("\n统计:", get_stats())

    if a.web:
        from flask import Flask, Response, render_template_string
        app = Flask(__name__)

        PAGE = """<!doctype html><meta charset=utf-8>
<body style="background:#14151a;color:#ddd;font-family:system-ui;padding:20px;max-width:860px">
<h2 style="color:#8fd8a0">嵌入式资讯 · PC 端预览</h2>
<p style="color:#888;font-size:13px">{{n}} 条 · 刷新于 {{age}} 秒前 · <a href="/refresh" style="color:#7fd8c8">立即刷新</a></p>
{% for it in items %}
<a href="{{it.link}}" target="_blank" rel="noopener"
   style="display:flex;gap:12px;padding:10px;border-bottom:1px solid #262a33;
          text-decoration:none;border-radius:6px"
   onmouseover="this.style.background='#1c1f26'" onmouseout="this.style.background='transparent'">
  <img src="/thumb/{{it.id}}" style="width:96px;height:54px;object-fit:cover;border-radius:5px;flex-shrink:0">
  <div style="flex:1;min-width:0">
    <div style="color:#f2ded9;font-size:15px;line-height:1.35">{{it.title}}</div>
    <div style="color:#6a6a74;font-size:12px;margin-top:5px">
      <span style="color:{{it.color}};font-weight:600">{{it.src_name}}</span>
      <span style="margin:0 6px">·</span>{{it.ago}}
      {% if it.summary %}<span style="margin:0 6px">·</span>{{it.summary[:80]}}{% endif %}
    </div>
  </div>
</a>
{% endfor %}
<p style="color:#555;font-size:12px;margin-top:16px">点击任意一条在新标签打开原文</p>
</body>"""

        def _ago(ts):
            if not ts:
                return ""
            d = int(time.time() - ts)
            if d < 3600:
                return "%d分钟前" % (d // 60)
            if d < 86400:
                return "%d小时前" % (d // 3600)
            return "%d天前" % (d // 86400)

        @app.route("/refresh")
        def refresh():
            fetch_all(progress=print)
            return ('<meta http-equiv="refresh" content="0;url=/">', 200)

        @app.route("/")
        def idx():
            s = get_stats()
            items = get_items()
            for it in items:
                it["ago"] = _ago(it.get("ts"))
            return render_template_string(PAGE, items=items, n=s["count"], age=s["age_s"])

        @app.route("/thumb/<iid>")
        def thumb(iid):
            data = get_thumbs().get(iid)
            return Response(data, mimetype="image/jpeg") if data else ("", 404)

        @app.route("/hero/<iid>")
        def hero(iid):
            data = get_hero(iid)
            return Response(data, mimetype="image/jpeg") if data else ("", 404)

        print("\n预览: http://localhost:%d/" % a.port)
        app.run(host="0.0.0.0", port=a.port, threaded=True)


if __name__ == "__main__":
    import urllib.parse  # noqa
    _cli()
