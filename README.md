# zama-direct-dl

MZ Player ka download page — link paste karo, video/audio seedha download karo. Render par Python.

## Repo me kya hai

- `app.py` — web server aur page.
- `fastdl.py` — tez download (parallel connections).
- `selftest_sniff.py` — link sniffing ka self-test.
- `Dockerfile` — Render par deploy ke liye.

## Kaise chalayein

- Live: Render par (free plan par pehli call par cold start hota hai). URL confirm karke hi likhna hai —
  is README me jaan-boojh kar URL nahi likha, kyunki bina dekhe likhna jhoot hoga.
- Local: `python app.py`.

## Kya bacha hai

- README pehli baar (2 Jan 2027).
- Render par model key nahi hai; jo bhi download/sniff hota hai wo bina key wale raaste se hota hai.
