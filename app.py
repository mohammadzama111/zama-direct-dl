"""MZ Player - Online & Offline - website backend.

Runs yt-dlp server-side. YouTube is blocked from datacenter IPs, so it is
refused here with a clear message instead of pretending to work.
"""
import os, re, json, time, uuid, shutil, threading, subprocess, tempfile, urllib.request, hashlib
from fastapi import Request
from urllib.parse import quote
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

APP_DIR = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(tempfile.gettempdir(), "zamadl-jobs")
os.makedirs(WORK, exist_ok=True)
MAX_BYTES = 4 * 1024 * 1024 * 1024      # 4 GB policy cap; real cap is free disk
JOB_TTL = 60 * 60                      # files live one hour

app = FastAPI(title="MZ Player - Online & Offline")

YT = re.compile(r"(youtube\.com|youtu\.be|youtube-nocookie\.com)", re.I)
MEGA = re.compile(r"(mega\.nz|mega\.co\.nz)", re.I)

JOBS = {}
DL_KEYS = {}
RL = {}            # ip -> [timestamps]
RL_LIMIT = 10
RL_WINDOW = 60


class ProbeIn(BaseModel):
    url: str


class JobIn(BaseModel):
    url: str
    mode: str = "video"
    height: int = 0
    container: str = "mp4"
    audio: str = "mp3"


def free_bytes():
    try:
        return shutil.disk_usage(WORK).free
    except Exception:
        return 0


def cap_bytes():
    """What we can actually store: policy cap or free disk minus a safety margin."""
    free = free_bytes()
    if free <= 0:
        return MAX_BYTES
    return min(MAX_BYTES, max(0, free - 300 * 1024 * 1024))


def cleanup_old():
    now = time.time()
    for name in os.listdir(WORK):
        p = os.path.join(WORK, name)
        if not os.path.isdir(p):
            continue
        try:
            if now - os.path.getmtime(p) > JOB_TTL:
                shutil.rmtree(p, ignore_errors=True)
                JOBS.pop(name, None)
        except Exception:
            pass


def ytdlp(args, timeout=120):
    cmd = ["yt-dlp", "--no-warnings", "--no-playlist"] + args
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def rate_ok(req: Request):
    ip = "?"
    try:
        ip = (req.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if not ip and req.client:
            ip = req.client.host
    except Exception:
        pass
    now = time.time()
    hits = [t for t in RL.get(ip, []) if now - t < RL_WINDOW]
    if len(hits) >= RL_LIMIT:
        RL[ip] = hits
        return False
    hits.append(now)
    RL[ip] = hits
    return True


def head_size(u):
    """Ask the CDN for the byte size when yt-dlp did not report one."""
    if not u:
        return 0
    try:
        req = urllib.request.Request(u, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as r:
            return int(r.headers.get("Content-Length") or 0)
    except Exception:
        return 0


def size_text(n):
    if not n:
        return "unknown"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%.0f %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


def probe_payload(url: str, base: str):
    url = (url or "").strip()
    if not url:
        return {"ok": False, "reason": "empty_url", "message": "Link khali hai"}
    if MEGA.search(url):
        return {"ok": False, "reason": "mega_app_only", "mega": True,
                "message": "Mega link sirf app me chalta hai. Server par nahi - free server ki RAM chhoti hai, "
                           "badi Mega file wahan nahi khulti. App me Mega link daal ke download karo."}
    if YT.search(url):
        return {"ok": False, "reason": "youtube_server_blocked", "youtube": True,
                "message": "YouTube server se nahi chalta (YouTube datacenter IP block karta hai). "
                           "YouTube ke liye MZ Player app use karo - wahan phone ke internet se chalta hai."}
    rc, out, err = ytdlp(["-J", url], timeout=180)
    if rc != 0:
        return {"ok": False, "reason": "probe_failed", "message": clean_err(err)}
    try:
        info = json.loads(out)
    except Exception:
        return {"ok": False, "reason": "probe_failed", "message": "Site ka jawab samajh nahi aaya."}
    best = {}
    audio = 0
    audio_url = None
    for f in info.get("formats") or []:
        v = f.get("vcodec") or "none"
        a = f.get("acodec") or "none"
        sz = f.get("filesize") or f.get("filesize_approx") or 0
        proto = str(f.get("protocol") or "")
        furl = str(f.get("url") or "").split("?")[0]
        ext = str(f.get("ext") or "").lower()
        # HLS/DASH ke manifest par HEAD karne se playlist ka size aata hai (3.6 KB), media ka nahi.
        # Wo number jhooth hai - is liye manifest wale format par size "unknown" hi rehta hai.
        is_manifest = ("m3u8" in proto or "dash" in proto or furl.endswith((".m3u8", ".mpd")))
        if is_manifest:
            sz = 0
        # Seedha file link (.mp4/.webm/.mkv): yt-dlp container padh nahi pata, is liye vcodec/acodec
        # dono None aate hain. Pehle aisa format chhoot jata tha aur aadmi ko sirf "audio" dikhta tha.
        if v == "none" and a == "none" and ext in ("mp4", "webm", "mkv", "mov", "m4v") and not is_manifest:
            v = "file"
        h = f.get("height")
        if v != "none":
            # Seedha .mp4/.webm link par yt-dlp height nahi deta - pehle aise format chhoot jata tha
            # aur aadmi ko sirf "audio" dikhta tha. Ab height 0 = "original" (jo file hai wahi).
            h = int(h) if h else 0
            if 0 < h < 144:
                continue
            prev = best.get(h)
            # prefer a video-only stream: we always merge audio with bv*+ba
            rank = 1 if a == "none" else 0
            if prev is None or rank > prev[0] or (rank == prev[0] and sz > prev[1]):
                best[h] = (rank, sz, f.get("format_id"), f, is_manifest)
        elif v == "none" and a != "none" and sz >= audio:
            audio = sz
            audio_url = f.get("url")
    q = quote(url, safe="")
    if not audio and audio_url:
        audio = head_size(audio_url) or 0
    formats = []
    for h in sorted(best, reverse=True):
        rank, sz, fid, f, is_manifest = best[h]
        if not sz and not is_manifest:
            sz = head_size(f.get("url")) or 0
        total = (sz + (audio if rank == 1 else 0)) if sz else 0
        # portrait video: yt-dlp reports height as the long side, label by short side
        w = f.get("width") or 0
        label = min(int(w), h) if w else h
        formats.append({
            "id": ("%dp-mp4" % label) if label else "original-mp4",
            "quality": ("%dp" % label) if label else "original",
            "ext": "mp4", "height": h,
            "size_bytes": total or None, "size_text": size_text(total), "kind": "video",
            "url": "%s/api/dl?u=%s&h=%d&c=mp4" % (base, q, h),
        })
    formats.append({
        "id": "audio-mp3", "quality": "audio", "ext": "mp3", "height": 0,
        "size_bytes": audio or None, "size_text": size_text(audio), "kind": "audio",
        "url": "%s/api/dl?u=%s&a=mp3" % (base, q),
    })
    rows = [{"h": f["height"] or 0, "size": f["size_bytes"] or 0}
            for f in formats if f["kind"] == "video"]
    return {
        "ok": True,
        "title": info.get("title") or "",
        "uploader": info.get("uploader") or "",
        "duration": info.get("duration") or 0,
        "thumb": info.get("thumbnail") or "",
        "site": info.get("extractor_key") or info.get("extractor") or "",
        "url": url,
        "formats": formats,
        "play": "%s/play?u=%s" % (base, q),
        # legacy keys the page already uses
        "heights": rows,
        "audioSize": audio,
    }


def _base(req: Request):
    try:
        return str(req.base_url).rstrip("/")
    except Exception:
        return ""


@app.post("/api/probe")
def probe(body: ProbeIn, req: Request):
    if not rate_ok(req):
        return JSONResponse({"ok": False, "reason": "rate_limited",
                             "message": "Bahut zyada requests - 1 minute baad try karo."}, status_code=429)
    return JSONResponse(probe_payload(body.url, _base(req)))


@app.get("/api/probe")
def probe_get(req: Request, url: str = ""):
    if not rate_ok(req):
        return JSONResponse({"ok": False, "reason": "rate_limited",
                             "message": "Bahut zyada requests - 1 minute baad try karo."}, status_code=429)
    return JSONResponse(probe_payload(url, _base(req)))


def _new_job(url, body):
    jid = uuid.uuid4().hex[:12]
    d = os.path.join(WORK, jid)
    os.makedirs(d, exist_ok=True)
    JOBS[jid] = {"id": jid, "state": "queued", "pct": 0, "line": "", "file": None,
                 "name": "", "size": 0, "dir": d, "created": time.time()}
    threading.Thread(target=run_job, args=(jid, url, body), daemon=True).start()
    return jid


@app.get("/api/dl")
def dl(u: str = "", h: int = 0, c: str = "mp4", a: str = ""):
    """Direct download link: starts (or reuses) a job, then redirects to the file."""
    url = (u or "").strip()
    if not url:
        raise HTTPException(400, "Link khali hai")
    if MEGA.search(url) or YT.search(url):
        raise HTTPException(400, "Ye link server se nahi chalta - app use karo.")
    cleanup_old()
    key = hashlib.sha1((url + "|%d|" % h + c + "|" + a).encode()).hexdigest()[:12]
    jid = DL_KEYS.get(key)
    job = JOBS.get(jid) if jid else None
    if (not job) or job["state"] == "error" or (job["state"] == "done" and
                                                time.time() - job["created"] > JOB_TTL):
        body = JobIn(url=url, mode=("audio" if a else "video"), height=h,
                     container=(c or "mp4"), audio=(a or "mp3"))
        jid = _new_job(url, body)
        DL_KEYS[key] = jid
    return RedirectResponse("/api/file/%s" % jid, status_code=302)


@app.post("/api/start")
def start(body: JobIn):
    url = (body.url or "").strip()
    if not url:
        raise HTTPException(400, "Link khali hai")
    if MEGA.search(url):
        raise HTTPException(400, "Mega link sirf app me chalta hai, server par nahi.")
    if YT.search(url):
        raise HTTPException(400, "YouTube ke liye app use karo.")
    cleanup_old()
    room = cap_bytes()
    if room < 100 * 1024 * 1024:
        raise HTTPException(507, "Server par jagah kam hai. Thodi der baad try karo.")
    jid = _new_job(url, body)
    return {"id": jid}


def sanitize_title(t):
    t = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", " ", t or "")
    t = re.sub(r"\s+", " ", t).strip().strip(".")
    return t[:100].strip() or "video"


def probe_height(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                              "-show_entries", "stream=width,height", "-of", "csv=p=0", path],
                             capture_output=True, text=True, timeout=20).stdout.strip()
        w, h = [int(x) for x in out.split(",")[:2]]
        return min(w, h)
    except Exception:
        return 0


def final_name(job_dir, title, kind, height, ext):
    t = sanitize_title(title)
    if kind == "audio":
        stem = "%s - audio" % t
    else:
        h = height or 0
        stem = ("%s - %dp" % (t, h)) if h else t
    name = stem + "." + ext.lstrip(".")
    n = 2
    while os.path.exists(os.path.join(job_dir, name)):
        name = "%s (%d).%s" % (stem, n, ext.lstrip("."))
        n += 1
    return name



# ---------------- fastdl: direct file links (Prism engine) ----------------
try:
    import fastdl
except Exception:                                     # pragma: no cover
    fastdl = None

DIRECT_EXT = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv", ".m4v",
              ".mp3", ".m4a", ".opus", ".flac", ".wav", ".aac",
              ".zip", ".rar", ".7z", ".apk", ".pdf", ".iso", ".img", ".tar", ".gz")

def is_direct_file(url: str) -> bool:
    try:
        return url.split("?")[0].lower().endswith(DIRECT_EXT)
    except Exception:
        return False


def fast_direct(url: str, dest: str, connections: int = 8, speed_limit: int = 0,
                progress=None) -> str:
    if fastdl is None:
        raise RuntimeError("fastdl maujood nahi")
    return fastdl.Downloader(url, dest, connections=connections,
                             speed_limit=speed_limit, progress=progress).run()

def run_job(jid, url, body):
    job = JOBS[jid]
    job["state"] = "running"

    if fastdl is not None and is_direct_file(url):
        try:
            p = fastdl.probe(url, timeout=10)
            if p.size and p.ranges:
                ext = os.path.splitext(url.split("?")[0])[1].lower()
                name = os.path.basename(url.split("?")[0]) or ("file" + ext)
                dest = os.path.join(job["dir"], name)
                conns = int(os.environ.get("MZ_FASTDL_CONN", "8"))
                lim = int(os.environ.get("MZ_FASTDL_LIMIT", "0"))
                job["line"] = f"fastdl: {conns} connection, {p.size} bytes"

                def _prog(done, total, _job=job):
                    if total:
                        _job["pct"] = round(done * 100.0 / total, 1)

                fast_direct(url, dest, connections=conns, speed_limit=lim, progress=_prog)
                job["file"] = dest
                job["name"] = os.path.basename(dest)
                job["size"] = os.path.getsize(dest)
                job["pct"] = 100
                job["state"] = "done"
                return
        except Exception as e:
            job["line"] = f"fastdl nahi chala, yt-dlp par: {str(e)[:120]}"

    out_tmpl = os.path.join(job["dir"], "%(title).90B.%(ext)s")
    args = ["-o", out_tmpl, "--no-mtime", "--newline", "--concurrent-fragments", "4"]
    if shutil.which("aria2c"):
        args += ["--downloader", "http,https:aria2c",
                 "--downloader-args", "aria2c:-x8 -s8 -k1M --console-log-level=warn"]
    if body.mode == "audio":
        args += ["-f", "ba/b", "-x", "--audio-format", body.audio or "mp3", "--audio-quality", "0"]
    else:
        h = int(body.height or 0)
        args += ["-f", ("bv*+ba/b" if h <= 0 else
                        f"bv*[height<={h}]+ba/b[height<={h}]/b"),
                 "--merge-output-format", "mkv" if body.container == "mkv" else "mp4"]
    cmd = ["yt-dlp", "--no-warnings", "--no-playlist"] + args + [url]
    pct_re = re.compile(r"\[download\]\s+([\d.]+)%")
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, bufsize=1)
        for line in p.stdout:
            line = line.strip()
            m = pct_re.search(line)
            if m:
                job["pct"] = float(m.group(1))
            job["line"] = line[:200]
        p.wait()
        files = [os.path.join(job["dir"], f) for f in os.listdir(job["dir"])]
        files = [f for f in files if os.path.isfile(f) and not f.endswith((".part", ".ytdl"))]
        if not files:
            job["state"] = "error"
            job["line"] = "File nahi bani."
            return
        f = max(files, key=os.path.getmtime)
        if os.path.getsize(f) > MAX_BYTES:
            os.remove(f)
            job["state"] = "error"
            job["line"] = "File server ki jagah se badi hai."
            return
        stem = os.path.splitext(os.path.basename(f))[0]
        ext = os.path.splitext(f)[1]
        kind = "audio" if body.mode == "audio" else "video"
        h = probe_height(f) if kind == "video" else 0
        if not h and body.height:
            h = int(body.height)
        try:
            new_name = final_name(job["dir"], stem, kind, h, ext)
            if new_name != os.path.basename(f):
                os.rename(f, os.path.join(job["dir"], new_name))
                f = os.path.join(job["dir"], new_name)
        except Exception:
            pass
        job["file"] = f
        job["name"] = os.path.basename(f)
        job["size"] = os.path.getsize(f)
        job["pct"] = 100
        job["state"] = "done"
    except Exception as e:
        job["state"] = "error"
        job["line"] = str(e)[:200]


@app.get("/api/status/{jid}")
def status(jid: str):
    job = JOBS.get(jid)
    if not job:
        raise HTTPException(404, "Job nahi mila")
    return {k: job[k] for k in ("id", "state", "pct", "line", "name", "size")}


@app.get("/api/file/{jid}")
def get_file(jid: str):
    job = JOBS.get(jid)
    if not job:
        raise HTTPException(404, "Job nahi mila")
    deadline = time.time() + 95
    while job["state"] in ("queued", "running") and time.time() < deadline:
        time.sleep(1)
    if job["state"] != "done" or not job["file"]:
        raise HTTPException(404, "File abhi taiyar nahi - thodi der baad phir try karo")
    return FileResponse(job["file"], filename=job["name"], media_type="application/octet-stream")


SELFTEST_B64 = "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"


@app.get("/selftest.mp4")
def selftest_mp4():
    import base64 as _b64
    from fastapi.responses import Response
    return Response(content=_b64.b64decode(SELFTEST_B64), media_type="video/mp4")


@app.get("/selftest")
def selftest_page():
    return HTMLResponse("""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sniffer self-test</title></head>
<body style="background:#0b0b0f;color:#f2f2f5;font-family:system-ui;padding:16px">
<h3>Sniffer self-test</h3>
<p style="color:#9a9aa8;font-size:14px">Is page par ek asli chhota mp4 hai. Sniffer zinda hai to neeche bar aayegi.</p>
<video src="/selftest.mp4" controls playsinline style="width:100%;border-radius:12px;background:#000"></video>
</body></html>""")


@app.get("/selftest-inner")
def selftest_inner():
    return HTMLResponse("""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Inner player</title></head>
<body style="background:#000;color:#fff;font-family:system-ui;padding:12px">
<p style="color:#9a9aa8;font-size:13px">Ye iframe ke andar ka player hai.</p>
<video src="/selftest.mp4" controls playsinline style="width:100%%;border-radius:10px"></video>
</body></html>""")


@app.get("/selftest2")
def selftest2():
    return HTMLResponse("""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Sniffer self-test 2 (iframe)</title></head>
<body style="background:#0b0b0f;color:#f2f2f5;font-family:system-ui;padding:16px">
<h3>Self-test 2 - iframe ke andar video</h3>
<p style="color:#9a9aa8;font-size:14px">Video ek iframe ke andar hai. Scan ko iframe ke andar jaakar mp4 dhundhna chahiye.</p>
<iframe src="/selftest-inner" style="width:100%%;height:280px;border:0;border-radius:12px"></iframe>
</body></html>""")


@app.get("/healthz")
def health():
    rc, out, err = ytdlp(["--version"], timeout=30)
    return {"ok": True, "ytdlp": out.strip(), "jobs": len(JOBS),
            "aria2": bool(shutil.which("aria2c")), "free_mb": free_bytes() // (1024 * 1024),
            "cap_mb": cap_bytes() // (1024 * 1024)}


def clean_err(err):
    e = (err or "").strip().splitlines()
    msg = e[-1] if e else "Kuch galat hua"
    msg = re.sub(r"^ERROR:\s*", "", msg)
    if "sign in to confirm" in msg.lower():
        return "YouTube server se block hai - app use karo."
    return msg[:300]


PAGE = r"""<!DOCTYPE html>
<html lang="hi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1">
<title>MZ Player - Online & Offline</title>
<style>
  :root{--bg:#0b0b0f;--card:#15151c;--card2:#1c1c25;--line:#2a2a36;--txt:#f2f2f5;--dim:#9a9aa8;
        --amber:#ffb020;--amber2:#ff8a00;--ok:#37d67a;--bad:#ff5c5c}
  *{box-sizing:border-box}
  html,body{margin:0;background:var(--bg);color:var(--txt);font-size:15px;
    font-family:-apple-system,"Segoe UI",Roboto,system-ui,sans-serif}
  body{padding:14px 14px 40px;max-width:560px;margin:0 auto}
  header{display:flex;align-items:center;gap:10px;margin:6px 0 16px}
  .logo{width:40px;height:40px;border-radius:12px;background:linear-gradient(135deg,var(--amber),var(--amber2));
    display:flex;align-items:center;justify-content:center;font-weight:800;color:#1a1206;font-size:19px;flex:none}
  h1{font-size:16px;margin:0;font-weight:700;line-height:1.2}
  .sub{font-size:11.5px;color:var(--dim);margin-top:3px}
  .card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:14px;margin-bottom:12px}
  textarea{width:100%;min-height:70px;background:var(--card2);border:1px solid var(--line);border-radius:12px;
    color:var(--txt);padding:12px;font-size:14px;resize:none;outline:none;font-family:inherit}
  textarea::placeholder{color:#6b6b7a}
  .row{display:flex;gap:8px;margin-top:10px}
  button{border-radius:12px;padding:13px 10px;font-size:14.5px;font-weight:600;background:var(--card2);
    color:var(--txt);border:1px solid var(--line);cursor:pointer;flex:1}
  button.primary{background:linear-gradient(135deg,var(--amber),var(--amber2));color:#1a1206;border:0}
  button.ghost{background:transparent}
  .label{font-size:11.5px;color:var(--dim);text-transform:uppercase;letter-spacing:.7px;margin:4px 0 8px}
  .chip{display:inline-block;padding:9px 13px;border-radius:10px;background:var(--card2);
    border:1px solid var(--line);font-size:13px;margin:0 8px 8px 0;cursor:pointer}
  .chip.on{background:rgba(255,176,32,.14);border-color:var(--amber);color:var(--amber);font-weight:600}
  .prev{display:flex;gap:12px;align-items:flex-start}
  .prev img{width:104px;height:64px;object-fit:cover;border-radius:10px;background:#000;flex:none}
  .ttl{font-size:14px;font-weight:600;line-height:1.35}
  .meta{font-size:11.5px;color:var(--dim);margin-top:5px}
  .bar{height:8px;border-radius:99px;background:#262632;overflow:hidden;margin:10px 0 8px}
  .bar>i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--amber),var(--amber2));transition:width .3s}
  .st{font-size:12.5px;color:var(--dim);word-break:break-word}
  .ok{color:var(--ok)} .bad{color:var(--bad)}
  .qrow{display:flex;align-items:center;gap:10px;padding:9px 0;border-bottom:1px solid var(--line)}
  .qrow:last-child{border-bottom:0}
  .qrow .n{flex:1;font-size:14px;font-weight:600}
  .qrow .n small{display:block;font-size:11px;color:var(--dim);font-weight:400;margin-top:2px}
  .qrow button{flex:none;padding:9px 14px;font-size:13px;border-radius:10px}
  .note{font-size:12px;color:var(--dim);line-height:1.55}
  .hide{display:none !important}
  a{color:var(--amber)}
</style>
</head>
<body>
<header>
  <div class="logo">Z</div>
  <div>
    <h1>MZ Player - Online & Offline</h1>
    <div class="sub" id="engine">Taiyar hai</div>
  </div>
</header>

<div class="card" id="findcard">
  <div class="label">Film ya series dhoondo</div>
  <textarea id="q" placeholder="Naam likho... (jaise The Wheel of Time)" style="min-height:46px"></textarea>
  <div class="row"><button id="findBtn" class="primary">Search</button></div>
  <div class="st" id="findmsg" style="margin-top:8px"></div>
  <div id="findlist"></div>
</div>

<div class="card">
  <textarea id="url" placeholder="Video ka link paste karo..."></textarea>
  <div class="row">
    <button id="paste" class="ghost">Paste</button>
    <button id="check" class="primary">Check karo</button>
  </div>
  <div class="st" id="msg" style="margin-top:8px"></div>
</div>

<div class="card hide" id="ytcard">
  <div class="ttl" id="yttitle">YouTube yahan nahi chalta</div>
  <div class="st" id="ytmsg" style="margin-top:8px"></div>
  <div class="row" style="margin-top:12px">
    <a id="appdl" href="https://huggingface.co/datasets/husainilibrary/zama-direct-dl-builds/resolve/main/MZPlayer-1.7-v7a.apk" style="flex:1;text-decoration:none">
      <button class="primary" style="width:100%">MZ Player app download karo</button>
    </a>
  </div>
</div>

<div class="card hide" id="preview">
  <div class="prev">
    <img id="thumb" src="" alt="">
    <div style="flex:1;min-width:0">
      <div class="ttl" id="title">-</div>
      <div class="meta" id="meta">-</div>
    </div>
  </div>
</div>

<div class="card hide" id="opts">
  <div class="label">Format</div>
  <div><span class="chip on" id="c_mp4">MP4</span><span class="chip" id="c_mkv">MKV</span></div>
  <div class="row" style="margin-top:4px"><button id="playBtn" class="ghost">Link se chalao</button></div>
  <div class="label" style="margin-top:12px">Quality - har ek ka apna download</div>
  <div id="qualities"></div>
</div>

<div class="card hide" id="prog">
  <div class="st" id="phead">Download ho raha hai...</div>
  <div class="bar"><i id="barfill"></i></div>
  <div class="st" id="pdetail">-</div>
</div>

<div class="card hide" id="result">
  <div class="st ok" id="rdone">Taiyar hai</div>
  <div class="ttl" id="rname" style="margin-top:8px"></div>
  <video id="rvid" controls playsinline style="width:100%;border-radius:12px;margin-top:10px;background:#000"></video>
  <div class="row" style="margin-top:12px"><a id="dl" href="#" style="flex:1;text-decoration:none"><button class="primary" style="width:100%">Download karo</button></a></div>
  <div class="row"><button id="mkLink">Link banao</button></div>
  <div class="st" id="linkst" style="margin-top:8px"></div>
  <div class="linkbox hide" id="sharebox"><span id="shareurl"></span></div>
</div>

<div class="card">
  <div class="note">
    <b>Note:</b> Free server par pehli baar kholne me 30-60 second lag sakta hai (server so jata hai, phir jag jata hai).<br><br>
    <b>YouTube:</b> site par YouTube nahi chalta - YouTube datacenter IP block karta hai. YouTube ke liye MZ Player app use karo.
    HDHub4u, FilmyFly, Vegamovies jaan-boojh kar nahi hain. Mega agle update me.
  </div>
</div>

<script>
var S={url:'',heights:[],container:'mp4',job:null,timer:null};
function $(id){return document.getElementById(id);}
function mb(b){if(!b||b<0)return '';var m=b/1048576;return m<1?(b/1024).toFixed(0)+' KB':m.toFixed(m<10?1:0)+' MB';}
function msg(t,bad){var e=$('msg');e.className='st '+(bad?'bad':'ok');e.textContent=t||'';}
function show(id,on){$(id).classList.toggle('hide',!on);}

function probe(){
  var u=$('url').value.trim();
  if(!u){msg('Pehle link paste karo.',true);return;}
  S.url=u; msg('Link check ho raha hai...');
  show('result',false); show('ytcard',false);
  fetch('/api/probe',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url:u})})
    .then(function(r){return r.json().then(function(j){return {ok:r.ok,j:j};});})
    .then(function(o){
      if(!o.ok){ msg(o.j.detail||'Kuch galat hua',true); return; }
      if(o.j.mega){
        show('preview',false); show('opts',false); show('result',false); show('prog',false);
        $('yttitle').textContent='Mega sirf app me chalta hai';
        $('ytmsg').textContent=o.j.message||'Server par Mega nahi khulta (RAM ki limit). App me link daalo.';
        show('ytcard',true); msg(''); return;
      }
      if(o.j.youtube){
        show('preview',false); show('opts',false); show('result',false); show('prog',false);
        $('yttitle').textContent='YouTube yahan nahi chalta';
        $('ytmsg').textContent=o.j.message||'YouTube datacenter IP block karta hai. App use karo - wahan phone ke internet se chalta hai.';
        show('ytcard',true); msg(''); return;
      }
      show('ytcard',false);
      msg('');
      $('thumb').src=o.j.thumb||''; $('title').textContent=o.j.title||'-';
      var d=o.j.duration||0;
      $('meta').textContent=(o.j.site||'')+(d?' - '+Math.floor(d/60)+':'+('0'+(d%60)).slice(-2):'')+(o.j.uploader?' - '+o.j.uploader:'');
      S.heights=o.j.heights||[]; buildList();
      show('preview',true); show('opts',true);
    })
    .catch(function(){ msg('Server se baat nahi hui.',true); });
}

function buildList(){
  var q=$('qualities'); q.innerHTML='';
  var hs=S.heights||[];
  if(!hs.length){
    var db=document.createElement('div'); db.className='qrow';
    db.innerHTML='<div class="n">Best quality<small>Ye site ek hi quality deti hai</small></div>';
    var bb=document.createElement('button'); bb.className='primary'; bb.textContent='Download';
    bb.onclick=function(){ startJob('video',0,S.container,''); };
    db.appendChild(bb); q.appendChild(db);
  }
  for(var i=0;i<hs.length;i++){(function(row){
    var d=document.createElement('div'); d.className='qrow';
    d.innerHTML='<div class="n">'+row.h+'p<small>'+(row.size?mb(row.size):'size pata nahi')+'</small></div>';
    var b=document.createElement('button'); b.className='primary'; b.textContent='Download';
    b.onclick=function(){ startJob('video',row.h,S.container,''); };
    d.appendChild(b); q.appendChild(d);
  })(hs[i]);}
  var d2=document.createElement('div'); d2.className='qrow';
  d2.innerHTML='<div class="n">Sirf audio<small>MP3</small></div>';
  var b2=document.createElement('button'); b2.textContent='Download';
  b2.onclick=function(){ startJob('audio',0,'','mp3'); };
  d2.appendChild(b2); q.appendChild(d2);
}

function startJob(mode,h,c,a){
  show('prog',true); show('result',false);
  $('phead').textContent='Shuru ho raha hai...'; $('barfill').style.width='0%'; $('pdetail').textContent='';
  fetch('/api/start',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({url:S.url,mode:mode,height:h,container:c,audio:a})})
    .then(function(r){return r.json().then(function(j){return {ok:r.ok,j:j};});})
    .then(function(o){
      if(!o.ok){ msg(o.j.detail||'Shuru nahi hua',true); show('prog',false); return; }
      S.job=o.j.id; poll();
    })
    .catch(function(){ msg('Server se baat nahi hui.',true); show('prog',false); });
}

function poll(){
  if(!S.job) return;
  fetch('/api/status/'+S.job).then(function(r){return r.json();}).then(function(j){
    if(j.state==='running'||j.state==='queued'){
      $('phead').textContent='Download ho raha hai... '+(j.pct||0)+'%';
      $('barfill').style.width=(j.pct||0)+'%';
      $('pdetail').textContent=j.line||'';
      S.timer=setTimeout(poll,1500);
    } else if(j.state==='done'){
      show('prog',false); show('result',true);
      $('rdone').textContent='Taiyar hai - '+mb(j.size);
      $('rname').textContent=j.name||'';
      $('dl').href='/api/file/'+S.job;
      $('rvid').src='/api/file/'+S.job;
      $('sharebox').classList.add('hide'); $('linkst').textContent='';
      msg('');
    } else {
      show('prog',false);
      msg(j.line||'Download fail hua.',true);
    }
  }).catch(function(){ S.timer=setTimeout(poll,3000); });
}

$('check').onclick=probe;
$('playBtn').onclick=function(){
  if(!S.url){msg('Pehle link paste karo.',true);return;}
  window.open('/play?u='+encodeURIComponent(S.url),'_blank');
};
$('mkLink').onclick=function(){
  if(!S.job){return;}
  $('linkst').textContent='Link ban raha hai...';
  fetch('/api/share/'+S.job,{method:'POST'}).then(function(r){return r.json().then(function(j){return {ok:r.ok,j:j};});})
    .then(function(o){
      if(!o.ok){ $('linkst').textContent=o.j.detail||'Link nahi bana'; return; }
      var full=location.origin+o.j.watch;
      $('shareurl').textContent=full;
      $('sharebox').classList.remove('hide');
      $('linkst').textContent='72 ghante tak chalega. Ye link public hai - apni video ke liye use karo.';
      if(navigator.clipboard){navigator.clipboard.writeText(full).catch(function(){});}
    })
    .catch(function(){ $('linkst').textContent='Link nahi bana'; });
};
$('paste').onclick=function(){
  if(navigator.clipboard&&navigator.clipboard.readText){
    navigator.clipboard.readText().then(function(t){$('url').value=t.trim();}).catch(function(){msg('Paste manually karo.',true);});
  } else msg('Paste manually karo.',true);
};
$('c_mp4').onclick=function(){S.container='mp4';$('c_mp4').classList.add('on');$('c_mkv').classList.remove('on');};
$('c_mkv').onclick=function(){S.container='mkv';$('c_mkv').classList.add('on');$('c_mp4').classList.remove('on');};
fetch('/healthz').then(function(r){return r.json();}).then(function(j){
  $('engine').textContent='Taiyar hai'+(j.ytdlp?' - yt-dlp '+j.ytdlp:'');
}).catch(function(){ $('engine').textContent='Server check nahi hua'; });
</script>

<script>
(function(){
  var $=function(i){return document.getElementById(i)};
  window.__ph=function(img){
    var ch=img.getAttribute('data-ch')||'?';
    img.outerHTML='<div style="width:64px;height:94px;border-radius:9px;flex:none;background:#1c1c25;border:1px solid #2a2a36;display:flex;align-items:center;justify-content:center;font-weight:800;font-size:26px;color:#ffb020">'+ch+'</div>';
  };
  function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
  function msg(t,bad){var m=$('findmsg'); m.textContent=t||''; m.className='st'+(bad?' bad':'')}
  function jwBtn(t){return '<a class="b" target="_blank" rel="noopener" style="display:inline-block;margin:8px 6px 0 0;padding:9px 13px;border-radius:10px;text-decoration:none;font-size:13px;font-weight:600;background:#1c1c25;border:1px solid #2a2a36;color:#ffb020" href="'+esc(t)+'">Kahan dekhein (JustWatch)</a>'}
  function poster(src,t){
    var box='width:64px;height:94px;border-radius:9px;flex:none';
    if(!src){
      var ch=(t||'?').trim().charAt(0).toUpperCase()||'?';
      return '<div style="'+box+';background:#1c1c25;border:1px solid #2a2a36;display:flex;align-items:center;justify-content:center;font-weight:800;font-size:26px;color:#ffb020">'+esc(ch)+'</div>';
    }
    var ch2=(t||'?').trim().charAt(0).toUpperCase()||'?';
    return '<img src="'+esc(src)+'" data-ch="'+esc(ch2)+'" onerror="window.__ph(this)" alt="" style="'+box+';object-fit:cover;background:#000">';
  }
  function drawList(d){
    var h='';
    d.results.forEach(function(r){
      h+='<div style="display:flex;gap:11px;align-items:flex-start;padding:10px 0;border-bottom:1px solid #2a2a36">'
        + poster(r.poster,r.title)
        + '<div style="flex:1;min-width:0">'
        + '<div class="ttl">'+esc(r.title)+'</div>'
        + '<div class="meta">'+esc(r.year||'')+' &middot; '+esc(r.type||'')+'</div>'
        + '<div><a class="b" href="#" data-id="'+esc(r.id)+'" style="display:inline-block;margin:8px 6px 0 0;padding:9px 13px;border-radius:10px;text-decoration:none;font-size:13px;font-weight:600;background:#1c1c25;border:1px solid #2a2a36;color:#ffb020">Detail</a></div></div></div>';
    });
    $('findlist').innerHTML=h;
    Array.prototype.forEach.call($('findlist').querySelectorAll('a[data-id]'),function(a){
      a.onclick=function(e){e.preventDefault(); openTitle(a.getAttribute('data-id'))};
    });
  }
  function drawTitle(d){
    var h='<div style="display:flex;gap:12px;align-items:flex-start;margin-top:10px">'
      + poster(d.poster,d.title)
      + '<div style="flex:1;min-width:0"><div class="ttl">'+esc(d.title)+'</div>'
      + '<div class="meta">'+esc(d.year)+' &middot; '+esc(d.type)+(d.seasons?' &middot; '+esc(d.seasons)+(String(d.seasons)==='1'?' season':' seasons'):'')+' &middot; '+esc(d.runtime)+'</div>'
      + '<div class="meta">Rating: '+esc(d.rating||'-')+(d.votes?' ('+esc(d.votes)+')':'')+'</div></div></div>'
      + '<div class="st" style="margin-top:10px"><b>Bhasha:</b> '+esc(d.language||'-')+' &middot; '+esc(d.dub_note)+'</div>'
      + '<div class="st" style="margin-top:4px"><b>Genre:</b> '+esc(d.genre||'-')+'</div>'
      + (d.plot?'<div class="st" style="margin-top:6px">'+esc(d.plot)+'</div>':'')
      + (d.cast?'<div class="st" style="margin-top:6px"><b>Cast:</b> '+esc(d.cast)+'</div>':'')
      + '<div>'+jwBtn(d.jw)+'<a class="b" href="#" id="uselink" style="display:inline-block;margin:8px 6px 0 0;padding:9px 13px;border-radius:10px;text-decoration:none;font-size:13px;font-weight:600;background:#1c1c25;border:1px solid #2a2a36;color:#ffb020">Apna link chalao</a></div>';
    $('findlist').innerHTML=h;
    var u=$('uselink'); if(u){u.onclick=function(e){e.preventDefault();window.scrollTo({top:0,behavior:'smooth'});var t=$('url'); if(t)t.focus()}}
  }
  function openTitle(id){
    msg('Detail aa rahi hai...');
    fetch('/api/title?id='+encodeURIComponent(id)).then(function(r){return r.json()}).then(function(d){
      if(!d.ok){msg(d.message||'Detail nahi aayi',true);return}
      msg(''); drawTitle(d);
    }).catch(function(){msg('Detail nahi aayi',true)});
  }
  function doFind(q){
    if(!q||q.trim().length<2){msg('Kam se kam 2 letter likho',true);return}
    msg('Dhoondh raha hoon...'); $('findlist').innerHTML='';
    fetch('/api/find?q='+encodeURIComponent(q)).then(function(r){return r.json()}).then(function(d){
      if(!d.ok){msg(d.message||'Kuch nahi mila',true);return}
      msg(d.results.length+' title mile'); drawList(d);
      if(d.results.length===1) openTitle(d.results[0].id);
    }).catch(function(){msg('Search nahi chala',true)});
  }
  $('findBtn').onclick=function(){doFind($('q').value)};
  var p=new URLSearchParams(location.search);
  if(p.get('q')){ $('q').value=p.get('q'); doFind(p.get('q'));
    if(p.get('id')) setTimeout(function(){openTitle(p.get('id'))},1200); }
})();
</script>
</body>
</html>
"""



@app.get("/api/stream")
def stream(url: str):
    """Resolve a page link to a direct media URL so the browser can play it."""
    if MEGA.search(url):
        raise HTTPException(400, "Mega link sirf app me chalta hai, server par nahi.")
    if YT.search(url):
        raise HTTPException(400, "YouTube ke liye app use karo.")
    rc, out, err = ytdlp(["-g", "-f", "b[height<=720]/b", url])
    if rc != 0 or not out.strip():
        raise HTTPException(400, clean_err(err))
    return {"src": out.strip().splitlines()[0]}


UPLOAD_HOST = "https://litterbox.catbox.moe/resources/internals/api.php"


def upload_public(path):
    """Single upload path used by both the share link and 'Instinct ko dikhao'."""
    boundary = "----zama" + uuid.uuid4().hex
    name = os.path.basename(path)
    head = []
    for k, v in (("reqtype", "fileupload"), ("time", "72h")):
        head.append(("--" + boundary + "\r\n").encode())
        head.append((f'Content-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n').encode())
    head.append(("--" + boundary + "\r\n").encode())
    head.append((f'Content-Disposition: form-data; name="fileToUpload"; filename="{name}"\r\n'
                 "Content-Type: application/octet-stream\r\n\r\n").encode())
    with open(path, "rb") as fh:
        body = b"".join(head) + fh.read() + ("\r\n--" + boundary + "--\r\n").encode()
    req = urllib.request.Request(UPLOAD_HOST, data=body, headers={
        "Content-Type": "multipart/form-data; boundary=" + boundary,
        "User-Agent": "DirectDL/1.0"})
    with urllib.request.urlopen(req, timeout=600) as r:
        out = r.read().decode("utf-8", "ignore").strip()
    if not out.startswith("http"):
        raise RuntimeError(out[:200])
    return out


WATCH = r"""<!DOCTYPE html><html lang="hi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>__TITLE__</title>
<style>body{margin:0;background:#0b0b0f;color:#f2f2f5;font-family:-apple-system,"Segoe UI",Roboto,sans-serif;padding:14px}
.wrap{max-width:560px;margin:0 auto}video{width:100%;border-radius:14px;background:#000}
h1{font-size:16px;margin:14px 0 8px}
a.btn{display:block;text-align:center;text-decoration:none;background:linear-gradient(135deg,#ffb020,#ff8a00);
color:#1a1206;font-weight:700;padding:14px;border-radius:12px;margin-top:12px}
.note{font-size:12px;color:#9a9aa8;line-height:1.6;margin-top:12px}</style></head>
<body><div class="wrap"><video src="__URL__" controls playsinline preload="metadata"></video>
<h1>__TITLE__</h1>
<a class="btn" href="__URL__" download>Download karo</a>
<div class="note">Ye link 72 ghante tak chalega, uske baad file khud mit jayegi.<br>
Ye link public hai - apni video ke liye use karo. Doosron ki video par public link na banao.</div>
</div></body></html>"""


@app.get("/watch")
def watch(u: str, name: str = "Video"):
    title = re.sub(r"[<>&\"]", "", name)[:80]
    return HTMLResponse(WATCH.replace("__URL__", u.replace('"', "%22")).replace("__TITLE__", title))


@app.get("/play")
def play(u: str):
    if YT.search(u):
        return HTMLResponse("<body style='background:#0b0b0f;color:#f2f2f5;font-family:sans-serif;padding:20px'>"
                            "YouTube ke liye app use karo.</body>")
    rc, out, err = ytdlp(["-g", "-f", "b[height<=720]/b", u])
    if rc != 0 or not out.strip():
        return HTMLResponse("<body style='background:#0b0b0f;color:#f2f2f5;font-family:sans-serif;padding:20px'>"
                            "Ye link chal nahi raha.</body>")
    src = out.strip().splitlines()[0]
    return HTMLResponse(WATCH.replace("__URL__", src.replace('"', "%22")).replace("__TITLE__", "Chalao"))


@app.post("/api/share/{jid}")
def share(jid: str):
    job = JOBS.get(jid)
    if not job or job["state"] != "done" or not job["file"]:
        raise HTTPException(404, "File taiyar nahi")
    try:
        link = upload_public(job["file"])
    except Exception as e:
        raise HTTPException(500, "Upload fail: " + str(e)[:150])
    return {"watch": "/watch?u=" + quote(link) + "&name=" + quote(job["name"]), "file": link}


@app.get("/")
def home():
    return HTMLResponse(PAGE)


# ================= title search (OMDb) + "kahan dekhein" (JustWatch link) =================
# OMDb free key (1,000/din). Har search = 1 request, har detail = 1 request, aur 6 ghante cache.
# Key code me nahi - Render ke environment se aati hai (OMDB_KEY).
OMDB_KEY = os.environ.get("OMDB_KEY", "").strip()
OMDB_BASE = "https://www.omdbapi.com/"
FIND_CACHE = {}


def _cache_get(k, ttl=6 * 3600):
    v = FIND_CACHE.get(k)
    if v and (time.time() - v[0]) < ttl:
        return v[1]
    return None


def _cache_put(k, v):
    FIND_CACHE[k] = (time.time(), v)
    if len(FIND_CACHE) > 400:
        for kk in sorted(FIND_CACHE, key=lambda x: FIND_CACHE[x][0])[:100]:
            FIND_CACHE.pop(kk, None)


def _omdb(params):
    q = {"apikey": OMDB_KEY}
    q.update(params)
    url = OMDB_BASE + "?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers={"User-Agent": SNIFF_UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def _jw(title):
    """JustWatch India par us title ka search - link title se banta hai, andaza se nahi."""
    return "https://www.justwatch.com/in/search?q=" + quote((title or "").strip(), safe="")


def _na(v):
    return "" if v in (None, "N/A") else v


def find_payload(q):
    q = (q or "").strip()
    if len(q) < 2:
        return {"ok": False, "reason": "short_query", "message": "Kam se kam 2 letter likho."}
    if not OMDB_KEY:
        return {"ok": False, "reason": "no_key", "message": "Search abhi taiyar nahi (server par key nahi lagi)."}
    ck = "s:" + q.lower()
    hit = _cache_get(ck)
    if hit:
        return hit
    try:
        d = _omdb({"s": q})
    except Exception:
        return {"ok": False, "reason": "upstream", "message": "Search site se jawab nahi aaya. Thodi der baad try karo."}
    if str(d.get("Response")).lower() == "false":
        if "limit" in str(d.get("Error", "")).lower():
            return {"ok": False, "reason": "quota", "message": "Aaj ki search limit khatam ho gayi (1,000/din). Kal subah reset hogi."}
        return {"ok": False, "reason": "not_found", "message": "Is naam se kuch nahi mila."}
    out = []
    for r in (d.get("Search") or []):
        # Ye film/series ka player hai - game, episode aur baaki kuch list me nahi.
        if str(r.get("Type") or "").lower() not in ("movie", "series"):
            continue
        out.append({"id": r.get("imdbID"), "title": r.get("Title"), "year": r.get("Year"),
                    "type": r.get("Type"), "poster": _na(r.get("Poster")),
                    "jw": _jw(r.get("Title"))})
        if len(out) >= 12:
            break
    payload = {"ok": True, "query": q, "results": out}
    _cache_put(ck, payload)
    return payload


def title_payload(tid):
    tid = (tid or "").strip()
    if not re.match(r"^tt\d{5,}$", tid):
        return {"ok": False, "reason": "bad_id", "message": "Galat id."}
    ck = "i:" + tid
    hit = _cache_get(ck)
    if hit:
        return hit
    if not OMDB_KEY:
        return {"ok": False, "reason": "no_key", "message": "Search abhi taiyar nahi (server par key nahi lagi)."}
    try:
        d = _omdb({"i": tid, "plot": "short"})
    except Exception:
        return {"ok": False, "reason": "upstream", "message": "Detail nahi aayi. Thodi der baad try karo."}
    if str(d.get("Response")).lower() == "false":
        return {"ok": False, "reason": "not_found", "message": "Ye title nahi mila."}
    payload = {
        "ok": True, "id": tid,
        "title": _na(d.get("Title")), "year": _na(d.get("Year")), "type": _na(d.get("Type")),
        "rated": _na(d.get("Rated")), "runtime": _na(d.get("Runtime")), "genre": _na(d.get("Genre")),
        "language": _na(d.get("Language")), "country": _na(d.get("Country")),
        "rating": _na(d.get("imdbRating")), "votes": _na(d.get("imdbVotes")),
        "plot": _na(d.get("Plot")), "cast": _na(d.get("Actors")), "director": _na(d.get("Director")),
        "seasons": _na(d.get("totalSeasons")), "poster": _na(d.get("Poster")),
        # OMDb sirf original bhasha deta hai, dubbed audio nahi - is liye jhoota "Hindi dubbed" badge nahi.
        "dub_note": "Hindi dub: pata nahi",
        "jw": _jw(_na(d.get("Title"))),
    }
    _cache_put(ck, payload)
    return payload


@app.get("/api/find")
def api_find(req: Request, q: str = ""):
    if not rate_ok(req):
        return JSONResponse({"ok": False, "reason": "rate_limited",
                             "message": "Bahut zyada requests - 1 minute baad try karo."}, status_code=429)
    return JSONResponse(find_payload(q))


@app.get("/api/title")
def api_title(req: Request, id: str = ""):
    if not rate_ok(req):
        return JSONResponse({"ok": False, "reason": "rate_limited",
                             "message": "Bahut zyada requests - 1 minute baad try karo."}, status_code=429)
    return JSONResponse(title_payload(id))


# ================= generic page sniffer (30 Dec 2026) =================
# Kisi bhi page ka HTML khud fetch karke usme video ka ASLI address dhoondhta hai.
# Koi site ka naam code me nahi. Koi captcha/wait nahi todta - jo page address
# deta hi nahi, uska saaf jawab "nahi mila" hai, jhoota button nahi.
import ipaddress, socket, urllib.parse

SNIFF_UA = ("Mozilla/5.0 (Linux; Android 13; SM-A125F) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Mobile Safari/537.36")
SNIFF_MAX_BYTES = 1500000
SNIFF_MAX_FRAMES = 3
SNIFF_MAX_CAND = 40
SNIFF_EXT = ("mp4", "webm", "mkv", "m4v", "mov", "m3u8", "mpd")


def _sniff_safe(u):
    """Sirf http(s) aur public host. Localhost / private network band (SSRF guard)."""
    try:
        p = urllib.parse.urlsplit((u or "").strip())
    except Exception:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    try:
        infos = socket.getaddrinfo(p.hostname, None)
    except Exception:
        return None
    for _fam, _t, _p, _c, sa in infos:
        try:
            ip = ipaddress.ip_address(sa[0])
        except Exception:
            return None
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            return None
    return u


def _sniff_get(u, limit=SNIFF_MAX_BYTES, timeout=15):
    req = urllib.request.Request(u, headers={
        "User-Agent": SNIFF_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "identity",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(limit)
        return raw, (r.headers.get("Content-Type") or "").lower(), r.geturl()


def _sniff_attr(tag, name):
    m = re.search(r'\b' + re.escape(name) + r'\s*=\s*["\']([^"\']+)["\']', tag, re.I)
    return m.group(1).strip() if m else None


def _sniff_media_urls(html, base):
    """Ek HTML se har mumkin media address nikalo (koi site-specific niyam nahi)."""
    out = []
    for m in re.finditer(r'<(?:video|source|embed|audio)\b[^>]*>', html, re.I):
        tag = m.group(0)
        for attr in ("src", "data-src", "data-video", "data-url", "data-file"):
            v = _sniff_attr(tag, attr)
            if v:
                out.append(urllib.parse.urljoin(base, v))
    for m in re.finditer(r'<meta[^>]+(?:property|name)\s*=\s*["\']'
                         r'(?:og:video[^"\']*|twitter:player:stream|twitter:player)["\'][^>]*>', html, re.I):
        v = _sniff_attr(m.group(0), "content")
        if v:
            out.append(urllib.parse.urljoin(base, v))
    for m in re.finditer(r'"contentUrl"\s*:\s*"([^"]+)"', html):
        out.append(urllib.parse.urljoin(base, m.group(1).replace("\\/", "/")))
    for m in re.finditer(r'https?:(?:\\?/){2}[^\s"\'<>()\\]+?\.(?:mp4|webm|mkv|m4v|mov|m3u8|mpd)'
                         r'(?:\?[^\s"\'<>()\\]*)?', html, re.I):
        out.append(m.group(0).replace("\\/", "/"))
    clean = []
    for u in out:
        u = u.replace("&amp;", "&").strip()
        if u.startswith("http") and u not in clean:
            clean.append(u)
    return clean


def _sniff_frames(html, base):
    frames = []
    for m in re.finditer(r'<iframe\b[^>]*>', html, re.I):
        v = _sniff_attr(m.group(0), "src") or _sniff_attr(m.group(0), "data-src")
        if v:
            frames.append(urllib.parse.urljoin(base, v))
    return frames[:SNIFF_MAX_FRAMES]


def _sniff_kind(u):
    path = urllib.parse.urlsplit(u).path.lower()
    if path.endswith(".m3u8"):
        return "hls"
    if path.endswith(".mpd"):
        return "dash"
    return "file"


def _sniff_verify(u, timeout=12):
    """Candidate sach me media hai ya nahi. Jhoota link report nahi hota."""
    kind = _sniff_kind(u)
    if not _sniff_safe(u):
        return None
    try:
        if kind in ("hls", "dash"):
            req = urllib.request.Request(u, headers={"User-Agent": SNIFF_UA,
                                                     "Accept-Encoding": "identity",
                                                     "Range": "bytes=0-4095"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read(4096).decode("utf-8", "ignore")
            ok = ("#EXTM3U" in body) if kind == "hls" else ("<MPD" in body or "<?xml" in body[:200])
            if not ok:
                return None
            return {"kind": kind, "size": 0, "ctype": "application/vnd.apple.mpegurl" if kind == "hls" else "application/dash+xml"}
        size, ctype = 0, ""
        try:
            req = urllib.request.Request(u, method="HEAD", headers={"User-Agent": SNIFF_UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                size = int(r.headers.get("Content-Length") or 0)
                ctype = (r.headers.get("Content-Type") or "").lower()
        except Exception:
            pass
        if not ctype or not size:
            req = urllib.request.Request(u, headers={"User-Agent": SNIFF_UA,
                                                     "Accept-Encoding": "identity",
                                                     "Range": "bytes=0-1023"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                ctype = (r.headers.get("Content-Type") or ctype or "").lower()
                cr = r.headers.get("Content-Range") or ""
                if "/" in cr:
                    try:
                        size = int(cr.rsplit("/", 1)[1])
                    except Exception:
                        pass
                if not size:
                    size = int(r.headers.get("Content-Length") or 0)
        if ctype.startswith(("video/", "audio/")):
            return {"kind": "file", "size": size, "ctype": ctype}
        if size >= 200000 and ctype.startswith(("application/octet-stream", "binary/", "application/mp4")):
            return {"kind": "file", "size": size, "ctype": ctype}
        return None
    except Exception:
        return None


def sniff_payload(url, base):
    url = (url or "").strip()
    if not url:
        return {"ok": False, "reason": "empty_url", "message": "Link khali hai"}
    if not _sniff_safe(url):
        return {"ok": False, "reason": "bad_url",
                "message": "Ye address nahi khul sakta (sirf public http/https link)."}
    try:
        raw, ctype, final = _sniff_get(url)
    except Exception as e:
        return {"ok": False, "reason": "page_failed",
                "message": "Page khula hi nahi: " + str(e)[:120]}
    if not ctype.startswith(("text/", "application/xhtml", "application/json", "application/ld")):
        # Seedha media link diya gaya - page nahi
        v = _sniff_verify(final)
        if v:
            return {"ok": True, "page": final, "title": "", "checked": 1,
                    "found": [{"url": final, "kind": v["kind"], "size_bytes": v["size"] or None,
                               "size_text": size_text(v["size"]), "quality": "original",
                               "play": "%s/play?u=%s" % (base, quote(final, safe="")),
                               "download": "%s/api/dl?u=%s&h=0" % (base, quote(final, safe=""))}],
                    "message": "Ye seedha media link hai - page nahi."}
        return {"ok": False, "reason": "not_a_page",
                "message": "Ye page ya media link nahi lagta."}
    html = raw.decode("utf-8", "ignore")
    title = ""
    mt = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    if mt:
        title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", mt.group(1))).strip()[:120]
    cands = _sniff_media_urls(html, final)
    frames = _sniff_frames(html, final)
    for f in frames:
        if len(cands) >= SNIFF_MAX_CAND:
            break
        if not _sniff_safe(f):
            continue
        try:
            fraw, fctype, ffinal = _sniff_get(f, limit=600000, timeout=12)
            if fctype.startswith(("text/", "application/xhtml")):
                cands += _sniff_media_urls(fraw.decode("utf-8", "ignore"), ffinal)
        except Exception:
            continue
    seen, uniq = set(), []
    for u in cands:
        if u not in seen:
            seen.add(u)
            uniq.append(u)
    uniq = uniq[:SNIFF_MAX_CAND]
    found = []
    for u in uniq:
        v = _sniff_verify(u)
        if not v:
            continue
        found.append({
            "url": u, "kind": v["kind"], "size_bytes": v["size"] or None,
            "size_text": size_text(v["size"]) if v["kind"] == "file" else "unknown",
            "quality": "original" if v["kind"] == "file" else ("HLS" if v["kind"] == "hls" else "DASH"),
            "play": "%s/play?u=%s" % (base, quote(u, safe="")),
            "download": "%s/api/dl?u=%s&h=0" % (base, quote(u, safe="")),
        })
    found.sort(key=lambda x: (0 if x["kind"] == "file" else 1, -(x["size_bytes"] or 0)))
    if not found:
        return {"ok": False, "reason": "no_media_in_page", "page": final, "title": title,
                "checked": len(uniq), "frames": len(frames), "found": [],
                "message": "Is page par video ka asli address nahi hai. Page sirf doosri site ke link "
                           "deta hai (jahan wait ya captcha hota hai) - wahan se file nahi khinch sakte. "
                           "Aise page par video chalao, phir app ke browser se link pakdo."}
    return {"ok": True, "page": final, "title": title, "checked": len(uniq),
            "frames": len(frames), "found": found,
            "message": "%d link mile." % len(found)}


@app.get("/api/sniff")
def sniff(req: Request, u: str = ""):
    if not rate_ok(req):
        return JSONResponse({"ok": False, "reason": "rate_limited",
                             "message": "Bahut zyada requests - 1 minute baad try karo."}, status_code=429)
    return JSONResponse(sniff_payload(u, _base(req)))


SNIFF_PAGE = r"""<!DOCTYPE html><html lang="hi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Page sniffer - MZ Player</title>
<style>body{margin:0;background:#0b0b0f;color:#f2f2f5;font-family:-apple-system,"Segoe UI",Roboto,sans-serif;padding:16px}
.wrap{max-width:560px;margin:0 auto}h1{font-size:17px;margin:0 0 4px}
.sub{font-size:12px;color:#9a9aa8;margin-bottom:14px}
input{width:100%;padding:13px;border-radius:12px;background:#1c1c25;border:1px solid #2a2a36;color:#f2f2f5;font-size:14px}
button{margin-top:10px;width:100%;padding:13px;border-radius:12px;border:0;font-size:15px;font-weight:700;
background:linear-gradient(135deg,#ffb020,#ff8a00);color:#1a1206}
.card{background:#15151c;border:1px solid #2a2a36;border-radius:14px;padding:13px;margin-top:12px}
.row{border-top:1px solid #2a2a36;padding:11px 0}.row:first-child{border-top:0}
.q{font-weight:700;font-size:14px}.m{font-size:11.5px;color:#9a9aa8;margin-top:3px;word-break:break-all}
a.b{display:inline-block;margin:8px 6px 0 0;padding:9px 13px;border-radius:10px;text-decoration:none;
font-size:13px;font-weight:600;background:#1c1c25;border:1px solid #2a2a36;color:#ffb020}
.bad{color:#ff5c5c;font-size:13.5px;line-height:1.6}.ok{color:#37d67a;font-size:13px}
</style></head><body><div class="wrap">
<h1>Page sniffer</h1>
<div class="sub">Koi bhi page ka link daalo - MZ Player khud dhoondhega ki us page par video ka asli address hai ya nahi.</div>
<form method="get" action="/sniff"><input name="u" placeholder="https://... page ka link" value="__U__">
<button type="submit">Dhoondo</button></form>
__BODY__
</div></body></html>"""


@app.get("/sniff")
def sniff_page(req: Request, u: str = ""):
    body = ""
    if u:
        d = sniff_payload(u, _base(req))
        if d.get("ok"):
            rows = ""
            for f in d["found"]:
                rows += ('<div class="row"><div class="q">%s</div>'
                         '<div class="m">%s &middot; %s</div>'
                         '<a class="b" href="%s">Chalao</a><a class="b" href="%s">Download</a>'
                         '<div class="m">%s</div></div>') % (
                    f["quality"], f["kind"], f["size_text"], f["play"], f["download"], f["url"][:120])
            body = ('<div class="card"><div class="ok">%s</div>%s</div>'
                    '<div class="card"><div class="m">Page: %s</div></div>') % (
                d["message"], rows, (d.get("title") or u)[:120])
        else:
            body = '<div class="card"><div class="bad">%s</div></div>' % d.get("message", "")
    return HTMLResponse(SNIFF_PAGE.replace("__U__", u.replace('"', "&quot;")).replace("__BODY__", body))
