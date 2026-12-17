"""Fetch full public history of a Telegram channel via t.me/s (web preview).

Usage: python3 -I fetch_history.py <channel> <out.jsonl> <stop-date YYYY-MM-DD>
Resumable: continues below the lowest id already present in the output file.
"""
import html as html_lib
import json
import re
import sys
import time
import urllib.request
from datetime import datetime

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
POST = re.compile(r'data-post="[^"/]+/(\d+)"')
TEXT = re.compile(r'class="tgme_widget_message_text js-message_text[^"]*"[^>]*>(.*?)</div>', re.S)
TIME = re.compile(r'<time datetime="([^"]+)"')
BR = re.compile(r"<br\s*/?>", re.I)
TAG = re.compile(r"<[^>]+>")


def strip_html(fragment):
    return html_lib.unescape(TAG.sub("", BR.sub("\n", fragment))).strip()


def fetch(url):
    for attempt in range(8):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            wait = min(60, 2 ** attempt)
            print(f"retry {attempt} after {exc!r}, sleeping {wait}s", file=sys.stderr, flush=True)
            time.sleep(wait)
    raise SystemExit(f"giving up on {url}")


def parse(page):
    marks = list(POST.finditer(page))
    out = []
    for i, mark in enumerate(marks):
        block = page[mark.end(): marks[i + 1].start() if i + 1 < len(marks) else len(page)]
        ts = None
        # the message's own timestamp is the last <time> in the block (footer)
        times = TIME.findall(block)
        if times:
            ts = times[-1]
        text_match = TEXT.search(block)
        text = strip_html(text_match.group(1)) if text_match else ""
        out.append({
            "id": int(mark.group(1)),
            "ts": ts,
            "text": text,
            "edited": "tgme_widget_message_meta" in block and ">edited<" in block.replace(" ", ""),
            "fwd": "tgme_widget_message_forwarded_from" in block,
            "reply": "tgme_widget_message_reply" in block,
            "media": bool(re.search(r"tgme_widget_message_(photo|video|document|voice|roundvideo|poll)", block)),
        })
    return out


def main():
    channel, out_path, stop = sys.argv[1], sys.argv[2], sys.argv[3]
    start_before = int(sys.argv[4]) if len(sys.argv) > 4 else None
    stop_id = int(sys.argv[5]) if len(sys.argv) > 5 else 1
    stop_dt = datetime.fromisoformat(stop + "T00:00:00+00:00")
    seen = {}
    try:
        with open(out_path) as fh:
            for line in fh:
                row = json.loads(line)
                seen[row["id"]] = row
    except FileNotFoundError:
        pass
    before = min(seen) if seen else start_before
    out = open(out_path, "a")
    pages = 0
    while True:
        url = f"https://t.me/s/{channel}" + (f"?before={before}" if before else "")
        rows = parse(fetch(url))
        pages += 1
        new = [r for r in rows if r["id"] not in seen]
        if not rows or (before is not None and not [r for r in rows if r["id"] < before]):
            print("no older posts; done", file=sys.stderr)
            break
        for r in new:
            seen[r["id"]] = r
            out.write(json.dumps(r, ensure_ascii=False) + "\n")
        out.flush()
        before = min(r["id"] for r in rows)
        dated = [r["ts"] for r in rows if r["ts"]]
        oldest = min(dated) if dated else None
        if pages % 25 == 0:
            print(f"{channel}: page {pages}, before={before}, oldest={oldest}, total={len(seen)}", file=sys.stderr, flush=True)
        if oldest and datetime.fromisoformat(oldest) < stop_dt:
            print(f"reached {oldest}; done", file=sys.stderr)
            break
        if before <= stop_id:
            print(f"reached id {before}; done", file=sys.stderr)
            break
        time.sleep(0.5)
    print(f"{channel}: total {len(seen)} posts in {pages} pages", file=sys.stderr)


if __name__ == "__main__":
    main()
