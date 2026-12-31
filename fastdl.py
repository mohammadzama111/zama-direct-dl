"""fastdl - segmented HTTP downloader with work stealing, crash-safe resume and speed limit.

Prism (FortoGraphy/prism-download-manager) ke engine se liye gaye teen ideas:
  1. ek file kai tukdon me, har tukda apna connection
  2. jo connection jaldi khatam ho, wo sabse badi bachi hui tukdi aadhi le leta hai (work stealing)
  3. resume server se verify hota hai (ETag / Last-Modified), andha continue nahi

Phone/entry-level ke liye default 8 connections, max 16 (32 nahi - RAM aur battery).
"""
import json, os, re, threading, time, urllib.request, urllib.error

UA = "MZPlayer-fastdl/1.0"
DEFAULT_CONN = 8
MAX_CONN = 16
MIN_CHUNK = 256 * 1024          # isse chhota tukda todna bekaar hai
STATE_SUFFIX = ".fastdl.json"


class Probe:
    __slots__ = ("url", "size", "ranges", "etag", "lastmod")

    def __init__(self, url, size, ranges, etag, lastmod):
        self.url, self.size, self.ranges = url, size, ranges
        self.etag, self.lastmod = etag, lastmod


def probe(url, timeout=15):
    """HEAD se size/ranges/etag; HEAD na chale to Range: bytes=0-0 se."""
    def _read(h):
        size = h.get("Content-Length")
        cr = h.get("Content-Range")            # "bytes 0-0/12345"
        if cr and "/" in cr:
            size = cr.rsplit("/", 1)[1]
        try:
            size = int(size)
        except (TypeError, ValueError):
            size = None
        ranges = (h.get("Accept-Ranges", "").lower() == "bytes") or bool(cr)
        return Probe(url, size, ranges, h.get("ETag"), h.get("Last-Modified"))

    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return _read(r.headers)
    except Exception:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return _read(r.headers)


class _Limiter:
    """Simple token bucket - bytes per second, 0 = unlimited."""
    def __init__(self, bps):
        self.bps = bps
        self.lock = threading.Lock()
        self.allow = 0.0
        self.t = time.monotonic()

    def take(self, n):
        if not self.bps:
            return
        while True:
            with self.lock:
                now = time.monotonic()
                self.allow = min(self.bps, self.allow + (now - self.t) * self.bps)
                self.t = now
                if self.allow >= n:
                    self.allow -= n
                    return
                need = (n - self.allow) / self.bps
            time.sleep(min(need, 0.25))


class Downloader:
    def __init__(self, url, dest, connections=DEFAULT_CONN, speed_limit=0,
                 progress=None, timeout=30):
        self.url = url
        self.dest = dest
        self.conn = max(1, min(int(connections or DEFAULT_CONN), MAX_CONN))
        self.limiter = _Limiter(speed_limit)
        self.progress = progress or (lambda done, total: None)
        self.timeout = timeout
        self.lock = threading.Lock()
        self.done = 0
        self.total = 0
        self.error = None
        self.chunks = []            # [[start, end, done_bytes], ...]
        self.p = None

    # ---------- resume state ----------
    def _state_path(self):
        return self.dest + STATE_SUFFIX

    def _load_state(self):
        try:
            with open(self._state_path()) as f:
                return json.load(f)
        except Exception:
            return None

    def _save_state(self):
        st = {"url": self.url, "size": self.p.size,
              "etag": self.p.etag, "lastmod": self.p.lastmod,
              "chunks": self.chunks}
        tmp = self._state_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, self._state_path())

    def _state_ok(self, st):
        """Server ki file wahi hai? (ETag/Last-Modified + size)"""
        if not st:
            return False
        if st.get("size") != self.p.size:
            return False
        if st.get("etag") and self.p.etag and st["etag"] != self.p.etag:
            return False
        if st.get("lastmod") and self.p.lastmod and st["lastmod"] != self.p.lastmod:
            return False
        return True

    # ---------- chunk bookkeeping ----------
    def _take_chunk(self):
        """Sabse badi bachi hui tukdi aadhi kar ke le lo (work stealing)."""
        with self.lock:
            best, best_left = None, 0
            for i, c in enumerate(self.chunks):
                left = (c[1] - c[0]) - c[2]
                if left > best_left:
                    best, best_left = i, left
            if best is None or best_left <= 0:
                return None
            c = self.chunks[best]
            left = (c[1] - c[0]) - c[2]
            if left > 2 * MIN_CHUNK:
                half = left // 2
                new = [c[0] + c[2] + half, c[1], 0]
                c[1] = c[0] + c[2] + half
                self.chunks.insert(best + 1, new)
                return best, c, new
            return best, c, None

    def _worker(self):
        while True:
            got = self._take_chunk()
            if got is None:
                return
            _, c, _ = got
            start = c[0] + c[2]
            end = c[1] - 1
            if start > end:
                continue
            try:
                req = urllib.request.Request(
                    self.url, headers={"User-Agent": UA, "Range": f"bytes={start}-{end}"})
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    if r.status not in (200, 206):
                        raise RuntimeError(f"HTTP {r.status}")
                    with open(self.dest, "r+b") as f:
                        f.seek(start)
                        while True:
                            buf = r.read(256 * 1024)
                            if not buf:
                                break
                            if c[0] + c[2] + len(buf) > c[1]:
                                buf = buf[: c[1] - (c[0] + c[2])]
                            f.write(buf)
                            c[2] += len(buf)
                            with self.lock:
                                self.done += len(buf)
                                d, t = self.done, self.total
                            self.limiter.take(len(buf))
                            self.progress(d, t)
            except Exception as e:
                with self.lock:
                    self.error = self.error or f"{type(e).__name__}: {e}"
                return

    # ---------- main ----------
    def run(self):
        self.p = probe(self.url, self.timeout)
        if self.p.size is None:
            raise RuntimeError("File ka size pata nahi chala")
        self.total = self.p.size
        st = self._load_state()
        resume = self._state_ok(st) and os.path.exists(self.dest)
        if resume:
            self.chunks = [list(c) for c in st["chunks"]]
            with self.lock:
                self.done = sum(c[2] for c in self.chunks)
        else:
            if os.path.exists(self._state_path()):
                os.remove(self._state_path())
            n = self.conn if (self.p.ranges and self.p.size > MIN_CHUNK * self.conn) else 1
            step = self.p.size // n
            self.chunks = [[i * step, (self.p.size if i == n - 1 else (i + 1) * step), 0]
                           for i in range(n)]
            with open(self.dest, "wb") as f:
                f.truncate(self.p.size)
            self.done = 0
        self._save_state()
        threads = [threading.Thread(target=self._worker, daemon=True)
                   for _ in range(self.conn)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if self.error:
            self._save_state()
            raise RuntimeError(self.error)
        if self.done < self.total:
            self._save_state()
            raise RuntimeError(f"adhoora: {self.done}/{self.total}")
        os.remove(self._state_path())
        return self.dest
