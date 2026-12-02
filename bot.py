#!/usr/bin/env python3
"""Telegram video downloader bot: YouTube, TikTok, Facebook, X/Twitter, Instagram.

Stdlib only (plus the yt-dlp binary). Long polling, quality buttons, 50 MB cap.
"""
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    sys.exit("BOT_TOKEN missing")

API = "https://api.telegram.org/bot" + BOT_TOKEN
MAX_BYTES = 49 * 1024 * 1024          # Telegram bot upload cap is 50 MB
WORK = os.environ.get("WORK_DIR", "/tmp/dlwork")
COOKIES = os.environ.get("COOKIES_FILE", "")  # optional netscape cookies.txt
COOKIE_PLATFORMS = os.environ.get("COOKIES_PLATFORMS", "youtube,tiktok,instagram,facebook")
YTDLP = os.environ.get("YTDLP_BIN", "yt-dlp")
INFO_TIMEOUT = int(os.environ.get("INFO_TIMEOUT", "90"))
DL_TIMEOUT = int(os.environ.get("DL_TIMEOUT", "900"))

os.makedirs(WORK, exist_ok=True)

CHAT_LOCKS = {}
CHAT_LOCKS_GUARD = threading.Lock()


def chat_lock(chat_id):
    with CHAT_LOCKS_GUARD:
        return CHAT_LOCKS.setdefault(chat_id, threading.Lock())


# ---------------------------------------------------------------- Bot API ----

def api(method, params=None, timeout=60):
    data = json.dumps(params or {}).encode()
    req = urllib.request.Request(API + "/" + method, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return json.loads(body)
        except Exception:
            return {"ok": False, "description": body}


def api_upload(method, fields, file_field, file_path, mime="video/mp4", timeout=900):
    boundary = uuid.uuid4().hex
    head = b"".join(
        ('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
         % (boundary, k, v)).encode() for k, v in fields.items())
    fname = os.path.basename(file_path)
    fhead = ('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\n'
             'Content-Type: %s\r\n\r\n' % (boundary, file_field, fname, mime)).encode()
    tail = ("\r\n--%s--\r\n" % boundary).encode()
    total = len(head) + len(fhead) + os.path.getsize(file_path) + len(tail)

    u = urllib.parse.urlparse(API + "/" + method)
    conn = http.client.HTTPSConnection(u.hostname, timeout=timeout)
    conn.putrequest("POST", u.path)
    conn.putheader("Content-Type", "multipart/form-data; boundary=" + boundary)
    conn.putheader("Content-Length", str(total))
    conn.endheaders()
    conn.send(head)
    conn.send(fhead)
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(256 * 1024)
            if not chunk:
                break
            conn.send(chunk)
    conn.send(tail)
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    try:
        return json.loads(body)
    except Exception:
        return {"ok": False, "description": body.decode("utf-8", "replace")[:300]}


def send(chat_id, text, keyboard=None, reply_to=None, markdown=False):
    p = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if markdown:
        p["parse_mode"] = "HTML"
    if keyboard:
        p["reply_markup"] = {"inline_keyboard": keyboard}
    if reply_to:
        p["reply_to_message_id"] = reply_to
        p["allow_sending_without_reply"] = True
    return api("sendMessage", p)


def edit(chat_id, message_id, text):
    return api("editMessageText", {"chat_id": chat_id, "message_id": message_id,
                                   "text": text, "disable_web_page_preview": True})


def answer_cb(cb_id, text=None, alert=False):
    p = {"callback_query_id": cb_id}
    if text:
        p["text"] = text
        p["show_alert"] = alert
    return api("answerCallbackQuery", p)


# ------------------------------------------------------------------ yt-dlp ---

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)


def ytdlp_args(url=None, extra=None):
    a = [YTDLP, "--no-playlist", "--no-warnings", "--no-part",
         "--restrict-filenames", "--socket-timeout", "20", "--retries", "3"]
    if COOKIES and os.path.exists(COOKIES):
        host = (urllib.parse.urlparse(url).hostname or "").lower() if url else ""
        if any(k in host for k in COOKIE_PLATFORMS.split(",")):
            a += ["--cookies", COOKIES]
    if extra:
        a += extra
    if url:
        a.append(url)
    return a


def run(cmd, timeout):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"


def fetch_info(url):
    rc, out, err = run(ytdlp_args(url, ["-J", "--skip-download"]), INFO_TIMEOUT)
    if rc != 0 or not out.strip():
        return None, (err or out).strip()
    try:
        return json.loads(out), None
    except Exception:
        return None, "bad json"


def human_size(n):
    if not n:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


def pick_qualities(info):
    """Return list of (height, label, est_bytes) best-first that fit the cap."""
    formats = info.get("formats") or []
    duration = info.get("duration") or 0
    audio = [f for f in formats if f.get("acodec") not in (None, "none")
             and f.get("vcodec") in (None, "none")]
    audio.sort(key=lambda f: f.get("abr") or f.get("tbr") or 0, reverse=True)
    best_audio = audio[0] if audio else None
    abytes = (best_audio.get("filesize") or best_audio.get("filesize_approx") or 0) if best_audio else 0
    if not abytes and duration:
        abytes = int(duration * 16000)  # ~128 kbps

    by_height = {}
    for f in formats:
        h = f.get("height")
        if not h or f.get("vcodec") in (None, "none"):
            continue
        size = f.get("filesize") or f.get("filesize_approx") or 0
        if not size and duration and f.get("tbr"):
            size = int(duration * f["tbr"] * 1000 / 8)
        has_audio = f.get("acodec") not in (None, "none")
        score = (1 if (f.get("ext") == "mp4") else 0,
                 1 if str(f.get("vcodec", "")).startswith(("avc", "h264")) else 0,
                 f.get("tbr") or 0)
        cur = by_height.get(h)
        if not cur or score > cur[0]:
            by_height[h] = (score, f, size)

    out = []
    for h in sorted(by_height, reverse=True):
        _, f, vsize = by_height[h]
        has_audio = f.get("acodec") not in (None, "none")
        est = (vsize + (0 if has_audio else abytes)) if vsize else 0
        out.append({"height": h, "fid": f.get("format_id"), "est": est,
                    "muxed": has_audio, "fits": (est == 0 or est <= MAX_BYTES)})
    return out


def keyboard_for(quals, token):
    rows, row = [], []
    for q in quals[:10]:
        if not q["fits"]:
            continue
        label = ("%dp" % q["height"]) if q["height"] else "أفضل جودة"
        if q["est"]:
            label += " · ~%s" % human_size(q["est"])
        row.append({"text": label, "callback_data": "d|%s|%s|%s|%s" % (token, q["fid"], q["height"], 1 if q["muxed"] else 0)})
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return rows


ERROR_HINTS = [
    ("sign in to confirm", "يوتيوب رافض التحميل من السيرفر (بيشك إنه بوت). محتاج كوكيز حساب، قولي وأظبطها."),
    ("confirm you", "يوتيوب رافض التحميل من السيرفر (بيشك إنه بوت). محتاج كوكيز حساب."),
    ("private video", "الفيديو خاص."),
    ("video unavailable", "الفيديو مش متاح (اتشال أو محظور في المنطقة)."),
    ("not available in your country", "الفيديو محظور جغرافياً على السيرفر."),
    ("login required", "الموقع طالب تسجيل دخول لهذا الفيديو."),
    ("unsupported url", "اللينك مش مدعوم."),
    ("age", "الفيديو بيعرض تحقق عمري، محتاج كوكيز حساب."),
    ("http error 403", "الموقع رفض الطلب (403)."),
    ("http error 429", "الموقع عاملي rate limit. استنى شوية وجرب تاني."),
    ("unexpected response from webpage", "الموقع رفض الطلب من السيرفر (غالباً حظر IP)."),
    ("timed out", "الاتصال بالسيرفر بطيء، جرب تاني."),
    ("requested format is not available", "الجودة دي مش متاحة دلوقتي، جرب جودة تانية."),
    ("larger than max-filesize", "الفيديو أكبر من حد تليجرام (50 ميجا). اختار جودة أقل."),
    ("file is larger than", "الفيديو أكبر من حد تليجرام (50 ميجا). اختار جودة أقل."),
]


def explain(err):
    low = (err or "").lower()
    for needle, msg in ERROR_HINTS:
        if needle in low:
            return msg
    first = (err or "").strip().splitlines()
    tail = first[-1][:200] if first else "خطأ غير معروف"
    return "مقدرتش أحمّل: " + tail


# -------------------------------------------------------------- downloads ----

def download(url, fid, chat_id, status_mid, token, muxed=False):
    folder = os.path.join(WORK, token)
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder, exist_ok=True)
    fmt = fid if muxed else (fid + "+bestaudio/" + fid + "/best")
    args = ytdlp_args(url, ["-f", fmt, "--merge-output-format", "mp4",
                            "--max-filesize", "48M",
                            "-o", os.path.join(folder, "%(id)s.%(ext)s"),
                            "--newline", "--no-mtime"])
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    last_edit = 0
    lines = []
    deadline = time.time() + DL_TIMEOUT
    for line in proc.stdout:
        lines.append(line)
        if len(lines) > 200:
            lines = lines[-100:]
        m = re.search(r"(\d+(?:\.\d+)?)%", line)
        if m and time.time() - last_edit > 4:
            pct = m.group(1)
            edit(chat_id, status_mid, "بنزّل... %s%%" % pct)
            last_edit = time.time()
        if time.time() > deadline:
            proc.kill()
            break
    proc.wait()
    if proc.returncode != 0:
        err = "".join(lines)
        shutil.rmtree(folder, ignore_errors=True)
        return None, err
    files = [os.path.join(folder, f) for f in os.listdir(folder)]
    files = [f for f in files if os.path.getsize(f) > 0]
    if not files:
        return None, "no output file"
    files.sort(key=os.path.getsize, reverse=True)
    return files[0], None


def send_video(chat_id, path, info, height):
    size = os.path.getsize(path)
    if size > 50 * 1024 * 1024:
        return {"ok": False, "description": "too big: %s" % human_size(size)}
    fields = {
        "chat_id": str(chat_id),
        "caption": (info.get("title") or "video")[:900],
        "supports_streaming": "true",
    }
    if info.get("duration"):
        fields["duration"] = str(int(info["duration"]))
    if height:
        fields["height"] = str(height)
    return api_upload("sendVideo", fields, "video", path)


# ---------------------------------------------------------------- workers ----

INFO_CACHE = {}


def handle_url(msg, url):
    chat_id = msg["chat"]["id"]
    mid = msg["message_id"]
    token = uuid.uuid4().hex[:10]
    status = send(chat_id, "بجيب معلومات الفيديو...", reply_to=mid)
    if not status.get("ok"):
        return
    sid = status["result"]["message_id"]
    info, err = fetch_info(url)
    if not info:
        edit(chat_id, sid, explain(err))
        return
    if info.get("_type") == "playlist" and info.get("entries"):
        info = info["entries"][0]
    quals = pick_qualities(info)
    if not quals and info.get("formats"):
        quals = [{"height": 0, "fid": "best", "est": 0, "muxed": True, "fits": True}]
    if not quals:
        edit(chat_id, sid, "مفيش جودات متاحة للفيديو ده.")
        return
    INFO_CACHE[token] = {"info": info, "url": url, "ts": time.time()}
    kb = keyboard_for(quals, token)
    title = (info.get("title") or "")[:120]
    dur = info.get("duration")
    dur_txt = ""
    if dur:
        dur_txt = " · %d:%02d" % (int(dur) // 60, int(dur) % 60)
    text = "%s%s\nاختار الجودة:" % (title, dur_txt)
    if not kb:
        edit(chat_id, sid, text + "\n\nكل الجودات أكبر من 50 ميجا (حد تليجرام للبوتات).")
        return
    api("editMessageText", {"chat_id": chat_id, "message_id": sid, "text": text,
                            "reply_markup": {"inline_keyboard": kb}})


def handle_callback(cb):
    data = cb.get("data") or ""
    cb_id = cb["id"]
    msg = cb.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    mid = msg.get("message_id")
    if not data.startswith("d|"):
        answer_cb(cb_id)
        return
    parts = data.split("|")
    token, fid = parts[1], parts[2]
    height = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else None
    muxed = len(parts) > 4 and parts[4] == "1"
    entry = INFO_CACHE.get(token)
    if not entry:
        answer_cb(cb_id, "الجلسة دي انتهت، ابعت اللينك تاني.", alert=True)
        return
    answer_cb(cb_id, "بنزّل...")
    lock = chat_lock(chat_id)
    if lock.locked():
        send(chat_id, "فيه تحميل شغال عندك، استنى يخلص.")
        return
    with lock:
        edit(chat_id, mid, "بنزّل...")
        path, err = download(entry["url"], fid, chat_id, mid, token, muxed)
        if not path:
            edit(chat_id, mid, explain(err))
            return
        size = os.path.getsize(path)
        if size > 50 * 1024 * 1024:
            edit(chat_id, mid, "الفيديو طلع %s، أكبر من حد تليجرام (50 ميجا). اختار جودة أقل."
                 % human_size(size))
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)
            return
        edit(chat_id, mid, "برفع... (%s)" % human_size(size))
        res = send_video(chat_id, path, entry["info"], height)
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)
        if res.get("ok"):
            api("deleteMessage", {"chat_id": chat_id, "message_id": mid})
        else:
            edit(chat_id, mid, "الرفع فشل: " + str(res.get("description"))[:200])


def start_health_server():
    """Tiny HTTP endpoint so hosts that expect a web service (HF Spaces, Render) see it up."""
    port = int(os.environ.get("PORT", "7860"))
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()


HELP = (
    "ابعت أي لينك فيديو وأنا أحمّله لك.\n"
    "يوتيوب، تيك توك، فيسبوك، تويتر/إكس، إنستجرام.\n\n"
    "بعد اللينك هتختار الجودة، وأقصى حجم 50 ميجا (حد تليجرام للبوتات)، "
    "فالفيديوهات الطويلة بالجودات العالية ممكن متعديش."
)


def main():
    print("bot starting", flush=True)
    threading.Thread(target=start_health_server, daemon=True).start()
    me = api("getMe")
    if not me.get("ok"):
        sys.exit("getMe failed: %s" % me)
    print("running as @" + me["result"].get("username", "?"), flush=True)
    api("setMyCommands", {"commands": [
        {"command": "start", "description": "ابدأ"},
        {"command": "help", "description": "طريقة الاستخدام"},
    ]})
    offset = 0
    while True:
        try:
            upd = api("getUpdates", {"offset": offset, "timeout": 50,
                                     "allowed_updates": ["message", "callback_query"]},
                      timeout=70)
        except Exception as e:
            print("poll error:", e, flush=True)
            time.sleep(3)
            continue
        if not upd.get("ok"):
            print("poll bad:", upd, flush=True)
            time.sleep(3)
            continue
        for u in upd.get("result", []):
            offset = u["update_id"] + 1
            try:
                if "callback_query" in u:
                    threading.Thread(target=handle_callback,
                                     args=(u["callback_query"],), daemon=True).start()
                    continue
                msg = u.get("message") or {}
                text = msg.get("text") or msg.get("caption") or ""
                chat_id = msg.get("chat", {}).get("id")
                if not chat_id:
                    continue
                if text.startswith("/start") or text.startswith("/help"):
                    send(chat_id, HELP, reply_to=msg.get("message_id"))
                    continue
                m = URL_RE.search(text)
                if not m:
                    send(chat_id, "ابعت لينك فيديو.", reply_to=msg.get("message_id"))
                    continue
                threading.Thread(target=handle_url, args=(msg, m.group(0)),
                                 daemon=True).start()
            except Exception as e:
                print("handler error:", e, flush=True)
        # housekeeping
        now = time.time()
        for t in [t for t, v in INFO_CACHE.items() if now - v["ts"] > 3600]:
            INFO_CACHE.pop(t, None)


if __name__ == "__main__":
    main()
