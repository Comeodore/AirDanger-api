#!/usr/bin/env python3
"""AirDanger review worker, root side. Runs on the host's Python 3.10, standard library only.

    review_ops.py enqueue-marks      every 5 minutes: marks waiting >= QUIET_MIN become one request per night,
                                     due retries go back to the inbox, interrupted ships are settled
    review_ops.py enqueue-daily      everything since the last daily review becomes a "daily" request
    review_ops.py dispatch           one fresh Claude Code session per inbox request, then its auto-ship
    review_ops.py bot                Telegram long-poll: Выложить / Замечание / Закрыть / Откатить
    review_ops.py upload-brain       by hand, for a detector change pushed straight to main: main's brain to Cloudflare
    review_ops.py agent <cmd> ...    the only commands the agent user may run (via sudo):
        db pending|marks <id>|feed <from> <to>|set <push id> <verdict> [note]
        test [modules...]            the repo's tests in the API image, offline
        py <script>                  a Python script against the checkout, in the image, offline
        propose <id>                 publish branch review/<id> and send the summary with buttons
        note <id>                    send the summary only (nothing to deploy)
"""
from __future__ import annotations

import contextlib
import email.parser
import email.policy
import fcntl
import gzip
import http.client
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(os.environ.get("REVIEW_ROOT", "/root/airdanger-review"))
INBOX = ROOT / "inbox"  # *.json wait; taken/ is the one in work; retry/ wait for their time; done/, failed/
STATE = ROOT / "state.json"
MIRROR = ROOT / "repo"
LIB = Path(__file__).resolve().parent
AGENT = "adreview"
AS_AGENT = ["runuser", "-u", AGENT, "--"]
AGENT_HOME = Path("/home") / AGENT
CHECKOUT = AGENT_HOME / "airdanger-api"
OUT = AGENT_HOME / "out"
LIVE_COPY = Path("/root/airdanger-api")
CONTAINER = "airdanger-api"
IMAGE = "airdanger-api:latest"
BRAIN = "airdanger-brain"
TZIF = "kyiv_tzif.py"
MAIN = "refs/remotes/origin/main"  # in full: a tag named origin/main would win over the short name
REQUEST_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[a-z0-9-]{1,30}")  # Telegram takes 64 bytes of callback data
QUIET_MIN = 10
WINDOW_PAD = timedelta(hours=3)
MAX_MARK_RUNS_PER_DAY = 6
SESSION_TIMEOUT = "60m"
DAILY_TRIES, DAILY_RETRY_SEC = 20, 30
QUIET_DAY_MAX = timedelta(hours=36)
NO_SHIP_AFTER_ALERT = timedelta(minutes=60)
IMAGE_SEC = 300
AGENT_COMMAND_SEC = 20 * 60
SESSION_GRACE_SEC = 3 * 60
DISK_FULL_TOLD = Path("/run/airdanger-review.disk-full")  # in memory: the full disk takes no note
AUTO_SHIP_TRIES = 288  # a day, one every 5 minutes
TG_MAX, REPORT_MAX, STATUS_MAX = 4096, 3300, 1500
TG_WAITS = (2, 10, 30)
VERSION_WAITS = (0, 2, 5, 10)
# Minutes before each new attempt: nothing started, a session without a report, Claude refused at once.
RETRY_MIN = {"start": (5, 15, 60, 180, *(360,) * 8), "session": (15, 120), "refused": (60,) * 48}
SHIP_ALLOWED = re.compile(
    r"app/(danger_service|decide|geo|profiles|state)\.py"
    r"|vendor/custom_components/aerial_danger/danger/[a-z_]+\.py"
    r"|tests/test_[a-z_]+\.py|tests/data/(history\.jsonl\.gz|known_wrong\.json)"
)
GOLDEN = "tests/data/history.jsonl.gz"
TREE_LIMIT, GOLDEN_LIMIT, OUTPUT_LIMIT = 1 << 30, 200 << 20, 8 << 20
NO_DOUBT = "✅ Сомнений нет."  # the agent's CLAUDE.md prescribes it, and ❓ before a question
PAUSED = "⏸ За последний час была сработка детектора — во время атаки не выкладываю."
OPEN, UNSETTLED = ("proposed", "remarked", "shipping"), ("shipping", "rolling back")
GIT_ENV = {
    "PATH": os.environ.get("PATH", os.defpath), "HOME": "/root", "LC_ALL": "C.UTF-8",
    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_AUTHOR_NAME": "AirDanger review", "GIT_AUTHOR_EMAIL": "review@airdanger.invalid",
    "GIT_COMMITTER_NAME": "AirDanger review", "GIT_COMMITTER_EMAIL": "review@airdanger.invalid",
}


class Refused(Exception):
    """A ship that may not happen; the text is the owner's answer, and nothing was changed."""


class Paused(Exception):
    pass


class Busy(Exception):
    pass


def log(*parts) -> None:
    print(time.strftime("%H:%M:%S"), *parts, flush=True)


def reason(e: BaseException) -> str:
    stderr = getattr(e, "stderr", None)
    if isinstance(stderr, bytes):
        stderr = stderr.decode(errors="replace")
    return (stderr or "").strip()[-500:] or str(e)[:500] or type(e).__name__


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
    if "input" not in kwargs:
        kwargs.setdefault("stdin", subprocess.DEVNULL)
    return subprocess.run(cmd, check=check, **{"capture_output": True, "encoding": "utf-8", "errors": "replace",
                                               "timeout": 300, **kwargs})


def agent_env() -> dict:
    return {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": str(AGENT_HOME),
            "USER": AGENT, "LOGNAME": AGENT, "SHELL": "/bin/bash", "LANG": "C.UTF-8"}


def as_agent(cmd: list[str], check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    """The only way root touches the agent's home: a link or a git config planted there gives the agent nothing."""
    return run([*AS_AGENT, *cmd], check=check, env=agent_env(), **kwargs)


def write_as_agent(path: Path, text: str) -> None:
    as_agent(["sh", "-c", 'rm -rf -- "$1" && cat > "$1"', "sh", str(path)], input=text)


def git(*args: str, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    """Always in the mirror, which only root writes: git runs what the config of a repository tells it to."""
    return run(["git", "-C", str(MIRROR), *args], check=check, env=GIT_ENV, **kwargs)


def rev(name: str) -> str:
    return git("rev-parse", "-q", "--verify", f"{name}^{{commit}}", check=False).stdout.strip()


def fetch_origin() -> None:
    git("fetch", "-q", "--prune", "origin")


def is_ancestor(old: str, new: str) -> bool:
    return git("merge-base", "--is-ancestor", old, new, check=False).returncode == 0


def write_atomic(path: Path, data: object) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def load_state() -> dict:
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.is_file() else {}


def save_state(state: dict) -> None:
    write_atomic(STATE, state)


def edit_state(change) -> object:
    with Lock("state"):
        state = load_state()
        result = change(state)
        save_state(state)
        return result


def proposal(rid: str) -> dict:
    return load_state().get("proposals", {}).get(rid, {})


def update_proposal(rid: str, **values) -> None:
    edit_state(lambda st: st["proposals"][rid].update(values))


class Lock:
    def __init__(self, name: str, wait: float | None = None) -> None:
        self.path, self.wait = ROOT / f".{name}.lock", wait

    def __enter__(self):
        self.fh = open(self.path, "w")
        deadline = time.monotonic() + (self.wait or 0)
        while True:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_EX | (0 if self.wait is None else fcntl.LOCK_NB))
                return self
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    self.fh.close()
                    raise Busy(self.path.name) from None
                time.sleep(1)

    def __exit__(self, *exc):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


def scratch() -> Path:
    """For docker -v: the service has PrivateTmp, and the Docker daemon sees the host's /tmp, not ours."""
    path = ROOT / "tmp"
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextlib.contextmanager
def scratch_tree(purpose: str):
    with tempfile.TemporaryDirectory(dir=scratch(), prefix=f"adreview-{purpose}-") as tmp:
        yield Path(tmp) / "src"


def new_request_id(kind: str, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    while request_path(f"{now:%Y%m%d-%H%M%S}-{kind}"):
        now += timedelta(seconds=1)
    return f"{now:%Y%m%d-%H%M%S}-{kind}"


def write_request(req: dict) -> None:
    INBOX.mkdir(parents=True, exist_ok=True)
    write_atomic(INBOX / f"{req['id']}.json", req)


def read_request(path: Path) -> dict:
    try:
        req = json.loads(path.read_text(encoding="utf-8"))
        return req if REQUEST_ID.fullmatch(path.stem) and req["id"] == path.stem and req["kind"] else {}
    except (ValueError, KeyError, TypeError):
        return {}


def move_request(req: dict, source: Path, folder: str) -> Path:
    write_atomic(source, req)
    target = INBOX / folder / source.name
    target.parent.mkdir(exist_ok=True)
    os.replace(source, target)
    return target


def request_path(rid: str) -> Path | None:
    folders = ("taken", ".", "retry", "done", "failed")
    return next((p for p in (INBOX / f / f"{rid}.json" for f in folders) if p.is_file()), None)


def requests_in(*folders: str) -> list[dict]:
    return [read_request(p) for folder in folders for p in sorted((INBOX / folder).glob("*.json"))]


def running_request(rid: str = "") -> dict:
    """Root's copy, which the agent cannot change. Dispatch keeps in taken/ only the request it runs."""
    paths = list((INBOX / "taken").glob("*.json"))
    if len(paths) != 1:
        raise SystemExit("no request is in progress")
    if rid and paths[0].stem != rid:
        raise SystemExit(f"{rid} is not the request in progress")
    return json.loads(paths[0].read_text(encoding="utf-8"))


def docker(*args: str, **kwargs) -> subprocess.CompletedProcess:
    return run(["docker", *args], **kwargs)


def review_cli(*args: str) -> object:
    return json.loads(docker("exec", CONTAINER, "python", "-m", "app.review", *args).stdout)


class TelegramError(RuntimeError):
    def __init__(self, method: str, body: dict) -> None:
        super().__init__(f"Telegram {method}: {body.get('description')}")
        self.wait = (body.get("parameters") or {}).get("retry_after", 0)
        self.temporary = body.get("error_code", 500) == 429 or body.get("error_code", 500) >= 500


def telegram(conf: dict, method: str, data: bytes, content_type: str, http_timeout: float) -> object:
    req = urllib.request.Request(f"https://api.telegram.org/bot{conf['TELEGRAM_BOT_TOKEN']}/{method}",
                                 data=data, headers={"Content-Type": content_type})
    try:
        with urllib.request.urlopen(req, timeout=http_timeout) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as e:
        body = json.load(e)
    if not body.get("ok"):
        raise TelegramError(method, body)
    return body["result"]


def persistent(call) -> object:
    for wait in (*TG_WAITS, None):
        try:
            return call()
        except (OSError, ValueError, http.client.HTTPException, TelegramError) as e:
            if wait is None or not getattr(e, "temporary", True):
                raise
            time.sleep(max(wait, min(getattr(e, "wait", 0), 60)))


def tg(method: str, conf: dict, http_timeout: float = 30, **params) -> object:
    def call():
        return telegram(conf, method, json.dumps(params).encode(), "application/json", http_timeout)
    # getUpdates has its own loop; the answer to a button press is worthless seconds later
    return call() if method in ("getUpdates", "answerCallbackQuery") else persistent(call)


def tg_document(conf: dict, name: str, data: bytes) -> None:
    boundary = uuid.uuid4().hex
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{conf["TELEGRAM_CHAT_ID"]}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
            f"Content-Type: text/markdown\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    persistent(lambda: telegram(conf, "sendDocument", body, f"multipart/form-data; boundary={boundary}", 60))


def tg_len(text: str) -> int:
    """Telegram counts UTF-16 units."""
    return len(text.encode("utf-16-le", "replace")) // 2


def clip(text: str, limit: int) -> str:
    return text.encode("utf-16-le", "replace")[:2 * limit].decode("utf-16-le", "ignore")


def send_report(conf: dict, text: str, buttons: list[list[dict]] | None = None,
                quiet: bool = False, file_name: str = "") -> dict:
    head = text
    if tg_len(text) > REPORT_MAX:
        head = clip(text, REPORT_MAX).rsplit("\n", 1)[0] + "\n…(полностью — в файле ниже)"
    msg = tg("sendMessage", conf, chat_id=conf["TELEGRAM_CHAT_ID"], text=head,
             disable_notification=quiet, link_preview_options={"is_disabled": True},
             reply_markup={"inline_keyboard": buttons or []})
    edit_state(lambda st: st.setdefault("texts", {}).__setitem__(str(msg["message_id"]), head))
    if head != text:
        try:
            tg_document(conf, file_name or "review.md", text.encode())
        except Exception as e:  # the message itself is out
            log("sendDocument failed:", repr(e))
    return msg


def show_status(conf: dict, msg_id: int, status: str, buttons: list[list[dict]]) -> None:
    status = clip(status.strip(), STATUS_MAX)
    report = load_state().get("texts", {}).get(str(msg_id))
    options = {"link_preview_options": {"is_disabled": True}, "reply_markup": {"inline_keyboard": buttons}}
    if report:
        text = clip(report.rstrip(), TG_MAX - tg_len(status) - 2) + "\n\n" + status
        try:
            tg("editMessageText", conf, chat_id=conf["TELEGRAM_CHAT_ID"], message_id=msg_id, text=text, **options)
            return
        except RuntimeError as e:
            if "not modified" in str(e):
                return
            if getattr(e, "temporary", True):
                raise
            log("editMessageText refused, sending a new message:", e)
    tg("sendMessage", conf, chat_id=conf["TELEGRAM_CHAT_ID"], text=status, **options)


def set_status(conf: dict, msg_id: int, status: str, buttons: list[list[dict]] | None = None) -> None:
    """The report with its latest status under it. Never raises: what Telegram does not take now waits in the outbox."""
    def queue(state, *items):
        state["outbox"] = [o for o in state.get("outbox", []) if o.get("edit") != msg_id] + list(items)
    edit_state(queue)
    try:
        show_status(conf, msg_id, status, buttons or [])
    except Exception as e:
        log("status not delivered yet:", repr(e))
        edit_state(lambda st: queue(st, {"edit": msg_id, "text": status, "buttons": buttons or []}))


def tell(conf: dict, text: str, quiet: bool = False, reply_to: int | None = None) -> None:
    """Never raises, like set_status."""
    message = {"text": clip(text, TG_MAX), "disable_notification": quiet}
    if reply_to:
        message["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    try:
        tg("sendMessage", conf, chat_id=conf["TELEGRAM_CHAT_ID"], **message)
    except Exception as e:
        log("message not delivered yet:", repr(e), text)
        attempt(lambda: edit_state(lambda st: st.setdefault("outbox", []).append(message)))


def flush_outbox(conf: dict) -> None:
    for item in load_state().get("outbox", []):
        if item not in load_state().get("outbox", []):
            continue
        try:
            if "edit" in item:
                show_status(conf, item["edit"], item["text"], item["buttons"])
            else:
                tg("sendMessage", conf, chat_id=conf["TELEGRAM_CHAT_ID"], **item)
        except Exception as e:
            log("outbox:", repr(e))
            if getattr(e, "temporary", True):
                return
        edit_state(lambda st, it=item: st["outbox"].remove(it) if it in st["outbox"] else None)


def attempt(step) -> bool:
    try:
        step()
        return True
    except Exception as e:
        log("failed:", repr(e), reason(e))
        if "No space left on device" in f"{e} {reason(e)}":
            with contextlib.suppress(Exception):
                if not DISK_FULL_TOLD.exists() or time.time() - DISK_FULL_TOLD.stat().st_mtime > 6 * 3600:
                    DISK_FULL_TOLD.touch()
                    conf = settings()
                    tg("sendMessage", conf, chat_id=conf["TELEGRAM_CHAT_ID"], text=DISK_FULL)
        return False


def proposal_buttons(rid: str, head: str) -> list[list[dict]]:
    return [[{"text": "✅ Выложить", "callback_data": f"ship:{rid}:{head[:8]}"},
             {"text": "✍️ Замечание", "callback_data": f"remark:{rid}"}],
            [{"text": "✖️ Закрыть без выкладки", "callback_data": f"close:{rid}:{head[:8]}"}]]


def buttons_for(rid: str) -> list[list[dict]]:
    prop = proposal(rid)
    if prop.get("status") == "proposed":
        return proposal_buttons(rid, prop["head"])
    if prop.get("status") in ("shipped", "rolling back"):
        return [[{"text": "↩️ Откатить", "callback_data": f"rollback:{rid}"}]]
    return []


def parse_ts(raw: str) -> datetime:
    return datetime.fromisoformat(raw)


def waiting_marks() -> list[list[dict]]:
    """Marks no request holds. A crash between write_request and "take" left some in a request: take them now."""
    held = {m["id"]: req["id"] for req in requests_in(".", "retry", "taken") for m in req.get("marks") or []}
    groups = []
    for group in review_cli("pending"):
        for m in group:
            if m["id"] in held:
                review_cli("take", held[m["id"]], str(m["id"]))
        groups.append([m for m in group if m["id"] not in held])
    return [g for g in groups if g]


def take_marks(rid: str, marks: list[dict]) -> None:
    if not marks:
        return
    try:
        taken = review_cli("take", rid, *(str(m["id"]) for m in marks))["taken"]
        if taken != len(marks):
            log(f"{rid}: took {taken} of {len(marks)} marks, the others were withdrawn meanwhile")
    except Exception as e:  # the request has them, waiting_marks() takes them later
        log(f"{rid}: marks not taken yet:", repr(e), reason(e))


def enqueue_marks(now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    made = []

    def count_run(state):
        runs = state.setdefault("mark_runs", {})
        for old in [d for d in runs if d < (now - timedelta(days=7)).strftime("%Y-%m-%d")]:
            del runs[old]
        if runs.get(day, 0) >= MAX_MARK_RUNS_PER_DAY:
            return False
        runs[day] = runs.get(day, 0) + 1
        return True

    with Lock("enqueue"):
        for group in waiting_marks():
            newest = max(parse_ts(m["created_at"]) for m in group)
            if now - newest < timedelta(minutes=QUIET_MIN):
                continue
            if not edit_state(count_run):
                log("daily limit of mark reviews reached; the rest wait for the daily review")
                break
            rid = new_request_id(f"marks-{group[0]['id']}", now)
            start = min(parse_ts(m["ts"]) for m in group) - WINDOW_PAD
            end = max(parse_ts(m["ts"]) for m in group) + WINDOW_PAD
            write_request({"id": rid, "kind": "marks", "created_at": now.isoformat(),
                           "window": {"from": start.isoformat(), "to": end.isoformat()},
                           "marks": group})
            take_marks(rid, group)
            made.append(rid)
    return made


def enqueue_daily(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    with Lock("enqueue"):
        rid = new_request_id("daily", now)
        last = load_state().get("daily_until")
        start = parse_ts(last) if last else now - timedelta(hours=24)
        marks = [m for g in waiting_marks() for m in g]
        write_request({"id": rid, "kind": "daily", "created_at": now.isoformat(),
                       "window": {"from": start.isoformat(), "to": now.isoformat()},
                       "marks": marks})
        edit_state(lambda st: st.__setitem__("daily_until", now.isoformat()))
        take_marks(rid, marks)
    return rid


def enqueue_daily_or_report(sleep=time.sleep) -> int:
    """After a power cut the timer fires seconds after boot, before the database accepts connections."""
    for left in reversed(range(DAILY_TRIES)):
        try:
            log("queued", enqueue_daily())
            return 0
        except Exception as e:
            log("enqueue-daily failed:", repr(e), reason(e))
            if left:
                sleep(DAILY_RETRY_SEC)
    tell(settings(), "⚠️ AirDanger: ежедневный разбор не запустился, API или база не отвечают. "
                     "Период не потеряется: его возьмёт следующий запуск.\n"
                     "Запустить раньше, на minipc: systemctl start airdanger-review-daily")
    return 1


def stop_agent() -> None:
    for _ in range(50):
        killed = run(["pkill", "-KILL", "-u", AGENT], check=False)
        if killed.returncode == 1:  # nothing left to kill
            return
        killed.check_returncode()
        time.sleep(0.1)
    raise RuntimeError(f"processes of {AGENT} do not die")


def reset_home() -> None:
    """Nothing one session leaves in its home (settings, hooks, a shell profile) reaches the next one."""
    keep = [arg for name in ("out", "requests", "runs") for arg in ("!", "-name", name)]
    entries = ["find", str(AGENT_HOME), "-mindepth", "1", "-maxdepth", "1", *keep]
    as_agent(["chmod", "-R", "u+rwX", str(AGENT_HOME)], check=False)
    as_agent([*entries, "-exec", "rm", "-rf", "{}", "+"], check=False)
    left = as_agent(entries).stdout.split("\n")[:-1]
    if left:
        raise RuntimeError(f"cannot clean the agent's home: {left[:5]}")
    folders = [str(OUT), str(AGENT_HOME / "requests")]
    as_agent(["mkdir", "-p", str(AGENT_HOME / ".claude"), *folders])
    as_agent(["find", *folders, str(AGENT_HOME / "runs"), "-type", "f", "-mtime", "+90", "-delete"], check=False)
    write_as_agent(AGENT_HOME / ".claude" / "CLAUDE.md", (LIB / "CLAUDE.md").read_text(encoding="utf-8"))


def prepare_checkout(branch: str | None) -> tuple[str, str | None]:
    """A new checkout for the agent, made by the agent's own git from a bundle. Returns main and the branch it is on."""
    packed = AGENT_HOME / ".checkout.bundle"
    with Lock("ship"), tempfile.TemporaryDirectory(dir=scratch(), prefix="adreview-bundle-") as tmp:
        fetch_origin()
        base = rev(MAIN)
        # Every proposed branch stays in the mirror, also when it was deleted on GitHub.
        sources = [f"refs/remotes/origin/{branch}", f"refs/heads/{branch}"] if branch else []
        source = next((s for s in sources if rev(s)), None)
        git("bundle", "create", "-q", f"{tmp}/bundle", MAIN, *([source] if source else []))
        with open(f"{tmp}/bundle", "rb") as fh:
            as_agent(["sh", "-c", 'cat > "$1"', "sh", str(packed)], stdin=fh)
    as_agent(["git", "init", "-q", "-b", "main", str(CHECKOUT)])
    work = ["git", "-C", str(CHECKOUT)]
    as_agent([*work, "fetch", "-q", str(packed), f"{MAIN}:{MAIN}",
              *([f"{source}:refs/heads/{branch}"] if source else [])])
    as_agent(["rm", "-f", str(packed)])
    as_agent([*work, "config", "user.name", GIT_ENV["GIT_AUTHOR_NAME"]])
    as_agent([*work, "config", "user.email", GIT_ENV["GIT_AUTHOR_EMAIL"]])
    as_agent([*work, "checkout", "-q", "--no-track", "-B", "main", MAIN])
    if source:
        as_agent([*work, "checkout", "-q", branch])
    return base, branch if source else None


def firewall() -> None:
    """Again before every session: something else on the host may have flushed iptables."""
    run([str(LIB / "firewall")])


def start_session(rid: str, limit: str, token: str) -> int:
    transcript = ROOT / "runs" / f"{rid}.jsonl"
    transcript.parent.mkdir(exist_ok=True)
    with open(transcript, "ab") as out:  # root's file: the agent cannot rewrite what it did
        out.write(json.dumps({"type": "attempt", "at": datetime.now(timezone.utc).isoformat()}).encode() + b"\n")
        out.flush()
        try:
            return subprocess.run([*AS_AGENT, "timeout", "--kill-after=1m", limit, str(LIB / "run-request"), rid],
                                  env={**agent_env(), "CLAUDE_CODE_OAUTH_TOKEN": token},
                                  timeout=int(limit[:-1]) * 60 + SESSION_GRACE_SEC,
                                  stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT).returncode
        except subprocess.TimeoutExpired:  # timeout(1) runs as the agent, which can stop it
            return 124


LOGGED_OUT = re.compile(r"run /login|oauth token|authentication_error|not logged in|login expired|"
                        r"failed to authenticate", re.I)


def why_no_report(rid: str, rc: int) -> tuple[str, str]:
    """(a key of RETRY_MIN, the text for the owner), from Claude Code's own last words, not the agent's."""
    transcript = ROOT / "runs" / f"{rid}.jsonl"
    result, plain = {}, ""
    if transcript.is_file():
        for line in transcript.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]:
            try:
                event = json.loads(line)
                result = event if event.get("type") == "result" else {}
                plain = "" if event.get("type") == "attempt" else plain
            except (ValueError, AttributeError):
                plain = line
    said = str(result.get("result", "")) if result.get("is_error") else "" if result else plain
    if LOGGED_OUT.search(said):
        return "refused", "🔑 Агент разбора не залогинен (токен истёк). На minipc: airdanger-review-login"
    kind = "refused" if result.get("is_error") and result.get("num_turns", 0) <= 1 else "session"
    return kind, f"⚠️ Агент не завершил разбор {rid} (exit {rc}). {said[:300]}\nЛог: {transcript}"


def is_quiet_day(req: dict) -> bool:
    """No session for a day without alerts, but only once in a row: a detector that broke is just as quiet."""
    if req["kind"] != "daily" or req.get("marks"):
        return False
    start, end = req["window"]["from"], req["window"]["to"]
    return not review_cli("feed", start, end) and parse_ts(end) - parse_ts(start) <= QUIET_DAY_MAX


def run_session(req: dict, taken: Path) -> tuple[str, str]:
    """Returns ("", "") when the session sent its report, else what went wrong (see why_no_report)."""
    rid = req["id"]
    token = env_file(ROOT / "claude.env").get("CLAUDE_CODE_OAUTH_TOKEN", "")
    if not token:
        return "refused", "🔑 Агент разбора не залогинен. На minipc: airdanger-review-login"
    stop_agent()
    firewall()
    reset_home()
    remark = req.get("remark") or {}
    req["base"], branch = prepare_checkout(remark.get("branch"))
    if remark:
        remark["branch"] = branch
    write_atomic(taken, req)
    write_as_agent(AGENT_HOME / "requests" / f"{rid}.json", json.dumps(req, ensure_ascii=False, indent=1))
    limit = req.get("timeout", SESSION_TIMEOUT)  # set by hand, as root, in the request of a long backfill
    if not re.fullmatch(r"[1-9][0-9]{0,2}m", str(limit)):
        limit = SESSION_TIMEOUT
    edit_state(lambda st: st.setdefault("reported", {}).pop(rid, None))  # a request repeated by hand
    log(f"{rid}: starting a Claude Code session")
    rc = start_session(rid, limit, token)
    log(f"{rid}: session ended (exit {rc})")
    stop_agent()
    try:
        with Lock("agent", wait=AGENT_COMMAND_SEC):  # a propose may still be at work: it is root's process
            reported = rid in load_state().get("reported", {})
    except Busy:
        reported = rid in load_state().get("reported", {})
    return ("", "") if reported else why_no_report(rid, rc)


def reopen(rid: str, conf: dict, status: str) -> None:
    """A remark that did not end in a new proposal leaves the old one as it was."""
    if any((r.get("remark") or {}).get("for") == rid for r in requests_in(".", "retry")):
        return

    def change(state):
        prop = state.get("proposals", {}).get(rid, {})
        if prop.get("status") != "remarked":
            return None
        prop["status"] = "proposed"
        return prop["message_id"]

    msg_id = edit_state(change)
    if msg_id:
        set_status(conf, msg_id, status, buttons_for(rid))


def postpone(req: dict, path: Path, conf: dict, kind: str, why: str) -> None:
    rid, count = req["id"], f"{kind}_failures"
    req.pop("base", None)
    req[count] = req.get(count, 0) + 1
    log(f"{rid}: {kind} failure {req[count]}: {why}")
    if req[count] <= len(RETRY_MIN[kind]):
        wait = RETRY_MIN[kind][req[count] - 1]
        req["retry_at"] = (datetime.now(timezone.utc) + timedelta(minutes=wait)).isoformat()
        move_request(req, path, "retry")
        if req[count] == 1:
            tell(conf, f"{why}\nРазбор {rid} повторю сам, первый раз через {wait} мин.")
        return
    for key in [k for k in req if k.endswith("_failures") or k == "retry_at"]:
        del req[key]
    failed = move_request(req, path, "failed")
    tell(conf, f"{why}\nБольше не пробую. Запустить снова, на minipc: mv {failed} {INBOX}/")
    if req.get("remark"):
        reopen(req["remark"]["for"], conf, "⚠️ Агент не смог ответить на замечание, предложение остаётся в силе.")


def set_aside(path: Path, conf: dict) -> None:
    os.replace(path, INBOX / "failed" / path.name)
    tell(conf, f"⚠️ Не понял запрос {path.name}, отложил в {INBOX}/failed.")


def handle_request(path: Path, conf: dict) -> None:
    req = read_request(path)
    if not req:
        set_aside(path, conf)
        return
    taken = INBOX / "taken" / path.name
    os.replace(path, taken)
    try:
        if is_quiet_day(req):
            edit_state(lambda st: st.__setitem__("daily_until", min(
                st.get("daily_until") or req["window"]["to"], req["window"]["from"], key=parse_ts)))
            move_request(req, taken, "done")
            tell(conf, "🌙 AirDanger: за сутки детектор ничего не выдал и отметок нет, разбор не запускал. "
                       "Эти сутки войдут в следующий.", quiet=True)
            return
        kind, why = run_session(req, taken)
    except Exception as e:
        reported = req["id"] in load_state().get("reported", {})
        kind, why = ("", "") if reported else ("start", f"⚠️ Разбор {req['id']} не начался: {reason(e)}")
    if kind:
        postpone(req, taken, conf, kind, why)
    else:
        move_request(req, taken, "done")


def recover_taken(conf: dict) -> None:
    """What a power cut or a kill left in work. Callers hold Lock("dispatch")."""
    for path in sorted((INBOX / "taken").glob("*.json")):
        req = read_request(path)
        if not req:
            set_aside(path, conf)
        elif req["id"] in load_state().get("reported", {}):
            move_request(req, path, "done")
        else:
            postpone(req, path, conf, "session" if "base" in req else "start",
                     f"⚠️ Разбор {req['id']} оборвался на середине.")


def release_retries(now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    for path in sorted((INBOX / "retry").glob("*.json")):
        due = read_request(path).get("retry_at")
        if not due or parse_ts(due) <= now:
            os.replace(path, INBOX / path.name)  # the path unit starts dispatch


def tidy() -> None:
    now = time.time()
    for folder, pattern, days in ((ROOT / "tmp", "adreview-*", 1), (ROOT / "runs", "*.jsonl", 90),
                                  (INBOX / "done", "*.json", 180), (INBOX / "failed", "*.json", 180),
                                  (MIRROR / ".git", "**/*.lock", 1 / 24)):  # left by a power cut, git stops at them
        for path in folder.glob(pattern):
            with contextlib.suppress(FileNotFoundError):
                if now - path.stat().st_mtime > days * 86400:
                    shutil.rmtree(path) if path.is_dir() else path.unlink()
    oldest = (datetime.now(timezone.utc) - timedelta(days=180)).strftime("%Y%m%d")

    def trim(state):
        for key in ("proposals", "reported"):
            state[key] = {rid: v for rid, v in state.get(key, {}).items() if rid[:8] >= oldest}
        for key, count in (("texts", 500), ("remark_prompts", 100)):
            newest = sorted(state.get(key, {}).items(), key=lambda kv: int(kv[0]))[-count:]
            state[key] = dict(newest)

    edit_state(trim)


def dispatch() -> int:
    """One failure must not keep the rest in the inbox: the path unit would start this again and again."""
    conf = settings()
    for folder in ("taken", "done", "failed"):
        (INBOX / folder).mkdir(parents=True, exist_ok=True)
    with Lock("dispatch"):
        fine = [attempt(tidy), attempt(lambda: recover_taken(conf))]
        for path in sorted(INBOX.glob("*.json")):
            # Ships first: the checkout must start from the main that they make.
            fine += [attempt(lambda: retry_auto_ships(conf)), attempt(lambda: handle_request(path, conf))]
        fine.append(attempt(lambda: retry_auto_ships(conf)))
    return 0 if all(fine) else 1


def agent_db(args: list[str]) -> None:
    allowed = {"pending": 0, "marks": 1, "feed": 2}
    if args and args[0] == "set" and len(args) in (3, 4):
        req = running_request()
        rows = {str(m["push_id"]) for m in req.get("marks") or [] if "push_id" in m}
        if args[1] not in rows and req.get("window"):
            rows |= {str(r["id"]) for r in review_cli("feed", req["window"]["from"], req["window"]["to"])}
        if args[1] not in rows:
            raise SystemExit(f"feed entry {args[1]} is outside the window of this request")
    elif not args or allowed.get(args[0]) != len(args) - 1:
        raise SystemExit("usage: db pending | marks <id> | feed <from> <to> | set <push id> <verdict> [note]")
    print(json.dumps(review_cli(*args), ensure_ascii=False, indent=1))


def run_capped(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    """Keeps the end of the output: a container can print more than root has memory."""
    tails = [b"", b""]

    def keep(i, pipe):
        while chunk := pipe.read1(1 << 16):
            tails[i] = (tails[i] + chunk)[-OUTPUT_LIMIT:]

    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        readers = [threading.Thread(target=keep, args=a, daemon=True) for a in enumerate((proc.stdout, proc.stderr))]
        for r in readers:
            r.start()
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise
        finally:
            for r in readers:
                r.join(10)
    return subprocess.CompletedProcess(cmd, proc.returncode, *(t.decode(errors="replace") for t in tails))


def in_image(tree: Path, cmd: list[str]) -> subprocess.CompletedProcess:
    """Runs code the agent wrote. The daemon owns the container: no limit of our unit reaches it, only these."""
    name = f"airdanger-review-{uuid.uuid4().hex[:12]}"
    try:
        return run_capped(["docker", "run", "--rm", "--name", name, "--network", "none", "--log-driver", "none",
                           "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                           "--memory", "2g", "--cpus", "2", "--pids-limit", "256",
                           "-e", "LOG_LEVEL=CRITICAL", "-v", f"{tree}:/src:ro", "-w", "/src", IMAGE,
                           "timeout", "--kill-after=10", str(IMAGE_SEC), *cmd], timeout=IMAGE_SEC + 60)
    except subprocess.TimeoutExpired:
        docker("rm", "-f", name, check=False)
        return subprocess.CompletedProcess(cmd, 124, "", "timed out")


def unpack(cmd: list[str], env: dict, dest: Path) -> set[str]:
    """Extracts the tar that cmd prints. Plain files only, never outside dest: the agent decides what is in its tar."""
    written, size = set(), 0
    with tempfile.TemporaryFile() as errors, \
            subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors) as proc:
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
                for member in tar:
                    parts = [p for p in member.name.split("/") if p not in ("", ".")]
                    if not member.isreg() or not parts:
                        continue
                    size += member.size
                    if ".." in parts or size > TREE_LIMIT:
                        raise ValueError(f"{member.name[:100]}: a path outside the tree, or more than 1 GB in all")
                    target = dest.joinpath(*parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.unlink(missing_ok=True)
                    with open(target, "wb") as fh:
                        shutil.copyfileobj(tar.extractfile(member), fh)
                    target.chmod(0o755 if member.mode & 0o100 else 0o644)
                    written.add("/".join(parts))
            while proc.stdout.read(1 << 16):
                pass
        except BaseException:
            proc.kill()
            raise
        rc = proc.wait()
        errors.seek(0)
        if rc not in (0, 1):  # GNU tar's 1: a file changed while it was read
            raise subprocess.CalledProcessError(rc, cmd[:1], stderr=errors.read()[-2000:])
    return written


def export(commit: str, dest: Path) -> set[str]:
    return unpack(["git", "-C", str(MIRROR), "archive", "--format=tar", commit], GIT_ENV, dest)


def export_checkout(dest: Path) -> None:
    """The agent's working tree with untracked and ignored files: its fetched posts sit in .review/."""
    unpack([*AS_AGENT, "tar", "-c", "--exclude=./.git", "-C", str(CHECKOUT), "."], agent_env(), dest)


def agent_test(modules: list[str]) -> int:
    if any(not re.fullmatch(r"test_[a-z_]+", m) for m in modules):
        raise SystemExit("modules look like test_name")
    with scratch_tree("test") as tree:
        export_checkout(tree)
        result = in_image(tree, ["python", "tools/run_tests.py", *modules])
    print(result.stdout[-20000:], result.stderr[-5000:], sep="\n")
    return result.returncode


def agent_py(script: str) -> int:
    name = os.path.normpath(script[len(f"{CHECKOUT}/"):] if script.startswith(f"{CHECKOUT}/") else script)
    with scratch_tree("py") as tree:
        export_checkout(tree)
        if name.startswith(("/", "..")) or not (tree / name).is_file():
            raise SystemExit("the script must be a file inside the checkout")
        result = in_image(tree, ["python", f"./{name}"])
    print(result.stdout[-50000:], result.stderr[-5000:], sep="\n")
    return result.returncode


def summary_of(rid: str) -> str:
    path = OUT / f"{rid}.md"
    text = as_agent(["head", "-c", "120000", str(path)], check=False, timeout=30).stdout
    if not text.strip():
        raise SystemExit(f"write the summary to {path} first")
    return text[:60000].replace("🔧", "▫️")  # only root's own line may look like root's


def changed_files(base: str, head: str) -> dict[str, str]:
    """Name -> git's mode after the change, 000000 for a deleted file. A rename is a deletion and a new file."""
    fields = git("diff-tree", "-r", "-z", "--raw", "--no-renames", base, head).stdout.split("\0")
    return {name: meta.split()[1] for meta, name in zip(fields[::2], fields[1::2])}


def outside(files: dict[str, str]) -> list[str]:
    """Not on the list, or not a plain file (a link, a submodule)."""
    return [f for f, mode in files.items()
            if not SHIP_ALLOWED.fullmatch(f) or mode not in ("000000", "100644", "100755")]


def golden_rows(commit: str) -> list[bytes]:
    blob = git("cat-file", "blob", f"{commit}:{GOLDEN}", encoding=None, errors=None).stdout
    with gzip.GzipFile(fileobj=io.BytesIO(blob)) as fh:
        data = fh.read(GOLDEN_LIMIT + 1)
    if len(data) > GOLDEN_LIMIT:
        raise ValueError("the golden set unpacks to more than 200 MB")
    return data.splitlines()


def golden_error(rows: list[bytes]) -> str:
    seen, last = set(), None
    for number, raw in enumerate(rows, 1):
        try:
            row = json.loads(raw)
            key = (row["t"], row["c"], row["i"])
            fine = (set(row) == set("citxv") and row["v"] in ("n", "w", "s", "c") and isinstance(row["i"], int)
                    and isinstance(row["c"], str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", row["t"]))
        except (ValueError, KeyError, TypeError, RecursionError):
            fine = False
        if not fine:
            return f"line {number} is not a post"
        if key[1:] in seen:
            return f"line {number} repeats {key[1]} {key[2]}"
        if last and key < last:
            return f"line {number} is out of order (sort by t, c, i)"
        seen.add(key[1:])
        last = key
    return ""


def not_only_new_posts(base: str, head: str) -> str:
    """Why a branch needs the owner's button whatever its summary says."""
    if changed_files(base, head) != {GOLDEN: "100644"}:
        return "меняется не только золотой набор"
    rows = golden_rows(head)
    if not set(golden_rows(base)) <= set(rows) or golden_error(rows):
        return "из золотого набора что-то убрано или изменено"
    return ""


def has_doubts(text: str) -> bool:
    lines = [line.strip(" *_#>\ufeff") for line in text.replace("\ufe0f", "").splitlines() if line.strip()]
    if not lines or not lines[0].startswith(NO_DOUBT) or "❓" in lines[0] or "❔" in lines[0]:
        return True
    # A question mark sign before the first word: "❓ …", "• ❓ …", "1. ❔ …".
    return any(sign in re.split(r"[^\W\d_]{2}", line, maxsplit=1)[0] for line in lines for sign in "❓❔")


def auto_ship_reason(req: dict, text: str, base: str, head: str) -> str:
    """Why a proposal waits for the owner's button; "" means it ships by itself."""
    why = not_only_new_posts(base, head)
    if why:
        return why
    if "marks" not in req:  # a remark on a review whose request is gone
        return "неизвестно, были ли в исходном запросе отметки"
    if req["marks"]:
        return "в запросе есть отметки «Неверно»"
    return "в отчёте есть сомнения" if has_doubts(text) else ""


def fetch_from_agent(branch: str) -> str:
    """The agent's branch in the mirror, under refs/incoming; the checkout is read by a process of the agent.

    --no-tags: a tag of the agent must not get into the mirror. file://: as a bare path a planted bundle would do.
    """
    incoming = f"refs/incoming/{branch}"
    git("update-ref", "-d", incoming, check=False)
    fetched = git("-c", "fetch.fsckObjects=true", "fetch", "-q", "--no-tags", "--no-recurse-submodules",
                  "--upload-pack", shlex.join([*AS_AGENT, "git-upload-pack"]), f"file://{CHECKOUT}",
                  f"+refs/heads/{branch}:{incoming}", check=False)
    head = rev(incoming)
    git("update-ref", "-d", incoming, check=False)
    if not head:
        raise SystemExit(f"no branch {branch} in the checkout: {fetched.stderr.strip()[-500:]}")
    return head


def tests_of(tree: Path) -> tuple[bool, str]:
    result = in_image(tree, ["python", "tools/run_tests.py"])
    last = (result.stdout.strip().splitlines() or [""])[-1]
    passed = result.returncode == 0 and re.fullmatch(r"\d+ passed, 0 failed", last)
    return bool(passed), last if passed else (result.stdout + result.stderr)[-5000:]


def agent_propose(rid: str) -> None:
    conf = settings()
    req = running_request(rid)
    base = req["base"]
    branch = (req.get("remark") or {}).get("branch") or f"review/{rid}"

    def ensure_open(state):
        status = state.get("proposals", {}).get(rid, {}).get("status")
        if status in ("shipping", "shipped", "included", "rolling back", "rolled back"):
            raise SystemExit(f"{rid} is already shipped or being shipped")

    ensure_open(load_state())
    text = summary_of(rid)
    if as_agent(["git", "-C", str(CHECKOUT), "status", "--porcelain", "--untracked-files=no"]).stdout.strip():
        raise SystemExit("commit everything first")
    head = fetch_from_agent(branch)
    if not is_ancestor(base, head):
        raise SystemExit(f"{branch} must be based on main as of the request ({base[:8]}): rebase it")
    if git("rev-list", "--merges", "-n", "1", f"{base}..{head}").stdout.strip():
        raise SystemExit(f"{branch} contains a merge: rebase it onto {base[:8]} instead")
    files = changed_files(base, head)
    if not files:
        raise SystemExit("nothing committed on the branch; use note instead")
    if outside(files):
        raise SystemExit("a review fix may not touch: " + ", ".join(outside(files)))
    if files.get(GOLDEN, "000000") != "000000":
        error = golden_error(golden_rows(head))
        if error and not golden_error(golden_rows(base)):
            raise SystemExit(f"{GOLDEN}: {error}")
    with scratch_tree("propose") as tree:
        export(head, tree)
        passed, tests = tests_of(tree)
    if not passed:
        raise SystemExit("tests fail on the committed branch:\n" + tests)
    git("update-ref", f"refs/heads/{branch}", head)
    git("push", "-q", "--force", "origin", f"{head}:refs/heads/{branch}")
    names = ", ".join(f"{f} (удалён)" if mode == "000000" else f for f, mode in files.items())
    why_wait = auto_ship_reason(req, text, base, head)
    msg = send_report(conf, f"🔧 Ветка {branch} ({head[:8]}), файлы: {names}. Тесты: {tests}.\n\n{text}",
                      proposal_buttons(rid, head), file_name=f"{rid}.md")

    def record(state):
        ensure_open(state)
        replaced = []
        for other, prop in state.setdefault("proposals", {}).items():
            same = prop.get("branch") == branch or other == (req.get("remark") or {}).get("for")
            if same and prop["status"] in ("proposed", "remarked"):
                prop["status"] = "superseded"
                replaced.append(prop.get("message_id"))
        state["proposals"][rid] = {
            "branch": branch, "head": head, "base": base, "message_id": msg["message_id"],
            "status": "proposed", "files": list(files), "auto": not why_wait, "auto_retry": not why_wait,
        }
        state.setdefault("reported", {})[rid] = msg["message_id"]
        return [m for m in replaced if m]

    for message_id in edit_state(record):
        set_status(conf, message_id, "↪️ Есть новый отчёт по этой ветке, он ниже.")
    if why_wait:
        print(f"sent for the owner's decision ({why_wait}): message {msg['message_id']}")
    else:
        print(f"no doubts and data only: ships by itself when this session ends, the result goes to Telegram "
              f"(message {msg['message_id']})")


def agent_note(rid: str) -> None:
    conf = settings()
    remark = running_request(rid).get("remark") or {}
    msg = send_report(conf, summary_of(rid), file_name=f"{rid}.md",
                      buttons=[[{"text": "✍️ Замечание", "callback_data": f"remark:{rid}"}]])
    edit_state(lambda st: st.setdefault("reported", {}).__setitem__(rid, msg["message_id"]))
    print(f"sent: message {msg['message_id']}")
    if remark:
        reopen(remark["for"], conf, "💬 Агент ответил на замечание ниже, предложение остаётся в силе.")


def agent(args: list[str]) -> int:
    cmd, rest = (args[0], args[1:]) if args else ("", [])
    signal.alarm(AGENT_COMMAND_SEC)  # a checkout made to stall root must not hold dispatch
    try:
        if cmd == "db":
            agent_db(rest)
            return 0
        if cmd in ("propose", "note") and len(rest) == 1 and REQUEST_ID.fullmatch(rest[0]):
            with Lock("agent", wait=60):
                (agent_propose if cmd == "propose" else agent_note)(rest[0])
            return 0
        if cmd == "test" or cmd == "py" and len(rest) == 1:
            with Lock("agent", wait=60):
                running_request()
                return agent_test(rest) if cmd == "test" else agent_py(rest[0])
    except Busy:
        raise SystemExit("another airdanger-review command is still running: wait for it, one at a time") from None
    except Exception as e:
        raise SystemExit(f"{cmd} failed: {reason(e)}") from e
    finally:
        signal.alarm(0)
    raise SystemExit(__doc__)


class Cloudflare:
    def __init__(self, conf: dict) -> None:
        self.token = conf["CLOUDFLARE_API_TOKEN"]
        self.base = (f"https://api.cloudflare.com/client/v4/accounts/{conf['CLOUDFLARE_ACCOUNT_ID']}"
                     f"/workers/scripts/{BRAIN}")

    def call(self, method: str, path: str = "", data: bytes | None = None,
             content_type: str = "application/json", raw: bool = False):
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": content_type})
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                body = resp.read()
                if raw:
                    return resp.headers.get("Content-Type", ""), body
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Cloudflare {method} {path}: {e.code} {e.read()[:300].decode(errors='replace')}") from e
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


def brain_of(commit: str) -> dict[str, str]:
    with scratch_tree("brain") as tree:
        export(commit, tree)
        return brain_files(tree)


def brain_diff(files: dict[str, str], live: dict[str, str]) -> list[str]:
    """kyiv_tzif.py does not count: it depends on the machine that built it."""
    modules = {n for n in live if n.startswith(("app/", "custom_components/"))}
    return sorted(n for n in (files.keys() | modules) - {TZIF} if files.get(n) != live.get(n))


def put_brain(cf: Cloudflare, files: dict[str, str], live: dict[str, str], previous: str) -> str:
    """Uploads, reads back and returns the new version id. On any failure the previous version serves again."""
    files = {**files, TZIF: live.get(TZIF, files[TZIF])}
    try:
        cf.upload(files)
        after = cf.modules()
        wrong = sorted(n for n, text in files.items() if after.get(n) != text)
        if wrong:
            raise RuntimeError("the code read back from Cloudflare differs: " + ", ".join(wrong[:5]))
        for wait in VERSION_WAITS:  # the answer to an upload names no version, and the list may lag
            time.sleep(wait)
            version = cf.current_version()
            if version != previous:
                return version
        raise RuntimeError("Cloudflare still lists the previous version after the upload")
    except Exception:
        cf.deploy_version(previous)
        raise


def recent_alert(now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    rows = review_cli("feed", (now - NO_SHIP_AFTER_ALERT).isoformat(), now.isoformat())
    return any(r["type"] != "all_clear" for r in rows)


def export_live(commit: str) -> None:
    """Makes the live copy equal to the commit, except for what deploy.sh keeps there too (.env is not in git)."""
    if not LIVE_COPY.is_dir():
        raise RuntimeError(f"{LIVE_COPY} is missing")
    tracked = export(commit, LIVE_COPY)
    for folder, dirs, names in os.walk(LIVE_COPY):
        where = os.path.relpath(folder, LIVE_COPY)
        dirs[:] = [d for d in dirs if d not in (".git", ".venv", "__pycache__")
                   and os.path.join(where, d) not in ("edge/node_modules", "edge/dist")]
        for name in names:
            if os.path.normpath(os.path.join(where, name)) not in tracked and not name.startswith(".env"):
                os.unlink(os.path.join(folder, name))


def ship(rid: str, conf: dict, auto: bool = False) -> str:
    """Callers hold Lock("ship"). Whatever fails before main is pushed leaves the brain as it was."""
    prop = proposal(rid)
    if unsettled():
        raise RuntimeError(f"сначала нужно уладить прерванную выкладку {unsettled()[0]}, пробую каждые 5 минут")
    if recent_alert():
        raise Paused
    fetch_origin()
    main, head = rev(MAIN), prop["head"]
    if main != prop["base"]:
        raise Refused("main изменился после предложения. Нажми «Замечание» с текстом «перебазируй» — "
                      "агент обновит ветку.")
    published = rev(f"refs/remotes/origin/{prop['branch']}")
    if published != head:
        raise Refused("Ветка изменилась после предложения, не выкладываю." if published else
                      "Ветку предложения удалили на GitHub, не выкладываю. Если она нужна, нажми «Замечание» "
                      "с текстом «предложи ещё раз».")
    forbidden = outside(changed_files(main, head))
    if forbidden:
        raise Refused("Изменения вне разрешённых файлов: " + ", ".join(forbidden))
    why = not_only_new_posts(main, head) if auto else ""
    if why:
        raise Refused(f"Сам не выкладываю: {why}.")
    cf = Cloudflare(conf)
    live = cf.modules()
    drift = brain_diff(brain_of(main), live)
    if drift:
        raise Refused("В Cloudflare сейчас не то, что в main (" + ", ".join(drift[:5]) +
                      ") — кто-то выкладывал руками. Не выкладываю, нужно разобраться.")
    with scratch_tree("ship") as tree:
        export(head, tree)
        passed, tests = tests_of(tree)
        if not passed:
            raise Refused("Тесты падают, не выкладываю:\n" + tests[-1000:])
        files = brain_files(tree)
    brain_changed = bool(brain_diff(files, live))
    if auto and brain_changed:
        raise Refused("Сам не выкладываю: меняется детектор.")
    if recent_alert():  # the tests took minutes
        raise Paused
    previous = cf.current_version()

    def begin(state):
        now = state["proposals"][rid]
        if now["status"] != "proposed" or now["head"] != head:
            raise Refused("Предложение изменилось, пока я его проверял.")
        now.update(status="shipping", previous_version=previous, previous_main=main, version=None)

    edit_state(begin)
    try:
        version = put_brain(cf, files, live, previous) if brain_changed else previous
        update_proposal(rid, version=version)
        git("push", "-q", "origin", f"{head}:refs/heads/main")
    except Exception as e:
        log(f"{rid}: ship failed:", repr(e), reason(e))
        try:
            settle(rid, conf)
        except Exception as e2:  # stays "shipping": finish_interrupted tries again
            log(f"{rid}: not settled yet:", repr(e2), reason(e2))
        if proposal(rid)["status"] != "shipped":
            raise
    return shipped(rid)


def settle(rid: str, conf: dict) -> str:
    """Finds out how far an interrupted ship got, and finishes or undoes it. Callers hold Lock("ship").

    Returns what an undone ship left behind, in words for the owner.
    """
    prop = proposal(rid)
    head, previous, version = prop["head"], prop["previous_version"], prop.get("version")
    cf = Cloudflare(conf)
    try:
        fetch_origin()
        landed = is_ancestor(head, MAIN)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        landed = None
    current = cf.current_version()
    if landed:
        if version and current == previous != version:
            cf.deploy_version(version)
        update_proposal(rid, status="shipped", version=version or current)
        return ""
    note = "main и brain прежние."
    if current != previous:
        if current == version or not brain_diff(brain_of(head), cf.modules()):
            cf.deploy_version(previous)
        else:  # neither the id nor the code is ours
            note = "main прежний. В Cloudflare тем временем выложили другой brain, его не трогал."
    if landed is None:
        raise RuntimeError("GitHub does not say whether main moved")
    update_proposal(rid, status="proposed")
    return note


def shipped(rid: str) -> str:
    """After the push nothing may fail the ship any more: the rest are warnings."""
    prop = proposal(rid)
    head, previous, version = prop["head"], prop["previous_version"], prop["version"]
    what = "только тесты/данные, brain без изменений" if version == previous else \
        f"brain {version[:8]} (был {previous[:8]})"
    result = f"✅ Выложено: main {head[:8]}, {what}."
    update_proposal(rid, status="shipped", result=result, shipped_at=datetime.now(timezone.utc).isoformat())
    return result + live_copy_warning(head)


def live_copy_warning(commit: str) -> str:
    try:
        export_live(commit)
        return ""
    except Exception as e:
        log("live copy:", repr(e))
        return f"\n⚠️ Копия {LIVE_COPY} не обновилась: {reason(e)}"


DISK_FULL = ("⚠️ На minipc кончилось место на диске: разборы и выкладки стоят. "
             "Освободи место, дальше они пойдут сами.")
INTERRUPTED = ("⚠️ Выкладка оборвалась, а Cloudflare или GitHub не отвечает. "
               "Проверяю каждые 5 минут и сам доделаю или верну как было.")


def unsettled() -> list[str]:
    return [rid for rid, p in load_state().get("proposals", {}).items() if p["status"] in UNSETTLED]


def finish_interrupted(conf: dict) -> None:
    """Ships and rollbacks that a power cut, a restart or a dead network cut short. Callers hold Lock("ship")."""
    for rid, prop in load_state().get("proposals", {}).items():
        if prop["status"] not in UNSETTLED and not prop.get("working"):
            continue
        try:
            if prop["status"] == "shipping":
                note = settle(rid, conf)
                text = shipped(rid) if proposal(rid)["status"] == "shipped" else \
                    f"❌ Выкладка оборвалась на середине. {note} Можно нажать «Выложить» ещё раз."
            elif prop["status"] == "rolling back":
                text = rollback(rid, conf)
            elif prop["status"] == "proposed":
                text = "❌ Выкладка оборвалась, ничего не изменилось. Можно нажать «Выложить» ещё раз."
            else:
                text = prop.get("result", "")
                if prop["status"] == "shipped" and prop["working"] == "rollback":
                    text += "\n❌ Откат оборвался, ничего не изменилось. Можно нажать «Откатить» ещё раз."
                commit = prop["head"] if prop["status"] == "shipped" else prop.get("rollback_commit")
                if commit == rev(MAIN):
                    text += live_copy_warning(commit)
            if proposal(rid)["status"] not in UNSETTLED:
                set_status(conf, prop["message_id"], text, buttons_for(rid))
                update_proposal(rid, working="")
        except Exception as e:
            log(f"{rid}: still {prop['status']}:", repr(e), reason(e))


def ship_and_report(rid: str, conf: dict, msg_id: int, auto: bool = False) -> str:
    """Callers hold Lock("ship") and have called finish_interrupted."""
    tries = proposal(rid).get("tries", 0) + 1
    update_proposal(rid, tries=tries, working="ship")  # until the owner has the result with its buttons
    if not auto or tries == 1:
        set_status(conf, msg_id, "🤖 Сомнений нет, меняются только данные — выкладываю сам…" if auto
                   else "⏳ Выкладываю…")
    retry = False
    try:
        status = ship(rid, conf, auto)
        attempt(lambda: close_included(rid, conf))
    except Paused:
        retry = bool(proposal(rid).get("auto"))
        status = PAUSED + (" Выложу сам, когда пройдёт час без сработок (или нажми «Выложить»)." if retry
                           else " Нажми ещё раз позже.")
    except Refused as e:
        status = f"❌ {e}"
    except Exception as e:
        retry = auto and tries < AUTO_SHIP_TRIES
        status = f"❌ Выкладка не прошла, всё осталось как было: {reason(e)}"
        if retry:
            status += "\nПопробую ещё раз сам."
        if proposal(rid)["status"] == "shipping":
            status = f"{INTERRUPTED}\n{reason(e)}"
    update_proposal(rid, auto_retry=retry)
    set_status(conf, msg_id, status, buttons_for(rid))
    update_proposal(rid, working="")
    if proposal(rid)["status"] == "shipped":
        attempt(drop_branches)
    return status


def retry_auto_ships(conf: dict) -> None:
    for rid, prop in load_state().get("proposals", {}).items():
        if prop.get("status") == "proposed" and prop.get("auto_retry"):
            with Lock("ship"):
                finish_interrupted(conf)
                prop = proposal(rid)
                if prop["status"] == "proposed" and prop.get("auto_retry"):
                    log(rid, ship_and_report(rid, conf, prop["message_id"], auto=True))


def close_included(rid: str, conf: dict) -> None:
    """Closes the open proposals that this ship already contains."""
    state = load_state()
    main = state["proposals"][rid]["head"]
    for other, prop in state["proposals"].items():
        if prop.get("status") != "proposed":
            continue
        included = is_ancestor(prop["head"], main)
        if not included and prop.get("files") == [GOLDEN] and rev(prop["head"]):
            included = set(golden_rows(prop["head"])) <= set(golden_rows(main))
        if included:
            update_proposal(other, status="included", included_in=rid)
            set_status(conf, prop["message_id"], f"✅ Уже выложено в составе {rid}.")


def drop_branches() -> None:
    """Deletes, here and on GitHub, the branches of finished proposals that nobody else has moved."""
    proposals = [p for p in load_state().get("proposals", {}).values() if p.get("branch")]
    in_use = {p["branch"] for p in proposals if p["status"] in OPEN}
    finished = {(p["branch"], p.get("head")) for p in proposals if p["branch"] not in in_use}
    refs = dict(line.split() for line in git("for-each-ref", "--format=%(refname) %(objectname)").stdout.splitlines())
    gone = sorted((b, sha) for b, sha in finished if refs.get(f"refs/remotes/origin/{b}") == sha)
    if gone:
        pushed = git("push", "-q", *(f"--force-with-lease=refs/heads/{b}:{sha}" for b, sha in gone), "origin",
                     *(f":refs/heads/{b}" for b, _ in gone), check=False)
        if pushed.returncode:
            log("branches not deleted on GitHub:", pushed.stderr.strip()[-500:])
    for branch in {b for b, _ in finished if f"refs/heads/{b}" in refs}:
        git("update-ref", "-d", f"refs/heads/{branch}", check=False)


def upload_brain() -> int:
    """A detector change pushed straight to main, uploaded with the checks and the undo of a ship."""
    conf = settings()
    with Lock("ship"):
        finish_interrupted(conf)
        if unsettled():
            raise SystemExit(f"{unsettled()[0]} was interrupted and is not settled yet: "
                             "see journalctl -u airdanger-review-marks")
        fetch_origin()
        main = rev(MAIN)
        cf = Cloudflare(conf)
        live, previous = cf.modules(), cf.current_version()
        with scratch_tree("upload") as tree:
            export(main, tree)
            files = brain_files(tree)
            changed = brain_diff(files, live)
            if not changed:
                print(f"Cloudflare already has the brain of main {main[:8]}, version {previous}: nothing to upload.")
                return 0
            print(f"main {main[:8]} differs from Cloudflare in: {', '.join(changed)}")
            if recent_alert():
                raise SystemExit("The detector fired within the last hour: not uploading during an attack.")
            passed, tests = tests_of(tree)
        if not passed:
            raise SystemExit("The tests fail, not uploading:\n" + tests)
        if recent_alert():
            raise SystemExit("The detector fired while the tests ran: not uploading during an attack.")
        previous = cf.current_version()
        print(f"Tests: {tests}. Previous version: {previous}", flush=True)
        try:
            version = put_brain(cf, files, live, previous)
        except Exception as e:
            raise SystemExit(f"Upload failed: {reason(e)}\nCheck that Cloudflare serves the previous version again: "
                             f"{previous}") from e
        print(f"Uploaded: version {version}, the previous one was {previous}.")
        warning = live_copy_warning(main)
        if warning:
            print(warning.strip(), file=sys.stderr)
    return 0


def rollback(rid: str, conf: dict) -> str:
    """Callers hold Lock("ship"). Safe to repeat: every step first looks whether it is done."""
    prop = proposal(rid)
    head, previous, version = prop["head"], prop["previous_version"], prop["version"]
    done, resumed = prop.get("result", ""), prop["status"] == "rolling back"

    def hand_over(status: str, text: str) -> str:
        """Ends a rollback that waited for a retry. A new message: nobody looks at the old one any more."""
        log(f"{rid}: the rollback ends as {status}: {text}")
        tell(conf, f"Откат разбора {rid}. {text}")
        update_proposal(rid, status=status, result=f"{done}\n{text}", working=True)
        return f"{done}\n{text}"

    try:
        fetch_origin()
        offline = ""
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        offline = reason(e)  # a bad detector has to go even when GitHub is down
    main, undo = rev(MAIN), prop.get("rollback_commit")
    main_moved = main not in (head, undo)
    cf = Cloudflare(conf)
    current = cf.current_version()
    if current not in (version, previous):
        if resumed:
            return hand_over("rolled back" if main == undo else "shipped",
                             "❌ Откат остановлен: в Cloudflare тем временем выложили другой brain, его не трогал. "
                             "Дальше вручную: приведи main к нужному детектору и выполни на minipc: "
                             f"sudo {LIB}/review_ops.py upload-brain")
        return f"{done}\n❌ После этой выкладки brain уже меняли — откат только вручную."
    if main_moved and not resumed:
        return f"{done}\n❌ После этой выкладки main уже изменился — откат только вручную."
    update_proposal(rid, status="rolling back")
    if current != previous:
        cf.deploy_version(previous)
    if main_moved:
        return hand_over("rolled back",
                         f"↩️ brain вернул на {previous[:8]}, а main тем временем изменили, его не трогал. Если код "
                         "детектора в нём ещё не вернули, верни вручную: до этого выкладки будут отказывать.")
    if not undo:
        undo = git("commit-tree", f"{prop['previous_main']}^{{tree}}", "-p", head, "-m",
                   f"Roll back review {rid}\n\nThe owner rolled back {head[:8]} from Telegram; "
                   f"the brain is back on version {previous[:8]}.").stdout.strip()
        update_proposal(rid, rollback_commit=undo)
    if main != undo:
        try:
            if offline:
                raise RuntimeError(offline)
            git("push", "-q", "origin", f"{undo}:refs/heads/main")
        except Exception as e:
            log(f"{rid}: rollback of main:", repr(e), reason(e))
            return (f"{done}\n↩️ brain вернул на {previous[:8]}, а main ещё нет: {reason(e)}\n"
                    "Доделаю сам, пробую каждые 5 минут (или нажми ещё раз).")
    result = f"{done}\n↩️ Откачено: brain {previous[:8]}, код как в {prop['previous_main'][:8]}."
    update_proposal(rid, status="rolled back", result=result)
    return result + live_copy_warning(undo)


OVER = {
    "shipped": "Это уже выложено.", "shipping": "Это уже выкладывается.", "closed": "Это предложение закрыто.",
    "superseded": "По этой ветке есть более новый отчёт.", "included": "Это уже выложено в составе другого разбора.",
    "remarked": "По этому предложению агент разбирает замечание, дождись ответа.",
    "rolling back": "Откат этой выкладки ещё идёт.", "rolled back": "Эту выкладку уже откатили.",
}


def why_stale(action: str, prop: dict, head: str, msg_id: int) -> str:
    """Why a pressed button no longer applies; "" when it does. Buttons sent by an older version carry no head."""
    if not prop:
        return "Не нашёл такого предложения."
    wanted = ("shipped", "rolling back") if action == "rollback" else ("proposed",)
    if prop["status"] not in wanted:
        return "Откатывать нечего." if prop["status"] in ("proposed", "closed") else \
            OVER.get(prop["status"], "Это предложение уже не актуально.")
    same = prop["head"].startswith(head) if head else prop.get("message_id") == msg_id
    if action != "rollback" and not same:
        return "Это старый отчёт, после него агент прислал новый. Кнопки — под новым."
    return ""


def handle_callback(cq: dict, conf: dict, seen=lambda: None) -> None:
    """Calls seen() once a restart would find the press in the state: until then Telegram has to send it again."""
    owner = str(conf["TELEGRAM_CHAT_ID"])
    action, rid, head = (cq.get("data", "").split(":") + ["", ""])[:3]
    known = {"ship": "Выкладываю…", "rollback": "Откатываю…", "close": "Закрываю…", "remark": ""}
    allowed = str(cq["from"]["id"]) == owner
    try:
        tg("answerCallbackQuery", conf, callback_query_id=cq["id"],
           text=known.get(action, "") if allowed else "Нет доступа")
    except Exception as e:  # "query is too old" after a downtime: the press still counts
        log("answerCallbackQuery failed:", e)
    if not allowed or action not in known or not REQUEST_ID.fullmatch(rid):
        return
    msg_id = cq["message"]["message_id"]
    if action == "remark":
        prompt = tg("sendMessage", conf, chat_id=owner,
                    text=f"✍️ Замечание к разбору {rid}: ответь на это сообщение текстом.",
                    reply_markup={"force_reply": True, "input_field_placeholder": "что поправить"})
        edit_state(lambda st: st.setdefault("remark_prompts", {}).__setitem__(
            str(prompt["message_id"]), {"rid": rid, "report": msg_id}))
        return
    with Lock("ship"):
        if action == "ship":
            finish_interrupted(conf)
        stale = why_stale(action, proposal(rid), head, msg_id)
        if stale:
            tell(conf, stale, reply_to=msg_id)
            return
        if action == "close":
            update_proposal(rid, status="closed", auto_retry=False)
            set_status(conf, msg_id, "✖️ Закрыто без выкладки.")
            attempt(drop_branches)
            return
        update_proposal(rid, working=action)
        seen()
        if action == "ship":
            ship_and_report(rid, conf, msg_id)
        else:
            try:
                status = rollback(rid, conf)
            except Exception as e:
                status = f"{proposal(rid).get('result', '')}\n❌ Откат не прошёл: {reason(e)}"
                if proposal(rid)["status"] == "rolling back":
                    status += "\nПробую сам каждые 5 минут (или нажми ещё раз)."
            set_status(conf, msg_id, status, buttons_for(rid))
            update_proposal(rid, working="")
            attempt(drop_branches)


HOW_TO_REMARK = ("Не понял, к какому разбору это. Ответь (reply) на отчёт или на «✍️ Замечание…», "
                 "или нажми «✍️ Замечание» под отчётом.")


def remark_target(state: dict, reply_to: str) -> tuple[str | None, int | None]:
    prompt = state.get("remark_prompts", {}).get(reply_to)
    if prompt:
        return prompt["rid"], prompt["report"]
    sent = [*state.get("reported", {}).items(),
            *((rid, p.get("message_id")) for rid, p in state.get("proposals", {}).items())]
    return next(((rid, message_id) for rid, message_id in sent if str(message_id) == reply_to), (None, None))


def newest_on_branch(state: dict, rid: str) -> str:
    proposals = state.get("proposals", {})
    prop = proposals.get(rid)
    if not prop or prop["status"] != "superseded":
        return rid
    newer = sorted(r for r, p in proposals.items() if p.get("branch") == prop["branch"] and r > rid)
    return newer[-1] if newer else rid


def remark_request(rid: str, branch: str | None, text: str) -> dict:
    """With the marks and the window of the review it is about: they bind this session too."""
    path = request_path(rid)
    original = json.loads(path.read_text(encoding="utf-8")) if path else {}
    return {"id": new_request_id("remark"), "kind": "remark", "created_at": datetime.now(timezone.utc).isoformat(),
            "remark": {"for": rid, "branch": branch, "text": text[:4000]},
            **{key: original[key] for key in ("window", "marks") if key in original}}


def handle_message(msg: dict, conf: dict) -> None:
    owner = str(conf["TELEGRAM_CHAT_ID"])
    if str(msg.get("chat", {}).get("id")) != owner:
        return
    reply_to = str((msg.get("reply_to_message") or {}).get("message_id", ""))

    def answer(text: str) -> None:
        tell(conf, text, reply_to=msg["message_id"])

    if not msg.get("text"):
        answer("Пока понимаю только текст.")
        return
    state = load_state()
    rid, report = remark_target(state, reply_to)
    if not rid:
        answer(HOW_TO_REMARK)
        return
    rid = newest_on_branch(state, rid)
    prop = state.get("proposals", {}).get(rid, {})
    pending = prop.get("status") in ("proposed", "remarked")
    req = remark_request(rid, prop["branch"] if pending else None, msg["text"])

    def mark(state):
        now = state.get("proposals", {}).get(rid, {})
        if now.get("status") in ("proposed", "remarked"):
            now.update(status="remarked", auto_retry=False)

    write_request(req)
    edit_state(mark)
    if pending:
        set_status(conf, prop.get("message_id", report), f"✍️ Замечание передано агенту ({req['id']}).")
    answer(f"✍️ Принял, передал агенту ({req['id']}) к разбору {rid}.")


def handle_update(update: dict, conf: dict) -> None:
    def seen():
        attempt(lambda: edit_state(lambda st: st.__setitem__("offset", update["update_id"] + 1)))

    try:
        if "callback_query" in update:
            handle_callback(update["callback_query"], conf, seen)
        elif "message" in update:
            handle_message(update["message"], conf)
    except Exception as e:
        log("update failed:", repr(e), reason(e))
        tell(conf, f"⚠️ Не получилось: {reason(e)}")
    seen()


def bot() -> None:
    conf = settings()
    with Lock("ship"):
        finish_interrupted(conf)
    offset = load_state().get("offset")
    while True:
        try:
            updates = tg("getUpdates", conf, http_timeout=70, offset=offset, timeout=50,
                         allowed_updates=["callback_query", "message"])
        except Exception as e:
            log("getUpdates failed:", e)
            time.sleep(10)
            continue
        flush_outbox(conf)
        for update in updates:
            offset = update["update_id"] + 1
            handle_update(update, conf)


def every_five_minutes() -> int:
    """Independent steps: a database that is down must not keep an interrupted ship from being settled."""
    conf = settings()

    def settle_all():
        with Lock("ship"):
            finish_interrupted(conf)

    def when_idle():
        with contextlib.suppress(Busy), Lock("dispatch", wait=0):  # dispatch does both itself
            recover_taken(conf)
            retry_auto_ships(conf)

    steps = (settle_all, release_retries, lambda: [log("queued", r) for r in enqueue_marks()], when_idle)
    return 0 if all([attempt(step) for step in steps]) else 1


def main(argv: list[str]) -> int:
    os.umask(0o022)
    cmd, rest = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "agent":
        return agent(rest)
    if cmd == "enqueue-marks":
        return every_five_minutes()
    if cmd == "enqueue-daily":
        return enqueue_daily_or_report()
    if cmd == "upload-brain":
        return upload_brain()
    if cmd == "dispatch":
        return dispatch()
    if cmd == "bot":
        bot()
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
