"""Replay channel history through the AirDanger brain, offline.

Usage:
  python3 replay.py --src <airdanger-api dir> --history <dir with *.jsonl> \
      [--pushes pushes.json] [--out decisions.jsonl] [--since ISO] [--channels a,b]

Every post goes through app.brain.process_request exactly as the edge worker
calls it (state carried between posts, delivery assumed), in timestamp order.
"""
import argparse
import glob
import json
import os
import sys
from collections import Counter
from datetime import datetime


def load_history(directory, channels):
    posts = []
    for path in sorted(glob.glob(os.path.join(directory, "*.jsonl"))):
        channel = os.path.basename(path).split(".")[0]
        if channels and channel not in channels:
            continue
        with open(path) as fh:
            for line in fh:
                row = json.loads(line)
                if not row.get("ts"):
                    continue
                row["channel"] = channel
                posts.append(row)
    unique = {(p["channel"], p["id"]): p for p in posts}
    return sorted(unique.values(), key=lambda p: (datetime.fromisoformat(p["ts"]), p["channel"], p["id"]))


def run(src, posts):
    sys.path[:0] = [os.path.join(src, "vendor"), src]
    from app.brain import process_request
    from app.danger_service import DangerService

    danger = DangerService()
    state = {}
    out = []
    for post in posts:
        reply = process_request(danger, {
            "state": state,
            "post": {"channel": post["channel"], "text": post["text"], "ts": post["ts"]},
            "now": post["ts"],
            "devices": [],
            "assume_delivered": True,
        })
        state = reply["state"]
        r = reply["result"]
        out.append({
            "channel": post["channel"], "id": post["id"], "ts": post["ts"],
            "text": post["text"], "outcome": r["outcome"], "label": r.get("label", ""),
            "type": r.get("type"), "severity": r.get("severity"),
            "suppressed": bool(r.get("suppressed")), "all_clear": r.get("all_clear"),
            "pushed": "commit" in r,
        })
    return out


def verdict(d):
    """Collapse a decision into nothing / warning / siren / clear."""
    if d["outcome"] == "alert":
        return "siren" if d["severity"] == "inbound" else "warning"
    if d["outcome"] == "safety" and d["all_clear"] == "due":
        return "clear"
    return "nothing"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--history", required=True)
    ap.add_argument("--pushes")
    ap.add_argument("--out")
    ap.add_argument("--since")
    ap.add_argument("--channels")
    args = ap.parse_args()
    channels = set(args.channels.split(",")) if args.channels else None
    posts = load_history(args.history, channels)
    if args.since:
        since = datetime.fromisoformat(args.since)
        posts = [p for p in posts if datetime.fromisoformat(p["ts"]) >= since]
    decisions = run(args.src, posts)
    for d in decisions:
        d["verdict"] = verdict(d)
    print(f"{len(decisions)} posts", file=sys.stderr)
    print(Counter((d["channel"], d["outcome"], d["label"]) for d in decisions).most_common(), file=sys.stderr)
    if args.out:
        with open(args.out, "w") as fh:
            for d in decisions:
                fh.write(json.dumps(d, ensure_ascii=False) + "\n")
    if args.pushes:
        pushes = json.load(open(args.pushes))
        by_key = {}
        for p in pushes:
            by_key[(p["channel"], datetime.fromisoformat(p["ts"]).timestamp())] = p
        seen = set()
        diffs = 0
        for d in decisions:
            key = (d["channel"], datetime.fromisoformat(d["ts"]).timestamp())
            p = by_key.get(key)
            mine = None
            if d["outcome"] == "alert":
                mine = (d["type"], d["severity"], d["pushed"])
            elif d["verdict"] == "clear":
                mine = ("all_clear", "clear", True)
            if p is not None:
                seen.add(key)
            theirs = (p["type"], p["severity"], p["pushed"]) if p else None
            if mine != theirs:
                diffs += 1
                print(f"DIFF {d['channel']} #{d['id']} {d['ts']} db_id={p['id'] if p else None} "
                      f"db={theirs} replay={mine} :: {d['text'][:140]!r}")
        missing = [p for k, p in by_key.items() if k not in seen and (not channels or p["channel"] in channels)]
        print(f"{diffs} diffs; {len(missing)} db rows without a history post", file=sys.stderr)
        for p in missing[:40]:
            print(f"GONE db_id={p['id']} {p['channel']} {p['ts']} {p['type']}/{p['severity']} :: {p['text'][:120]!r}")


if __name__ == "__main__":
    main()
