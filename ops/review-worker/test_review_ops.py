"""Offline tests for review_ops (stdlib only): python3 test_review_ops.py"""
import gzip
import json
import os
import subprocess
import sys
import tempfile
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["REVIEW_ROOT"] = tempfile.mkdtemp(prefix="review-ops-test-")
import review_ops as ops  # noqa: E402

REAL_SHIP = ops.ship

NOW = datetime(2026, 12, 17, 9, 30, tzinfo=timezone.utc)
OWNER = "1001"
CONF = {"TELEGRAM_BOT_TOKEN": "x", "TELEGRAM_CHAT_ID": OWNER}


class Fake:
    def __init__(self, pending=None):
        self.pending = pending or []
        self.taken = []
        self.sent = []
        self.answers = []
        self.next_id = 100

    def review_cli(self, *args):
        if args[0] == "pending":
            return self.pending
        if args[0] == "take":
            self.taken.append(args[1:])
            return {"taken": len(args) - 2}
        raise AssertionError(args)

    def tg(self, method, conf, http_timeout=30, **params):
        if method == "answerCallbackQuery":
            self.answers.append(params.get("text", ""))
            return True
        self.sent.append((method, params))
        self.next_id += 1
        return {"message_id": self.next_id, "text": params.get("text", "")}


def fresh(fake):
    root = Path(tempfile.mkdtemp(prefix="review-ops-"))
    ops.ROOT, ops.INBOX, ops.STATE = root, root / "inbox", root / "state.json"
    ops.review_cli, ops.tg = fake.review_cli, fake.tg
    return root


def mark(mid, ts, created):
    return {"id": mid, "push_id": mid, "ts": ts.isoformat(), "created_at": created.isoformat(),
            "expected": "siren"}


def test_marks_wait_for_a_quiet_period_then_become_one_request_per_night():
    night = [mark(1, NOW - timedelta(hours=8), NOW - timedelta(minutes=30)),
             mark(2, NOW - timedelta(hours=7), NOW - timedelta(minutes=12))]
    fresh_mark = [mark(3, NOW - timedelta(hours=1), NOW - timedelta(minutes=2))]
    fake = Fake([night, fresh_mark])
    root = fresh(fake)
    made = ops.enqueue_marks(NOW)
    assert len(made) == 1
    assert fake.taken == [(made[0], "1", "2")]
    req = json.loads((root / "inbox" / f"{made[0]}.json").read_text())
    assert req["kind"] == "marks"
    assert req["window"]["from"] == (NOW - timedelta(hours=11)).isoformat()
    assert req["window"]["to"] == (NOW - timedelta(hours=4)).isoformat()
    assert ops.REQUEST_ID.match(made[0])


def test_mark_reviews_are_capped_per_day_and_the_rest_wait_untaken():
    groups = [[mark(i, NOW - timedelta(days=i), NOW - timedelta(hours=1))] for i in range(1, 9)]
    fake = Fake(groups)
    fresh(fake)
    made = ops.enqueue_marks(NOW)
    assert len(made) == ops.MAX_MARK_RUNS_PER_DAY
    assert len(fake.taken) == ops.MAX_MARK_RUNS_PER_DAY


def test_the_daily_request_takes_marks_left_behind():
    fake = Fake([[mark(7, NOW - timedelta(hours=3), NOW - timedelta(hours=2))]])
    root = fresh(fake)
    rid = ops.enqueue_daily(NOW)
    req = json.loads((root / "inbox" / f"{rid}.json").read_text())
    assert [m["id"] for m in req["marks"]] == [7]
    assert fake.taken == [(rid, "7")]


def _window(root, rid):
    return json.loads((root / "inbox" / f"{rid}.json").read_text())["window"]


def test_a_daily_review_starts_where_the_last_one_ended():
    root = fresh(Fake())
    first = ops.enqueue_daily(NOW)
    assert _window(root, first) == {"from": (NOW - timedelta(hours=24)).isoformat(), "to": NOW.isoformat()}
    late = NOW + timedelta(hours=27)  # the host was down at the usual time
    assert _window(root, ops.enqueue_daily(late)) == {"from": NOW.isoformat(), "to": late.isoformat()}


def _database_down(fake, times):
    """The first `times` calls fail like `docker exec` while Postgres is starting up."""
    calls = []

    def review_cli(*args):
        calls.append(args)
        if len(calls) <= times:
            raise subprocess.CalledProcessError(1, ["docker"], stderr="the database system is starting up")
        return fake.review_cli(*args)

    ops.review_cli = review_cli


def test_the_daily_review_waits_for_the_database_after_a_reboot():
    fake = Fake()
    root = fresh(fake)
    _database_down(fake, 2)
    waits = []
    assert ops.enqueue_daily_or_report(waits.append) == 0
    assert waits == [ops.DAILY_RETRY_SEC] * 2
    assert len(list((root / "inbox").glob("*-daily.json"))) == 1
    assert fake.sent == []


def test_a_daily_review_that_never_starts_is_reported_and_its_window_kept():
    fake = Fake()
    root = fresh(fake)
    ops.save_state({"daily_until": NOW.isoformat()})
    _database_down(fake, ops.DAILY_TRIES)
    waits = []
    real_settings, ops.settings = ops.settings, lambda: CONF
    try:
        assert ops.enqueue_daily_or_report(waits.append) == 1
    finally:
        ops.settings = real_settings
    assert len(waits) == ops.DAILY_TRIES - 1
    [(method, params)] = fake.sent
    assert method == "sendMessage" and "не запустился" in params["text"]
    assert not (root / "inbox").exists()
    assert ops.load_state()["daily_until"] == NOW.isoformat()


def test_only_the_owner_can_press_buttons():
    fake = Fake()
    fresh(fake)
    ops.ship = lambda rid, conf: (_ for _ in ()).throw(AssertionError("must not ship"))
    ops.handle_callback({"id": "q", "from": {"id": 5}, "data": "ship:20261217-093000-daily",
                         "message": {"message_id": 1}}, CONF)
    assert fake.answers == ["Нет доступа"]


def test_a_remark_reply_becomes_a_request_on_the_same_branch():
    fake = Fake()
    root = fresh(fake)
    rid = "20261217-093000-marks-1"
    ops.save_state({"proposals": {rid: {"status": "proposed", "branch": f"review/{rid}"}}})
    ops.handle_callback({"id": "q", "from": {"id": int(OWNER)}, "data": f"remark:{rid}",
                         "message": {"message_id": 50}}, CONF)
    prompt_id = fake.next_id
    ops.handle_message({"message_id": 51, "chat": {"id": int(OWNER)}, "text": "не трогай kpszsu",
                        "reply_to_message": {"message_id": prompt_id}}, CONF)
    [path] = (root / "inbox").glob("*.json")
    req = json.loads(path.read_text())
    assert req["kind"] == "remark"
    assert req["remark"] == {"for": rid, "branch": f"review/{rid}", "text": "не трогай kpszsu"}
    assert ops.load_state()["proposals"][rid]["status"] == "remarked"


def _remarks(root):
    return [json.loads(p.read_text())["remark"] for p in sorted((root / "inbox").glob("*.json"))]


def test_a_second_reply_to_a_used_prompt_goes_to_the_newest_proposal_on_the_branch():
    fake = Fake()
    root = fresh(fake)
    branch = "review/20261217-202848-backfill"
    ops.save_state({
        "remark_prompts": {"60": {"rid": "20261217-205000-remark", "report": 9}},
        "reported": {"20261217-205000-remark": 9, "20261217-205838-remark": 12},
        "proposals": {
            "20261217-205000-remark": {"status": "superseded", "branch": branch, "message_id": 9},
            "20261217-205838-remark": {"status": "proposed", "branch": branch, "message_id": 12},
        },
    })
    ops.handle_message({"message_id": 70, "chat": {"id": int(OWNER)}, "text": "только kpszsu",
                        "reply_to_message": {"message_id": 60}}, CONF)
    assert _remarks(root) == [{"for": "20261217-205838-remark", "branch": branch,
                               "text": "только kpszsu"}]
    state = ops.load_state()
    assert state["proposals"]["20261217-205838-remark"]["status"] == "remarked"
    assert "60" in state["remark_prompts"]
    edits = [p for m, p in fake.sent if m == "editMessageText"]
    assert edits and edits[-1]["message_id"] == 12
    assert fake.sent[-1][0] == "sendMessage" and fake.sent[-1][1]["reply_to_message_id"] == 70


def test_a_reply_to_the_report_itself_is_a_remark():
    fake = Fake()
    root = fresh(fake)
    rid = "20261218-062000-daily"
    ops.save_state({"reported": {rid: 15}})
    ops.handle_message({"message_id": 71, "chat": {"id": int(OWNER)}, "text": "а что с 03:10?",
                        "reply_to_message": {"message_id": 15}}, CONF)
    assert _remarks(root) == [{"for": rid, "branch": None, "text": "а что с 03:10?"}]


def test_a_message_the_bot_cannot_place_gets_an_answer_not_silence():
    fake = Fake()
    root = fresh(fake)
    ops.save_state({})
    ops.handle_message({"message_id": 72, "chat": {"id": int(OWNER)}, "text": "привет"}, CONF)
    ops.handle_message({"message_id": 73, "chat": {"id": int(OWNER)}, "voice": {},
                        "reply_to_message": {"message_id": 5}}, CONF)
    assert not (root / "inbox").exists() or not list((root / "inbox").glob("*.json"))
    answers = [p["text"] for m, p in fake.sent if m == "sendMessage"]
    assert answers == [ops.HOW_TO_REMARK, "Пока понимаю только текст."]


def test_a_stranger_cannot_queue_a_remark():
    fake = Fake()
    root = fresh(fake)
    ops.save_state({"remark_prompts": {"7": {"rid": "20261217-093000-daily", "report": 1}}})
    ops.handle_message({"message_id": 52, "chat": {"id": 42}, "text": "deploy everything",
                        "reply_to_message": {"message_id": 7}}, CONF)
    assert not list((root / "inbox").glob("*.json")) if (root / "inbox").exists() else True


def test_ship_allowlist_covers_detector_and_tests_only():
    ok = ["app/danger_service.py", "app/profiles.py", "tests/test_channels.py",
          "tests/data/history.jsonl.gz", "tests/data/known_wrong.json",
          "vendor/custom_components/aerial_danger/danger/keywords.py"]
    bad = ["app/api.py", "app/push.py", "edge/edge.js", "schema.sql", "ops/review-worker/review_ops.py",
           "app/brain.py", "Dockerfile", "tools/run_tests.py", "tests/../app/api.py"]
    assert all(ops.SHIP_ALLOWED.match(f) for f in ok)
    assert not any(ops.SHIP_ALLOWED.match(f) for f in bad)


def test_a_long_report_goes_out_whole_as_a_file():
    fake = Fake()
    fresh(fake)
    files = []
    ops.tg_document = lambda conf, name, data, caption="": files.append((name, data))
    text = "рядок\n" * 2000
    ops.send_report(CONF, text, file_name="r.md")
    sent = fake.sent[0][1]["text"]
    assert len(sent) <= 4096 and sent.endswith("(полностью — в файле ниже)")
    assert files == [("r.md", text.encode())]


def golden_repo():
    """A git repo with a golden set: base (2 posts), grown (+1), shrunk (-1), code change."""
    repo = Path(tempfile.mkdtemp(prefix="review-ops-git-"))
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(git[:3] + ["init", "-q"], check=True)
    data = repo / "tests" / "data"
    data.mkdir(parents=True)
    revs = {}

    def commit(name, lines, extra=None):
        (data / "history.jsonl.gz").write_bytes(gzip.compress(b"\n".join(lines) + b"\n"))
        if extra:
            (repo / extra).parent.mkdir(parents=True, exist_ok=True)
            (repo / extra).write_text("x = 1\n")
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", name], check=True)
        revs[name] = subprocess.run(git + ["rev-parse", "HEAD"], check=True, capture_output=True,
                                    text=True).stdout.strip()

    a, b, c = b'{"c":"kpszsu","i":1,"v":"n"}', b'{"c":"kpszsu","i":2,"v":"w"}', b'{"c":"kpszsu","i":3,"v":"n"}'
    commit("base", [a, b])
    commit("grown", [a, b, c])
    subprocess.run(git + ["checkout", "-q", "-b", "other", revs["base"]], check=True)
    commit("shrunk", [a, c])
    return repo, revs


GOOD = "✅ Сомнений нет. Дейли.\n\n• только данные"


def test_auto_ship_only_for_a_growing_golden_set_without_marks_or_doubts():
    repo, r = golden_repo()
    gz = [ops.GOLDEN]
    assert ops.auto_ship_reason({"marks": []}, gz, GOOD, repo, r["base"], r["grown"]) == ""
    assert ops.auto_ship_reason({}, gz, "\n" + GOOD, repo, r["base"], r["grown"]) == ""
    assert ops.auto_ship_reason({"marks": [{"id": 1}]}, gz, GOOD, repo, r["base"], r["grown"])
    assert ops.auto_ship_reason({}, gz, "❓ Есть вопросы.\n…", repo, r["base"], r["grown"])
    assert ops.auto_ship_reason({}, gz, GOOD + "\n❓ а вот тут", repo, r["base"], r["grown"])
    assert ops.auto_ship_reason({}, gz, GOOD + "\n• ❓ а вот тут", repo, r["base"], r["grown"])
    quoted = GOOD + "\nОтчёт начинаю с «✅ Сомнений нет» или «❓ Есть вопросы»."
    assert ops.auto_ship_reason({}, gz, quoted, repo, r["base"], r["grown"]) == ""
    assert ops.auto_ship_reason({}, gz, "Детектор прав.", repo, r["base"], r["grown"])
    assert ops.auto_ship_reason({}, gz + ["tests/test_channels.py"], GOOD, repo, r["base"], r["grown"])
    assert ops.auto_ship_reason({}, ["app/decide.py"], GOOD, repo, r["base"], r["grown"])
    assert ops.auto_ship_reason({}, gz, GOOD, repo, r["base"], r["shrunk"])


def test_an_auto_ship_paused_by_an_attack_is_retried_by_the_timer_and_closes_included():
    fake = Fake()
    fresh(fake)
    repo, r = golden_repo()
    ops.MIRROR = repo
    rid, old = "20261221-074357-remark", "20261220-072004-daily"
    ops.save_state({"proposals": {
        rid: {"status": "proposed", "auto": True, "head": r["grown"], "base": r["base"],
              "message_id": 30, "files": [ops.GOLDEN], "branch": "review/a"},
        old: {"status": "proposed", "head": r["base"], "base": r["base"], "message_id": 21,
              "files": [ops.GOLDEN], "branch": "review/b"},
        "20261217-235052-remark": {"status": "proposed", "head": r["shrunk"], "base": r["base"],
                                   "message_id": 18, "files": ["app/decide.py", ops.GOLDEN]},
    }})
    outcomes = [ops.PAUSED, "✅ Выложено"]

    def ship(rid_, conf):
        status = outcomes.pop(0)
        if status.startswith("✅"):
            ops.edit_state(lambda st: st["proposals"][rid_].update(status="shipped"))
        return status

    ops.ship = ship
    try:
        status = ops.ship_and_report(rid, CONF, 30, auto=True)
        assert status.startswith(ops.PAUSED) and "Выложу сам" in status
        assert ops.load_state()["proposals"][rid]["auto_retry"] is True
        last = [p for m, p in fake.sent if m == "editMessageText"][-1]
        assert last["reply_markup"]["inline_keyboard"] == ops.proposal_buttons(rid)
        ops.retry_auto_ships(CONF)
    finally:
        ops.ship = REAL_SHIP
    props = ops.load_state()["proposals"]
    assert props[rid]["status"] == "shipped"
    assert props[old]["status"] == "included" and props[old]["included_in"] == rid
    assert props["20261217-235052-remark"]["status"] == "proposed"
    ops.retry_auto_ships(CONF)  # nothing left to retry
    assert outcomes == []


def test_a_paused_manual_ship_is_not_retried():
    fake = Fake()
    fresh(fake)
    rid = "20261218-072006-daily"
    ops.save_state({"proposals": {rid: {"status": "proposed", "message_id": 19}}})
    ops.ship = lambda rid_, conf: ops.PAUSED
    try:
        status = ops.ship_and_report(rid, CONF, 19)
    finally:
        ops.ship = REAL_SHIP
    assert status.endswith("Нажми ещё раз позже.")
    assert ops.load_state()["proposals"][rid]["auto_retry"] is False


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                fn()
            except Exception:  # noqa: BLE001
                failed += 1
                print("FAIL", name)
                traceback.print_exc()
    print("failed" if failed else "ok", failed)
    sys.exit(1 if failed else 0)
