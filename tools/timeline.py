"""Timeline of posts across channels between two UTC timestamps.
Usage: timeline.py decisions.jsonl FROM TO [--all]   (ISO like 2026-10-13T22:30)
Without --all, drone-tracking chatter is hidden.
"""
import json, re, sys
from datetime import datetime, timezone
path, a, b = sys.argv[1:4]
show_all = "--all" in sys.argv
A = datetime.fromisoformat(a).replace(tzinfo=timezone.utc); B = datetime.fromisoformat(b).replace(tzinfo=timezone.utc)
NOISE = re.compile(r"🅿️|бпла|шахед|🛵|реактив|мопед|каб|умпб|дорозвідка|зниження|мінус|🔻", re.I)
KEEP = re.compile(r"баліст|циркон|ракет|швидкісн|вих[іо]д|спуск|пуск|ціл|київ|відбій|загроз", re.I)
sirens = json.load(open(sys.argv[sys.argv.index("--sirens") + 1])) if "--sirens" in sys.argv else []
events = []
for s in sirens:
    if s["src"] != "vol": continue
    for k, lab in (("start", "ALERT ON "), ("end", "ALERT OFF")):
        t = datetime.fromisoformat(s[k])
        if A <= t <= B: events.append((t, f"            ===== KYIV {lab} {s['level']} ====="))
for line in open(path):
    d = json.loads(line)
    t = datetime.fromisoformat(d["ts"])
    if not (A <= t <= B): continue
    v = {"siren": "S", "warning": "W", "clear": "C", "nothing": "."}[d["verdict"]]
    if v == "." and not show_all:
        if d["channel"] == "kpszsu" and (NOISE.search(d["text"]) or not KEEP.search(d["text"])): continue
        if d["channel"] == "war_monitor" and NOISE.search(d["text"]) and not re.search(r"баліст|циркон", d["text"], re.I): continue
    extra = "" if d["outcome"] in ("no_match", "alert") else f"[{d['outcome']}]"
    if d["suppressed"]: extra += "(cooldown)"
    events.append((t, f"{v} {d['channel'][:3]} {extra:12s}| {' / '.join(d['text'].split(chr(10)))[:170]}"))
for t, s in sorted(events, key=lambda e: e[0]):
    print(t.strftime("%m-%d %H:%M:%S"), s)
