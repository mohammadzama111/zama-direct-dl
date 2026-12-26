"""Direct Download Link to Video - website backend.

Runs yt-dlp server-side. YouTube is blocked from datacenter IPs, so it is
refused here with a clear message instead of pretending to work.
"""
import os, re, json, time, uuid, shutil, threading, subprocess, tempfile, urllib.request, hashlib
from fastapi import Request
from urllib.parse import quote
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

APP_DIR = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(tempfile.gettempdir(), "zamadl-jobs")
os.makedirs(WORK, exist_ok=True)
MAX_BYTES = 4 * 1024 * 1024 * 1024      # 4 GB policy cap; real cap is free disk
JOB_TTL = 60 * 60                      # files live one hour

app = FastAPI(title="Direct Download Link to Video")

YT = re.compile(r"(youtube\.com|youtu\.be|youtube-nocookie\.com)", re.I)
BLOCKED = re.compile(r"(hdhub4u|filmyfly|vegamovies)", re.I)
MEGA = re.compile(r"(mega\.nz|mega\.co\.nz)", re.I)

JOBS = {}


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


@app.post("/api/probe")
def probe(body: ProbeIn):
    url = (body.url or "").strip()
    if not url:
        raise HTTPException(400, "Link khali hai")
    if BLOCKED.search(url):
        raise HTTPException(400, "Ye site support nahi hai.")
    if MEGA.search(url):
        return JSONResponse({
            "mega": True,
            "message": "Mega link sirf app me chalta hai. Server par nahi - free server ki RAM 512 MB hai, "
                       "2 GB ki Mega file wahan nahi khulti. App me Mega link daal ke download karo."
        })
    if YT.search(url):
        return JSONResponse({
            "youtube": True,
            "message": "YouTube server se nahi chalta (YouTube datacenter IP block karta hai). "
                       "YouTube ke liye Direct DL app use karo - wahan phone ke internet se chalta hai."
        })
    rc, out, err = ytdlp(["-J", url])
    if rc != 0:
        raise HTTPException(400, clean_err(err))
    info = json.loads(out)
    heights = {}
    best_audio = 0
    for f in info.get("formats") or []:
        v = f.get("vcodec") or "none"
        a = f.get("acodec") or "none"
        size = f.get("filesize") or f.get("filesize_approx") or 0
        if v != "none" and f.get("height"):
            h = int(f["height"])
            if size > heights.get(h, 0):
                heights[h] = size
        elif v == "none" and a != "none":
            best_audio = max(best_audio, size)
    rows = [{"h": h, "size": (s + best_audio) if s else 0}
            for h, s in sorted(heights.items(), reverse=True) if h >= 144]
    return {
        "title": info.get("title") or "",
        "uploader": info.get("uploader") or "",
        "duration": info.get("duration") or 0,
        "thumb": info.get("thumbnail") or "",
        "site": info.get("extractor_key") or info.get("extractor") or "",
        "url": url,
        "heights": rows,
        "audioSize": best_audio,
    }


@app.post("/api/start")
def start(body: JobIn):
    url = (body.url or "").strip()
    if not url:
        raise HTTPException(400, "Link khali hai")
    if MEGA.search(url):
        raise HTTPException(400, "Mega link sirf app me chalta hai, server par nahi.")
    if YT.search(url):
        raise HTTPException(400, "YouTube ke liye app use karo.")
    if BLOCKED.search(url):
        raise HTTPException(400, "Ye site support nahi hai.")
    cleanup_old()
    room = cap_bytes()
    if room < 100 * 1024 * 1024:
        raise HTTPException(507, "Server par jagah kam hai. Thodi der baad try karo.")
    jid = uuid.uuid4().hex[:12]
    d = os.path.join(WORK, jid)
    os.makedirs(d, exist_ok=True)
    JOBS[jid] = {"id": jid, "state": "queued", "pct": 0, "line": "", "file": None,
                 "name": "", "size": 0, "dir": d, "created": time.time()}
    t = threading.Thread(target=run_job, args=(jid, url, body), daemon=True)
    t.start()
    return {"id": jid}


def run_job(jid, url, body):
    job = JOBS[jid]
    job["state"] = "running"
    out_tmpl = os.path.join(job["dir"], "%(title).60B [%(id)s].%(ext)s")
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
    if not job or job["state"] != "done" or not job["file"]:
        raise HTTPException(404, "File taiyar nahi")
    return FileResponse(job["file"], filename=job["name"], media_type="application/octet-stream")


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
<title>Direct Download Link to Video</title>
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
    <h1>Direct Download Link to Video</h1>
    <div class="sub" id="engine">Taiyar hai</div>
  </div>
</header>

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
    <a id="appdl" href="https://huggingface.co/datasets/husainilibrary/husaini-library-books/resolve/main/apks/DirectDL-1.0-v7a.apk" style="flex:1;text-decoration:none">
      <button class="primary" style="width:100%">Direct DL app download karo</button>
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
    <b>YouTube:</b> site par YouTube nahi chalta - YouTube datacenter IP block karta hai. YouTube ke liye Direct DL app use karo.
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
    if BLOCKED.search(url):
        raise HTTPException(400, "Ye site support nahi hai.")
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
