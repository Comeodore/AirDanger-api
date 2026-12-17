"""Every post of the tracked channels since 2026-08-01, replayed through the brain in
order, must get the verdict it should have (tests/data/history.jsonl.gz, field "v":
n nothing, w warning, s siren, c all clear).

Posts the detector still gets wrong are listed in tests/data/known_wrong.json with the
verdict it gives today. The test fails on any other difference, including a listed post
that is now right: take it off the list in the same commit as the fix.
"""
import gzip
import json
from pathlib import Path

from app.brain import process_request
from app.danger_service import DangerService

DATA = Path(__file__).resolve().parent / "data"


def verdict(result: dict) -> str:
    if result["outcome"] == "alert":
        return "s" if result["severity"] == "inbound" else "w"
    if result["outcome"] == "safety" and result.get("all_clear") == "due":
        return "c"
    return "n"


def golden() -> list[dict]:
    with gzip.open(DATA / "history.jsonl.gz", "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


def known_wrong() -> dict[tuple[str, int], dict]:
    rows = json.loads((DATA / "known_wrong.json").read_text())
    return {(r["c"], r["i"]): r for r in rows}


def replay(posts: list[dict]) -> dict[tuple[str, int], str]:
    danger, state, got = DangerService(), {}, {}
    for post in posts:
        reply = process_request(danger, {
            "state": state,
            "post": {"channel": post["c"], "text": post["x"], "ts": post["t"]},
            "now": post["t"], "devices": [], "assume_delivered": True,
        })
        state = reply["state"]
        got[(post["c"], post["i"])] = verdict(reply["result"])
    return got


def test_history_verdicts():
    posts = golden()
    known = known_wrong()
    got = replay(posts)
    problems = []
    for post in posts:
        key = (post["c"], post["i"])
        listed = known.get(key)
        expected = listed["got"] if listed else post["v"]
        if got[key] != expected:
            what = (f"listed as known wrong ({listed['got']}), now {got[key]}"
                    if listed else f"should be {post['v']}, got {got[key]}")
            problems.append(f"{post['c']}#{post['i']} {post['t'][:16]} {what}: "
                            f"{' / '.join(post['x'].splitlines())[:100]}")
    assert not problems, f"{len(problems)} history verdicts changed:\n" + "\n".join(problems)


def test_known_wrong_list_matches_the_golden_set():
    posts = {(p["c"], p["i"]): p for p in golden()}
    for key, row in known_wrong().items():
        assert key in posts, f"{key} is not in the golden set"
        assert row["want"] == posts[key]["v"], f"{key}: want differs from the golden verdict"
        assert row["got"] != row["want"], f"{key}: listed but got == want"
