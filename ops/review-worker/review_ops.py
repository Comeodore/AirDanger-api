#!/usr/bin/env python3
"""AirDanger review worker, root side (minipc, Python 3.10 stdlib only).

    review_ops.py enqueue-marks      marks waiting >= QUIET_MIN become one request per night
    review_ops.py enqueue-daily      everything since the last daily review becomes a "daily" request
    review_ops.py dispatch           one fresh Claude Code session per inbox request
    review_ops.py bot                Telegram long-poll: Выложить / Замечание / Закрыть / Откатить
    review_ops.py autoship <id>      ship a pending proposal now if it passes the auto-ship rule
    review_ops.py agent <cmd> ...    the only commands the agent user may run (via sudo):
        db pending|marks <id>|feed <from> <to>|set <push id> <verdict> [note]
        test [modules...]            the repo's tests in the API image, offline
        py <script>                  a Python script against the checkout, in the image, offline
        propose <id>                 publish branch review/<id> and send the summary with buttons
        note <id>                    send the summary only (nothing to deploy)

Nothing here lets the agent deploy code. A detector change ships only when the owner presses
"Выложить" under a proposal (ship), from the Telegram chat in bot.env/TELEGRAM_CHAT_ID.
The one exception (owner, 2026-12-21): a proposal that only adds posts to the golden set,
comes from a request without "wrong" marks and whose summary starts with ✅ (no doubts)
and has no line starting with ❓
ships on propose by itself (auto_ship_reason). It never changes what runs in Cloudflare.
"""
from __future__ import annotations

import base64
import email.parser
import email.policy
import fcntl
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(os.environ.get("REVIEW_ROOT", "/root/airdanger-review"))
INBOX = ROOT / "inbox"
STATE = ROOT / "state.json"
MIRROR = ROOT / "repo"                       # root's clone; the only one that pushes
AGENT = "adreview"
AGENT_HOME = Path("/home") / AGENT
CHECKOUT = AGENT_HOME / "airdanger-api"      # the agent's clone, prepared by dispatch
OUT = AGENT_HOME / "out"                     # the agent's summaries: out/<id>.md
LIVE_COPY = Path("/root/airdanger-api")      # deployed copy, must equal main
CONTAINER = "airdanger-api"
IMAGE = "airdanger-api:latest"
BRAIN = "airdanger-brain"
REQUEST_ID = re.compile(r"^[0-9]{8}-[0-9]{6}-[a-z0-9-]{1,40}$")
QUIET_MIN = 10            # wait this long after the last mark: the owner may mark several rows
WINDOW_PAD = timedelta(hours=3)
MAX_MARK_RUNS_PER_DAY = 6
SESSION_TIMEOUT = "60m"
DAILY_TRIES, DAILY_RETRY_SEC = 20, 30   # ~10 min for the API and its database to come up
NO_SHIP_AFTER_ALERT = timedelta(minutes=60)
# What a reviewed fix may touch. Anything else (API, push, edge, schema) is not a
# detection fix and goes through the owner by hand.
SHIP_ALLOWED = re.compile(
    r"^(app/(danger_service|decide|geo|profiles|state)\.py"
    r"|vendor/custom_components/aerial_danger/danger/[a-z_]+\.py"
    r"|tests/test_[a-z_]+\.py|tests/data/(history\.jsonl\.gz|known_wrong\.json))$"
)
KYIV = "Europe/Kyiv"
GOLDEN = "tests/data/history.jsonl.gz"
NO_DOUBT, DOUBT = "✅", "❓"       # first line of the agent's summary
PAUSED = "⏸ За последний час была сработка детектора — во время атаки не выкладываю."


# --- small helpers ------------------------------------------------------------

def log(*parts) -> None:
    print(time.strftime("%H:%M:%S"), *parts, flush=True)


def env_file(path: Path) -> dict:
    out = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                out[key.strip()] = value.strip().strip('"')
    return out


def settings() -> dict:
    conf = env_file(ROOT / "bot.env")
    conf.setdefault("TELEGRAM_CHAT_ID", env_file(Path("/opt/monitoring/.env")).get("TELEGRAM_CHAT_ID", ""))
    conf.update(env_file(ROOT / "cloudflare.env"))
    return conf


def run(cmd: list[str], check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=check, text=True, capture_output=True, **kwargs)


def load_state() -> dict:
    return json.loads(STATE.read_text()) if STATE.is_file() else {}


def save_state(state: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    os.replace(tmp, STATE)


def edit_state(change) -> object:
    """Read-modify-write of state.json under a lock: the bot, the dispatcher and the
    agent's wrappers all write it."""
    with Lock("state"):
        state = load_state()
        result = change(state)
        save_state(state)
        return result


class Lock:
    """One ship/rollback/dispatch-state change at a time."""

    def __init__(self, name: str) -> None:
        self.path = ROOT / f".{name}.lock"

    def __enter__(self):
        self.fh = open(self.path, "w")
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


def scratch() -> Path:
    """Temp trees for docker -v must live outside the service's PrivateTmp: the Docker
    daemon sees the host's /tmp, not ours."""
    path = ROOT / "tmp"
    path.mkdir(parents=True, exist_ok=True)
    return path


def new_request_id(kind: str, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return f"{now:%Y%m%d-%H%M%S}-{kind}"


def write_request(req: dict) -> None:
    INBOX.mkdir(parents=True, exist_ok=True)
    path = INBOX / f"{req['id']}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(req, ensure_ascii=False, indent=1))
    os.replace(tmp, path)  # the path unit only ever sees complete *.json files


def review_cli(*args: str) -> object:
    """python -m app.review inside the API container (it has DATABASE_URL)."""
    out = run(["docker", "exec", CONTAINER, "python", "-m", "app.review", *args]).stdout
    return json.loads(out)


# --- Telegram -----------------------------------------------------------------

def tg(method: str, conf: dict, http_timeout: float = 30, **params) -> object:
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{conf['TELEGRAM_BOT_TOKEN']}/{method}",
        data=json.dumps(params).encode(), headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=http_timeout) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as e:
        body = json.load(e)
    if not body.get("ok"):
        raise RuntimeError(f"Telegram {method}: {body.get('description')}")
    return body["result"]


def tg_document(conf: dict, name: str, data: bytes, caption: str = "") -> None:
    boundary = uuid.uuid4().hex
    parts = []
    for key, value in (("chat_id", conf["TELEGRAM_CHAT_ID"]), ("caption", caption)):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
                 f"Content-Type: text/markdown\r\n\r\n".encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{conf['TELEGRAM_BOT_TOKEN']}/sendDocument",
        data=b"".join(parts), headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    urllib.request.urlopen(req, timeout=60).read()


TG_LIMIT = 3800


def send_report(conf: dict, text: str, buttons: list[list[dict]] | None = None,
                quiet: bool = False, file_name: str = "") -> dict:
    """The summary as a message; when it is too long, the message is its head and the
    whole text follows as a file, so nothing is cut."""
    head = text if len(text) <= TG_LIMIT else text[:TG_LIMIT].rsplit("\n", 1)[0] + "\n…(полностью — в файле ниже)"
    msg = tg("sendMessage", conf, chat_id=conf["TELEGRAM_CHAT_ID"], text=head,
             disable_notification=quiet, link_preview_options={"is_disabled": True},
             reply_markup={"inline_keyboard": buttons or []})
    if head != text:
        tg_document(conf, file_name or "review.md", text.encode())
    edit_state(lambda st: st.setdefault("texts", {}).__setitem__(str(msg["message_id"]), head))
    return msg


def set_status(conf: dict, msg_id: int, status: str, buttons: list[list[dict]] | None = None) -> None:
    """Appends a status line to a report message and replaces its buttons."""
    base = load_state().get("texts", {}).get(str(msg_id), "")
    text = (base + "\n\n" + status) if base else status
    try:
        tg("editMessageText", conf, chat_id=conf["TELEGRAM_CHAT_ID"], message_id=msg_id,
           text=text[:4096], link_preview_options={"is_disabled": True},
           reply_markup={"inline_keyboard": buttons or []})
    except RuntimeError as e:
        if "not modified" not in str(e):
            raise
    edit_state(lambda st: st.setdefault("texts", {}).__setitem__(str(msg_id), text[:4096]))


def proposal_buttons(rid: str) -> list[list[dict]]:
    return [[{"text": "✅ Выложить", "callback_data": f"ship:{rid}"},
             {"text": "✍️ Замечание", "callback_data": f"remark:{rid}"}],
            [{"text": "✖️ Закрыть без выкладки", "callback_data": f"close:{rid}"}]]


# --- requests -----------------------------------------------------------------

def parse_ts(raw: str) -> datetime:
    return datetime.fromisoformat(raw)


def enqueue_marks(now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    groups = review_cli("pending")
    day = now.strftime("%Y-%m-%d")
    made = []
    for group in groups:
        newest = max(parse_ts(m["created_at"]) for m in group)
        if now - newest < timedelta(minutes=QUIET_MIN):
            continue
        rid = new_request_id(f"marks-{group[0]['id']}", now)

        def count_run(state):
            runs = state.setdefault("mark_runs", {})
            for old in [d for d in runs if d < (now - timedelta(days=7)).strftime("%Y-%m-%d")]:
                del runs[old]
            if runs.get(day, 0) >= MAX_MARK_RUNS_PER_DAY:
                return False
            runs[day] = runs.get(day, 0) + 1
            return True

        if not edit_state(count_run):
            log("daily limit of mark reviews reached; the rest wait for the daily review")
            break
        review_cli("take", rid, *(str(m["id"]) for m in group))
        start = min(parse_ts(m["ts"]) for m in group) - WINDOW_PAD
        end = max(parse_ts(m["ts"]) for m in group) + WINDOW_PAD
        write_request({"id": rid, "kind": "marks", "created_at": now.isoformat(),
                       "window": {"from": start.isoformat(), "to": end.isoformat()},
                       "marks": group})
        made.append(rid)
    return made


def enqueue_daily(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    rid = new_request_id("daily", now)
    # From the end of the last daily window, so a late or missed run leaves no gap.
    last = load_state().get("daily_until")
    start = parse_ts(last) if last else now - timedelta(hours=24)
    marks = [m for g in review_cli("pending") for m in g]  # left behind by the daily limit
    if marks:
        review_cli("take", rid, *(str(m["id"]) for m in marks))
    write_request({"id": rid, "kind": "daily", "created_at": now.isoformat(),
                   "window": {"from": start.isoformat(), "to": now.isoformat()},
                   "marks": marks})
    edit_state(lambda st: st.__setitem__("daily_until", now.isoformat()))
    return rid


def enqueue_daily_or_report(sleep=time.sleep) -> int:
    """After a power cut the timer catches up seconds after boot, before the database
    accepts connections: wait for it, and tell the owner if it never comes."""
    for left in reversed(range(DAILY_TRIES)):
        try:
            log("queued", enqueue_daily())
            return 0
        except Exception as e:  # noqa: BLE001 — whatever it is, a silent miss is worse
            log("enqueue-daily failed:", repr(e), (getattr(e, "stderr", "") or "")[-500:])
            if left:
                sleep(DAILY_RETRY_SEC)
    send_report(settings(), "⚠️ AirDanger: ежедневный разбор не запустился, API или база не отвечают. "
                            "Период не потеряется: его возьмёт следующий запуск.\n"
                            "Запустить раньше, на minipc: systemctl start airdanger-review-daily")
    return 1


def prepare_checkout(branch: str | None) -> str:
    """Fresh agent checkout of origin/main (or of an earlier review branch for a remark);
    returns the base commit. The agent never holds GitHub credentials."""
    git = ["git", "-c", "safe.directory=*", "-C", str(MIRROR)]
    run(git + ["fetch", "-q", "--prune", "origin"])
    base = run(git + ["rev-parse", "origin/main"]).stdout.strip()
    if CHECKOUT.exists():
        leftovers = run(["git", "-c", "safe.directory=*", "-C", str(CHECKOUT), "status", "--porcelain"], check=False).stdout
        if leftovers.strip():
            log("agent checkout had uncommitted leftovers, discarded")
        shutil.rmtree(CHECKOUT)
    run(["git", "-c", "safe.directory=*", "clone", "-q", "--no-hardlinks", str(MIRROR), str(CHECKOUT)])
    work = ["git", "-c", "safe.directory=*", "-C", str(CHECKOUT)]
    run(work + ["remote", "remove", "origin"])
    run(work + ["fetch", "-q", str(MIRROR), f"+refs/remotes/origin/*:refs/remotes/origin/*"])
    run(work + ["checkout", "-q", "-B", "main", base])
    if branch:
        run(work + ["checkout", "-q", "-B", branch, f"origin/{branch}"])
    run(["chown", "-R", f"{AGENT}:{AGENT}", str(CHECKOUT)])
    return base


def dispatch() -> None:
    conf = settings()
    taken, done = INBOX / "taken", INBOX / "done"
    taken.mkdir(parents=True, exist_ok=True)
    done.mkdir(parents=True, exist_ok=True)
    for path in sorted(INBOX.glob("*.json")):
        rid = path.stem
        if not REQUEST_ID.match(rid):
            path.rename(path.with_suffix(".bad"))
            continue
        os.replace(path, taken / path.name)
        req = json.loads((taken / path.name).read_text())
        if req["kind"] == "daily" and not req["marks"] and not review_cli(
            "feed", req["window"]["from"], req["window"]["to"]
        ):
            send_report(conf, "🌙 AirDanger: за сутки детектор ничего не выдал и отметок нет, "
                              "разбор не запускал.", quiet=True)
            os.replace(taken / path.name, done / path.name)
            continue
        branch = (req.get("remark") or {}).get("branch")
        req["base"] = prepare_checkout(branch)
        (taken / path.name).write_text(json.dumps(req, ensure_ascii=False, indent=1))
        req_dir = AGENT_HOME / "requests"
        req_dir.mkdir(exist_ok=True)
        (req_dir / f"{rid}.json").write_text(json.dumps(req, ensure_ascii=False, indent=1))
        OUT.mkdir(exist_ok=True)
        for p in (req_dir, OUT, AGENT_HOME / "runs"):
            p.mkdir(exist_ok=True)
            run(["chown", "-R", f"{AGENT}:{AGENT}", str(p)])
        log(f"{rid}: starting a Claude Code session")
        # Root writes every request; a long backfill may carry its own limit.
        limit = req.get("timeout", SESSION_TIMEOUT)
        if not re.match(r"^[1-9][0-9]{0,2}m$", limit):
            limit = SESSION_TIMEOUT
        rc = subprocess.run(["runuser", "-u", AGENT, "--", "timeout", "--kill-after=1m", limit,
                             "/usr/local/lib/airdanger-review/run-request", rid]).returncode
        log(f"{rid}: session ended (exit {rc})")
        if rid not in load_state().get("reported", {}):
            tail = ""
            run_log = AGENT_HOME / "runs" / f"{rid}.jsonl"
            if run_log.is_file():
                tail = "\n".join(run_log.read_text(errors="replace").splitlines()[-5:])
            if re.search(r"please run /login|oauth token|authentication_error|not logged in", tail, re.I):
                msg = "🔑 Агент разбора не залогинен (токен истёк). На minipc: airdanger-review-login"
            else:
                msg = f"⚠️ Агент не завершил разбор {rid} (exit {rc}). Лог: {run_log}"
            send_report(conf, msg)
        os.replace(taken / path.name, done / path.name)


# --- what the agent may run ---------------------------------------------------

def agent_db(args: list[str]) -> None:
    allowed = {"pending": 0, "marks": 1, "feed": 2}
    if args and args[0] == "set" and len(args) in (3, 4):
        print(json.dumps(review_cli(*args), ensure_ascii=False, indent=1))
        return
    if not args or allowed.get(args[0]) != len(args) - 1:
        raise SystemExit("usage: db pending | marks <id> | feed <from> <to> | set <push id> <verdict> [note]")
    print(json.dumps(review_cli(*args), ensure_ascii=False, indent=1))


def in_image(tree: Path, cmd: list[str], network: bool = False) -> subprocess.CompletedProcess:
    return run(["docker", "run", "--rm", *([] if network else ["--network", "none"]),
                "-e", "LOG_LEVEL=CRITICAL", "--memory", "2g", "-v", f"{tree}:/src:ro", "-w", "/src",
                IMAGE, *cmd], check=False)


def agent_test(modules: list[str]) -> int:
    if any(not re.match(r"^test_[a-z_]+$", m) for m in modules):
        raise SystemExit("modules look like test_name")
    with tempfile.TemporaryDirectory(dir=scratch(), prefix="adreview-test-") as tmp:
        tree = Path(tmp) / "src"
        export(CHECKOUT, "HEAD", tree, include_worktree=True)
        result = in_image(tree, ["python", "tools/run_tests.py", *modules])
    print(result.stdout[-20000:], result.stderr[-5000:], sep="\n")
    return result.returncode


def agent_py(script: str) -> int:
    path = (CHECKOUT / script).resolve()
    if CHECKOUT.resolve() not in path.parents or not path.is_file():
        raise SystemExit("the script must be a file inside the checkout")
    with tempfile.TemporaryDirectory(dir=scratch(), prefix="adreview-py-") as tmp:
        tree = Path(tmp) / "src"
        export(CHECKOUT, "HEAD", tree, include_worktree=True)
        result = in_image(tree, ["python", str(path.relative_to(CHECKOUT.resolve()))])
    print(result.stdout[-50000:], result.stderr[-5000:], sep="\n")
    return result.returncode


def export(repo: Path, rev: str, dest: Path, include_worktree: bool = False) -> None:
    """A plain copy of the tree: the commit, or the working tree with uncommitted edits."""
    dest.mkdir(parents=True)
    if include_worktree:
        # untracked and ignored files too: the agent's fetched posts sit in .review/
        files = run(["git", "-c", "safe.directory=*", "-C", str(repo), "ls-files", "-co"]).stdout.splitlines()
        for name in files:
            src = repo / name
            if src.is_file() and not src.is_symlink():
                (dest / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest / name)
        return
    archive = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(repo), "archive", rev], check=True, capture_output=True)
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, check=True)


def summary_of(rid: str) -> str:
    path = OUT / f"{rid}.md"
    if path.is_symlink() or not path.is_file():
        raise SystemExit(f"write the summary to {path} first")
    return path.read_text()[:60000]


def changed_files(repo: Path, base: str, head: str) -> list[str]:
    return run(["git", "-c", "safe.directory=*", "-C", str(repo), "diff", "--name-only", f"{base}..{head}"]).stdout.split()


def golden_lines(repo: Path, rev: str) -> set[bytes]:
    blob = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(repo), "show", f"{rev}:{GOLDEN}"],
                          check=True, capture_output=True).stdout
    return set(gzip.decompress(blob).splitlines())


def auto_ship_reason(req: dict, files: list[str], text: str, repo: Path, base: str, head: str) -> str:
    """Why a proposal waits for the owner's button; "" = it ships by itself. Only a golden
    set that just grows (the detector already agrees with every new post, or test_history
    would fail) and a summary the agent marked as having no doubts qualify."""
    if files != [GOLDEN]:
        return "меняется не только золотой набор"
    if req.get("marks"):
        return "в запросе есть отметки «Неверно»"
    lines = [line.strip().lstrip("•-*> ").strip() for line in text.splitlines() if line.strip()]
    if not lines or not lines[0].startswith(NO_DOUBT) or any(line.startswith(DOUBT) for line in lines):
        return "в отчёте есть сомнения"
    if not golden_lines(repo, base) <= golden_lines(repo, head):
        return "из золотого набора что-то убрано или изменено"
    return ""


def agent_propose(rid: str) -> None:
    conf = settings()
    taken = INBOX / "taken" / f"{rid}.json"  # root's copy: the agent can't change base
    if not taken.is_file():
        raise SystemExit(f"{rid} is not a request in progress")
    req = json.loads(taken.read_text())
    branch = (req.get("remark") or {}).get("branch") or f"review/{rid}"
    work = ["git", "-c", "safe.directory=*", "-C", str(CHECKOUT)]
    if run(work + ["status", "--porcelain", "--untracked-files=no"]).stdout.strip():
        raise SystemExit("commit everything first")
    head = run(work + ["rev-parse", branch]).stdout.strip()
    base = req["base"]
    if run(work + ["merge-base", base, head]).stdout.strip() != base:
        raise SystemExit(f"{branch} must be based on main as of the request ({base[:8]})")
    files = changed_files(CHECKOUT, base, head)
    if not files:
        raise SystemExit("nothing committed on the branch; use note instead")
    outside = [f for f in files if not SHIP_ALLOWED.match(f)]
    if outside:
        raise SystemExit("a review fix may not touch: " + ", ".join(outside))
    with tempfile.TemporaryDirectory(dir=scratch(), prefix="adreview-propose-") as tmp:
        tree = Path(tmp) / "src"
        export(CHECKOUT, head, tree)
        tests = in_image(tree, ["python", "tools/run_tests.py"])
    if tests.returncode != 0:
        raise SystemExit("tests fail on the committed branch:\n" + tests.stdout[-5000:])
    git = ["git", "-c", "safe.directory=*", "-C", str(MIRROR)]
    run(git + ["fetch", "-q", str(CHECKOUT), f"+{branch}:refs/heads/{branch}"])
    run(git + ["push", "-q", "--force", "origin", f"refs/heads/{branch}:refs/heads/{branch}"])
    text = summary_of(rid)
    passed = tests.stdout.strip().splitlines()[-1]
    text += f"\n\n🔧 Ветка {branch} ({head[:8]}), файлы: {', '.join(files)}. Тесты: {passed}."
    why_wait = auto_ship_reason(req, files, summary_of(rid), CHECKOUT, base, head)
    msg = send_report(conf, text, [] if not why_wait else proposal_buttons(rid), file_name=f"{rid}.md")
    def record(state):
        state.setdefault("proposals", {})[rid] = {
            "branch": branch, "head": head, "base": base, "message_id": msg["message_id"],
            "status": "proposed", "files": files, "auto": not why_wait,
        }
        state.setdefault("reported", {})[rid] = msg["message_id"]
        if "remark" in req:  # the reworked branch replaces the remarked proposal
            old = state["proposals"].get(req["remark"]["for"])
            if old and old["status"] in ("proposed", "remarked"):
                old["status"] = "superseded"
    edit_state(record)
    if why_wait:
        print(f"sent for the owner's decision ({why_wait}): message {msg['message_id']}")
        return
    # Its own transient unit: the agent's command timeout or the end of the review service
    # must not cut a ship in half.
    run(["systemd-run", "--quiet", "--collect", f"--unit=airdanger-review-autoship-{rid}",
         "/usr/bin/python3", "-I", os.path.abspath(__file__), "autoship", rid])
    print(f"no doubts and data only: shipping by itself, the result goes to Telegram "
          f"(message {msg['message_id']})")


def agent_note(rid: str) -> None:
    conf = settings()
    msg = send_report(conf, summary_of(rid), file_name=f"{rid}.md",
                      buttons=[[{"text": "✍️ Замечание", "callback_data": f"remark:{rid}"}]])
    edit_state(lambda st: st.setdefault("reported", {}).__setitem__(rid, msg["message_id"]))
    print(f"sent: message {msg['message_id']}")


def agent(args: list[str]) -> int:
    if not args:
        raise SystemExit(__doc__)
    cmd, rest = args[0], args[1:]
    if cmd == "db":
        agent_db(rest)
        return 0
    if cmd == "test":
        return agent_test(rest)
    if cmd == "py" and len(rest) == 1:
        return agent_py(rest[0])
    if cmd in ("propose", "note") and len(rest) == 1 and REQUEST_ID.match(rest[0]):
        (agent_propose if cmd == "propose" else agent_note)(rest[0])
        return 0
    raise SystemExit(__doc__)


# --- Cloudflare: the brain worker ---------------------------------------------

class Cloudflare:
    def __init__(self, conf: dict) -> None:
        self.token = conf["CLOUDFLARE_API_TOKEN"]
        self.base = (f"https://api.cloudflare.com/client/v4/accounts/{conf['CLOUDFLARE_ACCOUNT_ID']}"
                     f"/workers/scripts/{BRAIN}")

    def call(self, method: str, path: str = "", data: bytes | None = None,
             content_type: str = "application/json", raw: bool = False):
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": content_type})
        with urllib.request.urlopen(req, timeout=120) as resp:
            body = resp.read()
            if raw:
                return resp.headers.get("Content-Type", ""), body
        parsed = json.loads(body)
        if not parsed.get("success"):
            raise RuntimeError(f"Cloudflare {method} {path}: {parsed.get('errors')}")
        return parsed["result"]

    def modules(self) -> dict[str, str]:
        ctype, body = self.call("GET", raw=True)
        msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            f"Content-Type: {ctype}\r\n\r\n".encode() + body)
        out = {}
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            out[name] = part.get_payload(decode=True).decode()
        return out

    def upload(self, files: dict[str, str]) -> None:
        boundary = uuid.uuid4().hex
        meta = {"main_module": "worker.py", "compatibility_date": "2026-10-01",
                "compatibility_flags": ["python_workers", "disable_python_external_sdk"],
                "observability": {"enabled": True}, "keep_bindings": ["plain_text", "secret_text"]}
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\n'
                 f"Content-Type: application/json\r\n\r\n{json.dumps(meta)}\r\n".encode()]
        for name, text in files.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{name}"\r\n'
                         f"Content-Type: text/x-python\r\n\r\n".encode() + text.encode() + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        self.call("PUT", data=b"".join(parts), content_type=f"multipart/form-data; boundary={boundary}")

    def current_version(self) -> str:
        deployments = self.call("GET", "/deployments")["deployments"]
        return deployments[0]["versions"][0]["version_id"]

    def deploy_version(self, version_id: str) -> None:
        self.call("POST", "/deployments", data=json.dumps({
            "strategy": "percentage", "versions": [{"version_id": version_id, "percentage": 100}],
        }).encode())


def brain_files(tree: Path) -> dict[str, str]:
    script = ("import json, sys; sys.path.insert(0, '/src/edge'); import bundle; "
              "print(json.dumps(bundle.brain_files()))")
    result = in_image(tree, ["python", "-c", script])
    if result.returncode != 0:
        raise RuntimeError("bundle failed: " + result.stderr[-2000:])
    return json.loads(result.stdout)


def recent_alert(now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    rows = review_cli("feed", (now - NO_SHIP_AFTER_ALERT).isoformat(), now.isoformat())
    return any(r["type"] != "all_clear" for r in rows)


def ship(rid: str, conf: dict) -> str:
    """Owner pressed Выложить: tests again, deploy the brain, then main and the live copy."""
    prop = load_state().get("proposals", {}).get(rid)
    if not prop or prop["status"] != "proposed":
        return "Это предложение уже не актуально."
    if recent_alert():
        return PAUSED
    git = ["git", "-c", "safe.directory=*", "-C", str(MIRROR)]
    run(git + ["fetch", "-q", "--prune", "origin"])
    main = run(git + ["rev-parse", "origin/main"]).stdout.strip()
    head = run(git + ["rev-parse", f"origin/{prop['branch']}"]).stdout.strip()
    if head != prop["head"]:
        return "❌ Ветка изменилась после предложения, не выкладываю."
    if main != prop["base"]:
        return ("❌ main ушёл вперёд после предложения (кто-то закоммитил). Нажми «Замечание» "
                "с текстом «перебазируй» — агент обновит ветку.")
    outside = [f for f in changed_files(MIRROR, main, head) if not SHIP_ALLOWED.match(f)]
    if outside:
        return "❌ Изменения вне разрешённых файлов: " + ", ".join(outside)
    cf = Cloudflare(conf)
    with tempfile.TemporaryDirectory(dir=scratch(), prefix="adreview-ship-") as tmp:
        old_tree, new_tree = Path(tmp) / "old", Path(tmp) / "new"
        export(MIRROR, main, old_tree)
        export(MIRROR, head, new_tree)
        tests = in_image(new_tree, ["python", "tools/run_tests.py"])
        if tests.returncode != 0:
            return "❌ Тесты падают, не выкладываю:\n" + tests.stdout[-1500:]
        live = cf.modules()
        expected_live = brain_files(old_tree)
        drift = sorted(n for n, t in expected_live.items()
                       if n != "kyiv_tzif.py" and live.get(n) != t)
        if drift:
            return ("❌ В Cloudflare сейчас не то, что в main (" + ", ".join(drift[:5]) +
                    ") — кто-то выкладывал руками. Не выкладываю, нужно разобраться.")
        new_files = brain_files(new_tree)
        previous = cf.current_version()
        brain_changed = any(live.get(n) != t for n, t in new_files.items() if n != "kyiv_tzif.py")
        if brain_changed:
            new_files["kyiv_tzif.py"] = live.get("kyiv_tzif.py", new_files["kyiv_tzif.py"])
            cf.upload(new_files)
            after = cf.modules()
            if any(after.get(n) != t for n, t in new_files.items()):
                cf.deploy_version(previous)
                return "❌ После загрузки код в Cloudflare не совпал байт в байт, вернул предыдущую версию."
        run(git + ["push", "-q", "origin", f"{head}:refs/heads/main"])
        export_live(head)
    version = cf.current_version()
    edit_state(lambda st: st["proposals"][rid].update(
        status="shipped", previous_version=previous, version=version, previous_main=main,
        shipped_at=datetime.now(timezone.utc).isoformat()))
    what = f"brain {version[:8]} (был {previous[:8]})" if brain_changed else "только тесты/данные, brain без изменений"
    return f"✅ Выложено: main {head[:8]}, {what}."


def ship_and_report(rid: str, conf: dict, msg_id: int, auto: bool = False) -> str:
    """ship() plus the status line and buttons under the report. Callers hold Lock("ship")."""
    set_status(conf, msg_id, "🤖 Сомнений нет, меняются только данные — выкладываю сам…" if auto
               else "⏳ Выкладываю…")
    try:
        status = ship(rid, conf)
    except Exception as e:  # noqa: BLE001 — the owner must see why
        status = f"❌ Выкладка упала: {e}"
    prop = load_state().get("proposals", {}).get(rid, {})
    if prop.get("status") == "shipped":
        set_status(conf, msg_id, status, [[{"text": "↩️ Откатить", "callback_data": f"rollback:{rid}"}]])
        close_included(rid, conf)
        return status
    retry = status == PAUSED and prop.get("auto")
    edit_state(lambda st: st.get("proposals", {}).get(rid, {}).__setitem__("auto_retry", bool(retry)))
    if retry:
        status += " Выложу сам, когда пройдёт час без сработок (или нажми «Выложить»)."
    elif status == PAUSED:
        status += " Нажми ещё раз позже."
    set_status(conf, msg_id, status, proposal_buttons(rid))
    return status


def retry_auto_ships(conf: dict | None = None) -> None:
    """Auto-ships paused by an attack: tried again by the 5-minute marks timer."""
    waiting = [rid for rid, p in load_state().get("proposals", {}).items()
               if p.get("status") == "proposed" and p.get("auto_retry")]
    if not waiting:
        return
    conf = conf or settings()
    for rid in waiting:
        with Lock("ship"):
            prop = load_state()["proposals"][rid]
            if prop.get("status") == "proposed" and prop.get("auto_retry"):
                log(rid, ship_and_report(rid, conf, prop["message_id"], auto=True))


def close_included(rid: str, conf: dict) -> None:
    """Other open proposals that this ship already contains (their commit, or for data-only
    ones every golden-set post) are done: their buttons would only say "main moved"."""
    state = load_state()
    main = state["proposals"][rid]["head"]
    git = ["git", "-c", "safe.directory=*", "-C", str(MIRROR)]
    shipped_lines = None
    for other, prop in state.get("proposals", {}).items():
        if other == rid or prop.get("status") != "proposed":
            continue
        included = run(git + ["merge-base", "--is-ancestor", prop["head"], main], check=False).returncode == 0
        if not included and prop.get("files") == [GOLDEN]:
            try:
                shipped_lines = shipped_lines or golden_lines(MIRROR, main)
                included = golden_lines(MIRROR, prop["head"]) <= shipped_lines
            except subprocess.CalledProcessError:
                included = False
        if included:
            edit_state(lambda st, o=other: st["proposals"][o].update(status="included", included_in=rid))
            set_status(conf, prop["message_id"], f"✅ Уже выложено в составе {rid}.")


def autoship(rid: str) -> int:
    """Ships a proposal that passes the auto-ship rule (checked again here). Started by
    agent_propose; root may also run it by hand for a proposal sent before the rule existed."""
    prop = load_state().get("proposals", {}).get(rid)
    if not prop or prop["status"] != "proposed":
        raise SystemExit(f"{rid} is not an open proposal")
    paths = [INBOX / d / f"{rid}.json" for d in ("taken", "done")]
    req_path = next((p for p in paths if p.is_file()), None)
    req = json.loads(req_path.read_text()) if req_path else {"marks": ["unknown request"]}
    git = ["git", "-c", "safe.directory=*", "-C", str(MIRROR)]
    run(git + ["fetch", "-q", "--prune", "origin"])
    why_wait = auto_ship_reason(req, prop["files"], summary_of(rid), MIRROR, prop["base"], prop["head"])
    if why_wait:
        raise SystemExit(f"{rid} waits for the button: {why_wait}")
    edit_state(lambda st: st["proposals"][rid].__setitem__("auto", True))
    with Lock("ship"):
        print(ship_and_report(rid, settings(), prop["message_id"], auto=True))
    return 0 if load_state()["proposals"][rid]["status"] == "shipped" else 1


def export_live(rev: str) -> None:
    """The deployed copy on minipc equals main (code only; .env stays)."""
    archive = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(MIRROR), "archive", rev], check=True, capture_output=True)
    subprocess.run(["tar", "-x", "-C", str(LIVE_COPY)], input=archive.stdout, check=True)


def rollback(rid: str, conf: dict) -> str:
    prop = load_state().get("proposals", {}).get(rid)
    if not prop or prop["status"] != "shipped":
        return "Откатывать нечего."
    git = ["git", "-c", "safe.directory=*", "-C", str(MIRROR)]
    run(git + ["fetch", "-q", "origin"])
    main = run(git + ["rev-parse", "origin/main"]).stdout.strip()
    if main != prop["head"]:
        return "❌ После этой выкладки main уже изменился — откат только вручную."
    cf = Cloudflare(conf)
    if prop["version"] != prop["previous_version"]:
        cf.deploy_version(prop["previous_version"])
    # A new commit on top with the old tree: main keeps its history and equals what runs.
    revert = run(git + ["commit-tree", f"{prop['previous_main']}^{{tree}}", "-p", main, "-m",
                        f"Roll back review {rid}\n\nThe owner rolled back {main[:8]} from Telegram; "
                        f"the brain is back on version {prop['previous_version'][:8]}."],
                 env={**os.environ, "GIT_AUTHOR_NAME": "AirDanger review",
                      "GIT_AUTHOR_EMAIL": "review@airdanger.invalid",
                      "GIT_COMMITTER_NAME": "AirDanger review",
                      "GIT_COMMITTER_EMAIL": "review@airdanger.invalid"}).stdout.strip()
    run(git + ["push", "-q", "origin", f"{revert}:refs/heads/main"])
    export_live(revert)
    edit_state(lambda st: st["proposals"][rid].update(status="rolled back", rollback_commit=revert))
    return f"↩️ Откачено: brain {prop['previous_version'][:8]}, код как в {prop['previous_main'][:8]}."


# --- the bot ------------------------------------------------------------------

def handle_callback(cq: dict, conf: dict) -> None:
    owner = str(conf["TELEGRAM_CHAT_ID"])
    data = cq.get("data", "")
    if str(cq["from"]["id"]) != owner:
        tg("answerCallbackQuery", conf, callback_query_id=cq["id"], text="Нет доступа")
        return
    action, _, rid = data.partition(":")
    msg_id = cq["message"]["message_id"]
    if not REQUEST_ID.match(rid):
        tg("answerCallbackQuery", conf, callback_query_id=cq["id"])
        return
    if action == "remark":
        prompt = tg("sendMessage", conf, chat_id=owner,
                    text=f"✍️ Замечание к разбору {rid}: ответь на это сообщение текстом.",
                    reply_markup={"force_reply": True, "input_field_placeholder": "что поправить"})
        edit_state(lambda st: st.setdefault("remark_prompts", {}).__setitem__(
            str(prompt["message_id"]), {"rid": rid, "report": msg_id}))
        tg("answerCallbackQuery", conf, callback_query_id=cq["id"])
        return
    tg("answerCallbackQuery", conf, callback_query_id=cq["id"],
       text={"ship": "Выкладываю…", "rollback": "Откатываю…", "close": "Закрыто"}.get(action, ""))
    with Lock("ship"):
        if action == "ship":
            ship_and_report(rid, conf, msg_id)
        elif action == "rollback":
            try:
                status = rollback(rid, conf)
            except Exception as e:  # noqa: BLE001
                status = f"❌ Откат упал: {e}"
            set_status(conf, msg_id, status)
        elif action == "close":
            def close(state):
                prop = state.get("proposals", {}).get(rid)
                if prop and prop["status"] == "proposed":
                    prop["status"] = "closed"
            edit_state(close)
            set_status(conf, msg_id, "✖️ Закрыто без выкладки.")


HOW_TO_REMARK = ("Не понял, к какому разбору это. Ответь (reply) на отчёт или на «✍️ Замечание…», "
                 "или нажми «✍️ Замечание» под отчётом.")


def remark_target(state: dict, reply_to: str) -> tuple[str | None, int | None]:
    """The review a reply is about: a remark prompt (reusable) or a report message itself."""
    prompt = state.get("remark_prompts", {}).get(reply_to)
    if prompt:
        return prompt["rid"], prompt["report"]
    for rid, message_id in state.get("reported", {}).items():
        if str(message_id) == reply_to:
            return rid, message_id
    return None, None


def newest_on_branch(state: dict, rid: str) -> str:
    """A superseded proposal stands for the newest one on its branch (request ids sort by time)."""
    proposals = state.get("proposals", {})
    prop = proposals.get(rid)
    if not prop or prop["status"] != "superseded":
        return rid
    newer = sorted(r for r, p in proposals.items() if p.get("branch") == prop["branch"] and r > rid)
    return newer[-1] if newer else rid


def handle_message(msg: dict, conf: dict) -> None:
    owner = str(conf["TELEGRAM_CHAT_ID"])
    if str(msg.get("chat", {}).get("id")) != owner:
        return
    reply_to = str((msg.get("reply_to_message") or {}).get("message_id", ""))

    def answer(text: str) -> None:
        tg("sendMessage", conf, chat_id=owner, text=text, reply_to_message_id=msg["message_id"])

    if not msg.get("text"):
        answer("Пока понимаю только текст.")
        return

    def take(state):
        rid, report = remark_target(state, reply_to)
        if not rid:
            return None
        rid = newest_on_branch(state, rid)
        prop = state.get("proposals", {}).get(rid)
        branch = None
        if prop:
            report = prop.get("message_id", report)
            if prop["status"] in ("proposed", "remarked"):
                prop["status"] = "remarked"
                branch = prop["branch"]
        return rid, report, branch

    taken = edit_state(take)
    if not taken:
        answer(HOW_TO_REMARK)
        return
    rid, report, branch = taken
    new = new_request_id("remark")
    write_request({"id": new, "kind": "remark", "created_at": datetime.now(timezone.utc).isoformat(),
                   "remark": {"for": rid, "branch": branch, "text": msg["text"][:4000]}})
    set_status(conf, report, f"✍️ Замечание передано агенту ({new}).")
    answer(f"✍️ Принял, передал агенту ({new}) к разбору {rid}.")


def bot() -> None:
    conf = settings()
    offset = load_state().get("offset")
    while True:
        try:
            updates = tg("getUpdates", conf, http_timeout=70, offset=offset, timeout=50,
                         allowed_updates=["callback_query", "message"])
        except Exception as e:  # noqa: BLE001
            log("getUpdates failed:", e)
            time.sleep(10)
            continue
        for update in updates:
            offset = update["update_id"] + 1
            try:
                if "callback_query" in update:
                    handle_callback(update["callback_query"], conf)
                elif "message" in update:
                    handle_message(update["message"], conf)
            except Exception as e:  # noqa: BLE001
                log("update failed:", repr(e))
            edit_state(lambda st: st.__setitem__("offset", offset))


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else ""
    if cmd == "enqueue-marks":
        for rid in enqueue_marks():
            log("queued", rid)
        retry_auto_ships()
    elif cmd == "enqueue-daily":
        return enqueue_daily_or_report()
    elif cmd == "dispatch":
        dispatch()
    elif cmd == "bot":
        bot()
    elif cmd == "agent":
        return agent(argv[1:])
    elif cmd == "autoship" and len(argv) == 2 and REQUEST_ID.match(argv[1]):
        return autoship(argv[1])
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
