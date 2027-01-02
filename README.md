# MZ Player — link se download (Render)

Link paste karo, file PC/phone par aa jati hai. Server-side Python chalta hai, browser par kuch nahi.

- Live: https://zama-direct-dl.onrender.com/
- Server: `app.py` (FastAPI). Har job ka apna folder, file 1 ghante rehti hai, 4 GB tak.
- Engine: `fastdl.py` — ek file kai tukdon me, jo connection jaldi khatam ho wo bachi hui sabse badi tukdi le leta hai (work stealing), resume server se verify hota hai (ETag / Last-Modified).
- YouTube datacenter IP se block hai, is liye saaf mana kar deta hai (jhootha "ho gaya" nahi bolta).
- `selftest_sniff.py` — page se video ka asli address dhoondhne ka test.

## Chalana
```
pip install fastapi uvicorn yt-dlp
uvicorn app:app --port 8080
```
Docker se bhi chalta hai (`Dockerfile`).

Env: `MZ_FASTDL_CONN` = ek file par kitne connection (default 8, max 16).

## Test (2 Jan 2027, asli)
10 MB file, server 256 KB/s per connection: 2 conn 19.4s, 4 conn 9.5s, 8 conn 4.6s, 16 conn 3.3s — chaaron ka md5 source se match.

