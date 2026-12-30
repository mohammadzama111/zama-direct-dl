"""Sniffer self-test - public sample links par asli natija.

Chalane ka tareeka:  python3 selftest_sniff.py
Koi site ka naam code me nahi: har case ek aam public link hai.
"""
import sys
import app

BASE = "https://zama-direct-dl.onrender.com"

# (naam, url, chahiye)  chahiye: "file" | "hls" | None (media nahi hona chahiye) | "blocked"
CASES = [
    ("seedha mp4 link", "https://download.samplelib.com/mp4/sample-5s.mp4", "file"),
    ("page me <video>", "https://www.w3schools.com/html/html5_video.asp", "file"),
    ("HLS wala page", "https://test-streams.mux.dev/", "hls"),
    ("media hi nahi", "https://example.com", None),
    ("4KHub movie page", "https://4khub.net/movie/27205", None),
    ("localhost (SSRF guard)", "http://127.0.0.1:8099/healthz", "blocked"),
]


def run():
    fails = 0
    for name, url, want in CASES:
        d = app.sniff_payload(url, BASE)
        kinds = [f["kind"] for f in d.get("found") or []]
        if want == "blocked":
            good = (d.get("reason") == "bad_url")
            got = d.get("reason")
        elif want is None:
            good = (d.get("ok") is False and d.get("reason") == "no_media_in_page")
            got = "%s/%s" % (d.get("ok"), d.get("reason"))
        else:
            good = bool(d.get("ok")) and want in kinds
            got = "%s %s" % (d.get("ok"), kinds[:4])
        print(("PASS  " if good else "FAIL  ") + name + "  ->  " + str(got))
        if not good:
            fails += 1
            print("      message:", str(d.get("message"))[:120])
    print("\n%d/%d pass" % (len(CASES) - fails, len(CASES)))
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(run())
