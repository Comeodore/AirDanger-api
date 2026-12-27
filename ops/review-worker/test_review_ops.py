"""Offline tests for review_ops (stdlib only): python3 test_review_ops.py

GitHub, the mirror, the live copy and the agent's home are real folders with real git; Docker, Telegram,
Cloudflare and Claude Code are faked in World.
"""
import atexit
import contextlib
import copy
import gzip
import hashlib
import io
import json
import multiprocessing
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
TMP = Path(tempfile.mkdtemp(prefix="review-ops-test-")).resolve()
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
GIT_ITSELF = subprocess.run(["git", "--exec-path"], capture_output=True, text=True).stdout.strip()  # not Apple's wrapper
os.environ.update(REVIEW_ROOT=str(TMP / "unused"), GIT_CONFIG_GLOBAL="/dev/null", TMPDIR=str(TMP),
                  PATH=f"{GIT_ITSELF}:{os.environ['PATH']}")
tempfile.tempdir = None
import review_ops as ops  # noqa: E402

NOW = datetime(2026, 12, 17, 9, 30, tzinfo=timezone.utc)
OWNER = "1001"
CONF = {"TELEGRAM_BOT_TOKEN": "x", "TELEGRAM_CHAT_ID": OWNER}
REAL = {name: getattr(ops, name) for name in (
    "stop_agent", "Lock", "tidy", "LIB",
    "tg", "tg_document", "telegram", "Cloudflare", "git", "as_agent", "in_image", "write_atomic", "ship", "start_session", "export_live", "run_capped")}
NETWORK_DOWN = urllib.error.URLError("network is unreachable")
SHIP, REMARK, CLOSE, ROLLBACK = "✅ Выложить", "✍️ Замечание", "✖️ Закрыть без выкладки", "↩️ Откатить"
CLEAR, DOUBT = "✅ Сомнений нет. Дейли.", "❓ Есть вопросы.\n❓ так ли это?"


WORKERS = min(8, os.cpu_count() or 1)


class PowerCut(BaseException):
    """Not an Exception: no handler of the worker runs, only what is on disk stays."""


def sh(*cmd, check=True, **kwargs):
    done = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, **kwargs)
    if check and done.returncode:
        raise AssertionError(f"{cmd}: {done.stderr}")
    return done.stdout.strip()


def git(repo, *args, **kwargs):
    return sh("git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", *args, **kwargs)


def post(number, verdict="n"):
    row = {"c": "kpszsu", "i": number, "t": f"2026-12-01T00:{number:02d}:00+00:00", "x": "💣 КАБи", "v": verdict}
    return json.dumps(row, ensure_ascii=False).encode()


def write_golden(repo, rows):
    path = Path(repo) / ops.GOLDEN
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(b"\n".join(rows) + b"\n", mtime=0))


def template():
    """GitHub and root's clone as install.sh leaves them; every World starts as a copy."""
    base = TMP / "template"
    if not base.exists():
        seed = base / "seed"
        for name, text in {"app/danger_service.py": "VERSION = 'old'\n", "app/geo.py": "G = 1\n",
                           "app/api.py": "api = 1\n" * 30, "deploy.sh": "echo deploy\n" * 30,
                           "tests/test_channels.py": "x = 1\n"}.items():
            (seed / name).parent.mkdir(parents=True, exist_ok=True)
            (seed / name).write_text(text)
        write_golden(seed, [post(1), post(2, "w")])
        sh("git", "init", "-q", "-b", "main", seed)
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "base")
        sh("git", "clone", "-q", "--bare", seed, base / "github.git")
        sh("git", "clone", "-q", base / "github.git", base / "root/repo")
        shutil.rmtree(seed)
    return base


class FakeCloudflare:
    def __init__(self, files):
        self.versions = [("00000001-v", files)]

    def modules(self):
        return dict(self.versions[0][1])

    def current_version(self):
        return self.versions[0][0]

    def upload(self, files):
        self.versions.insert(0, (f"{len(self.versions) + 1:08d}-v", dict(files)))

    def deploy_version(self, version):
        self.versions.insert(0, (version, dict(self.versions)[version]))


class Faults:
    """Every call that leaves the process goes through here and can fail or lose power at a chosen step."""

    def __init__(self):
        self.steps, self.counted, self.plan, self.down = [], [], None, set()

    @contextlib.contextmanager
    def during(self, plan):
        self.steps, self.plan = [], plan
        with contextlib.suppress(PowerCut):
            yield
        self.counted, self.plan = self.steps[:], None

    def wrap(self, name, call):
        def wrapped(*args, **kwargs):
            label = f"{name} {args[0]}" if name == "git" else name
            if name == "git" and args[0] not in ("fetch", "push"):
                return call(*args, **kwargs)
            self.steps.append(label)
            number, when, error = self.plan or (0, "", None)
            hit = len(self.steps) == number or when == "down" and len(self.steps) >= number > 0
            if name == "disk" and not isinstance(error, PowerCut):
                hit = False
            if hit and when != "after" or label in self.down:
                return self.fail(name, error or NETWORK_DOWN, kwargs)
            result = call(*args, **kwargs)
            return self.fail(name, error, kwargs) if hit else result
        return wrapped

    @staticmethod
    def fail(name, error, kwargs):
        if name in ("git", "as agent") and not isinstance(error, PowerCut):
            failed = subprocess.CompletedProcess(["git"], 128, "", "fatal: could not read from remote")
            if kwargs.get("check", True):
                raise subprocess.CalledProcessError(128, ["git"], stderr=failed.stderr)
            return failed
        raise error


WATCHED = []


def watch_opens(event, args):
    """Root-side code must not touch a path in the agent's home: the agent decides what lies there."""
    if WATCHED and event in ("open", "os.listdir", "os.scandir", "os.rename", "os.remove", "os.mkdir", "os.chmod",
                             "os.chown", "os.symlink", "shutil.rmtree", "shutil.move", "shutil.copyfile"):
        for arg in args[:2]:
            if isinstance(arg, (str, bytes, os.PathLike)) and os.fsdecode(arg).startswith(WATCHED[-1].home_text):
                WATCHED[-1].touched.append((event, os.fsdecode(arg)))
    if WATCHED and event == "subprocess.Popen":
        command = [str(a) for a in args[1]]
        inside = any(WATCHED[-1].home_text in a for a in command)
        if inside and command[:2] != ops.AS_AGENT and "--upload-pack" not in command:
            WATCHED[-1].touched.append((event, " ".join(command)))


sys.addaudithook(watch_opens)


class World:
    def __init__(self, source=None):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        shutil.copytree(source or template(), self.dir, dirs_exist_ok=True, ignore=shutil.ignore_patterns("home"))
        self.github, root, home = self.dir / "github.git", self.dir / "root", self.dir / "home"
        git(root / "repo", "remote", "set-url", "origin", self.github)
        ops.ROOT, ops.INBOX, ops.STATE, ops.MIRROR = root, root / "inbox", root / "state.json", root / "repo"
        ops.AGENT_HOME, ops.CHECKOUT, ops.OUT = home, home / "airdanger-api", home / "out"
        ops.LIVE_COPY = self.dir / "live"
        for folder in (ops.INBOX, home, ops.LIVE_COPY):
            folder.mkdir(exist_ok=True)
        self.home_text = str(home)
        (ops.LIVE_COPY / ".env").write_text("SECRET=1\n")
        (root / "claude.env").write_text("CLAUDE_CODE_OAUTH_TOKEN=token\n")
        self.limits, self.touched, self.sessions, self.agent, self.transcript, self.exit = [], [], [], None, "", 0
        self.messages, self.documents, self.answers, self.refuse = {}, [], [], lambda method, params: None
        self.next_message = 100
        self.pending, self.taken, self.verdicts, self.feed = [], [], [], []
        self.tests, self.images = (0, "9 passed, 0 failed\n"), []
        self.faults = Faults()
        self.cloudflare = FakeCloudflare({"app/danger_service.py": "VERSION = 'old'\n", "app/geo.py": "G = 1\n",
                                          "kyiv_tzif.py": "tz of the last uploader"})
        for name in ("modules", "current_version", "upload", "deploy_version"):
            setattr(self.cloudflare, name, self.faults.wrap(name, getattr(self.cloudflare, name)))
        ops.AS_AGENT = ["env", "AS_AGENT=1"]
        ops.TG_WAITS, ops.VERSION_WAITS = (0,), (0, 0)
        ops.DISK_FULL_TOLD = self.dir / "disk-full"
        ops.settings = lambda: CONF
        ops.stop_agent = ops.firewall = lambda: None
        ops.Cloudflare = lambda conf: self.cloudflare
        ops.telegram = self.faults.wrap("telegram", self.telegram)
        ops.docker = self.faults.wrap("docker", self.docker)
        ops.in_image = self.faults.wrap("image", self.image)
        ops.start_session = self.faults.wrap("session", self.session)
        ops.git = self.faults.wrap("git", REAL["git"])
        ops.as_agent = self.faults.wrap("as agent", REAL["as_agent"])
        ops.write_atomic = self.faults.wrap("disk", REAL["write_atomic"])
        ops.export_live = self.faults.wrap("live copy", REAL["export_live"])
        for name in ("tg", "tg_document", "ship", "Lock", "tidy", "LIB"):
            setattr(ops, name, REAL[name])
        WATCHED[:] = [self]

    def copy(self):
        other = World(self.dir)
        other.messages, other.next_message = copy.deepcopy(self.messages), self.next_message
        other.cloudflare.versions = copy.deepcopy(self.cloudflare.versions)
        return other

    def telegram(self, conf, method, data, content_type, http_timeout):
        if method == "sendDocument":
            self.documents.append(data)
            return {"message_id": 0}
        params = json.loads(data)
        problem = self.refuse(method, params)
        if problem:
            raise ops.TelegramError(method, problem)
        if method == "answerCallbackQuery":
            self.answers.append(params.get("text", ""))
            return True
        number = params.get("message_id")
        if method == "sendMessage":
            number = self.next_message = self.next_message + 1
        elif number not in self.messages:
            raise ops.TelegramError(method, {"error_code": 400, "description": "message to edit not found"})
        assert 0 < len(params["text"].encode("utf-16-le")) // 2 <= 4096
        keyboard = params.get("reply_markup", {}).get("inline_keyboard", [])
        self.messages[number] = {"text": params["text"], "buttons": {b["text"]: b["callback_data"] for r in keyboard
                                                                     for b in r}}
        return {"message_id": number}

    def docker(self, *args, check=True):
        command, params = args[5], args[6:]
        if command == "pending":
            left = [[m for m in group if m["id"] not in self.taken] for group in self.pending]
            out = [group for group in left if group]
        elif command == "take":
            fresh = [int(i) for i in params[1:] if int(i) not in self.taken]
            self.taken += fresh
            out = {"taken": len(fresh)}
        elif command == "set":
            self.verdicts.append(params)
            out = {"updated": 1}
        else:
            out = self.feed
        return subprocess.CompletedProcess(args, 0, json.dumps(out), "")

    def image(self, tree, cmd):
        self.images.append(cmd)
        if cmd[1] == "-c":
            files = {f"app/{p.name}": p.read_text() for p in (tree / "app").glob("*.py") if p.name != "api.py"}
            return subprocess.CompletedProcess(cmd, 0, json.dumps({**files, "kyiv_tzif.py": "tz of this image"}), "")
        if cmd[1] == "tools/run_tests.py":
            return subprocess.CompletedProcess(cmd, *self.tests, "")
        return subprocess.run([sys.executable, *cmd[1:]], cwd=tree, capture_output=True, text=True)

    def session(self, rid, limit, token):
        self.sessions.append(rid)
        self.limits.append(limit)
        (ops.ROOT / "runs").mkdir(exist_ok=True)
        (ops.ROOT / "runs" / f"{rid}.jsonl").write_text(self.transcript)
        WATCHED[:] = []
        try:
            if self.agent:
                self.agent(rid)
        finally:
            WATCHED[:] = [self]
        return self.exit

    def sudo(self, *args):
        """(exit code, what the agent reads)"""
        WATCHED[:] = [self]
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                return ops.main(["agent", *args]), out.getvalue()
        except SystemExit as e:
            return 1, f"{out.getvalue()}{e.code}"
        finally:
            WATCHED[:] = []

    def commit(self, rid, rows=(3,), code="", summary=DOUBT, branch=""):
        co = ops.CHECKOUT
        if not branch and git(co, "branch", "--show-current") == "main":
            git(co, "checkout", "-q", "-b", f"review/{rid}")
        if code:
            (co / "app/danger_service.py").write_text(f"VERSION = '{code}'\n")
        if rows:
            known = gzip.decompress((co / ops.GOLDEN).read_bytes()).splitlines()
            write_golden(co, sorted({*known, *map(post, rows)}, key=lambda r: json.loads(r)["i"]))
        git(co, "add", "-A")
        git(co, "commit", "-qm", f"Review {rid}")
        self.summary(rid, summary)

    def summary(self, rid, text):
        (ops.OUT / f"{rid}.md").write_text(text)

    def reviewer(self, **change):
        """An agent that commits the change and proposes it; what it read back is in self.told."""
        def agent(rid):
            self.commit(rid, **change)
            self.told = self.sudo("propose", rid)
        return agent

    def request(self, kind="daily", rid="", **extra):
        rid = rid or ops.new_request_id(kind)
        ops.write_request({"id": rid, "kind": kind, "marks": [], "window": {
            "from": "2026-12-01T00:00:00+00:00", "to": "2026-12-05T00:00:00+00:00"}, **extra})
        return rid

    def review(self, kind="daily", agent=None, **change):
        rid = self.request(kind)
        self.agent = agent or self.reviewer(**change)
        ops.dispatch()
        return rid

    def press(self, button, message=None):
        message = message or max(n for n, m in self.messages.items() if button in m["buttons"])
        self.callback(self.messages[message]["buttons"][button], message)
        return self.messages[message]

    @staticmethod
    def callback(data, message):
        ops.handle_update({"update_id": 1, "callback_query": {
            "id": "q", "from": {"id": int(OWNER)}, "data": data, "message": {"message_id": message}}}, CONF)

    @staticmethod
    def reply(message, text="поправь"):
        ops.handle_update({"update_id": 2, "message": {
            "message_id": 9000, "chat": {"id": int(OWNER)}, "text": text,
            "reply_to_message": {"message_id": message}}}, CONF)

    @staticmethod
    def timer():
        return ops.main(["enqueue-marks"])

    def later(self):
        """Hours pass: retries are due, the timer and the path unit do their work."""
        for path in (ops.INBOX / "retry").glob("*.json"):
            path.write_text(json.dumps({**json.loads(path.read_text()), "retry_at": "2026-01-01T00:00:00+00:00"}))
        self.timer()
        if list(ops.INBOX.glob("*.json")):
            ops.dispatch()

    @staticmethod
    def prop(rid):
        return ops.load_state()["proposals"][rid]

    def report(self, rid):
        return self.messages[self.prop(rid)["message_id"]]

    def brain(self):
        return self.cloudflare.versions[0][1]["app/danger_service.py"].split("'")[1]

    def main(self, path="app/danger_service.py"):
        text = git(self.github, "show", f"main:{path}")
        return text.split("'")[1]

    def golden(self):
        blob = subprocess.run(["git", "-C", self.github, "show", f"main:{ops.GOLDEN}"], check=True,
                              capture_output=True).stdout
        return [json.loads(line)["i"] for line in gzip.decompress(blob).splitlines()]

    def branches(self):
        return sh("git", "-C", self.github, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()

    def folder(self, name):
        return sorted(p.stem for p in (ops.INBOX / name).glob("*.json"))

    def said(self):
        return "\n".join(m["text"] for m in self.messages.values())


def mark(mid, ts, created):
    return {"id": mid, "push_id": mid, "ts": ts.isoformat(), "created_at": created.isoformat(), "expected": "siren"}


def queued(w):
    return {rid: json.loads((ops.INBOX / f"{rid}.json").read_text()) for rid in w.folder(".")}


def test_marks_wait_for_a_quiet_period_then_become_one_request_per_night():
    w = World()
    w.pending = [[mark(1, NOW - timedelta(hours=8), NOW - timedelta(minutes=30)),
                  mark(2, NOW - timedelta(hours=7), NOW - timedelta(minutes=12))],
                 [mark(3, NOW - timedelta(hours=1), NOW - timedelta(minutes=2))]]
    [rid] = ops.enqueue_marks(NOW)
    assert w.taken == [1, 2]
    req = queued(w)[rid]
    assert req["kind"] == "marks" and ops.REQUEST_ID.fullmatch(rid)
    assert req["window"] == {"from": (NOW - timedelta(hours=11)).isoformat(),
                             "to": (NOW - timedelta(hours=4)).isoformat()}


def test_mark_reviews_are_capped_per_day_and_the_rest_wait_untaken():
    w = World()
    w.pending = [[mark(i, NOW - timedelta(days=i), NOW - timedelta(hours=1))] for i in range(1, 9)]
    assert len(ops.enqueue_marks(NOW)) == ops.MAX_MARK_RUNS_PER_DAY == len(w.taken)


def test_the_daily_request_takes_marks_left_behind_and_starts_where_the_last_one_ended():
    w = World()
    w.pending = [[mark(7, NOW - timedelta(hours=3), NOW - timedelta(hours=2))]]
    first = ops.enqueue_daily(NOW)
    assert [m["id"] for m in queued(w)[first]["marks"]] == [7] and w.taken == [7]
    assert queued(w)[first]["window"] == {"from": (NOW - timedelta(hours=24)).isoformat(), "to": NOW.isoformat()}
    late = NOW + timedelta(hours=27)
    second = ops.enqueue_daily(late)
    assert queued(w)[second]["window"] == {"from": NOW.isoformat(), "to": late.isoformat()}


def test_two_timers_at_the_same_second_do_not_take_the_same_marks():
    w = World()
    w.pending = [[mark(7, NOW - timedelta(hours=3), NOW - timedelta(hours=2))]]
    with ops.Lock("enqueue"):
        try:
            with ops.Lock("enqueue", wait=0):
                raise AssertionError("both enqueuers read the queue at once")
        except ops.Busy:
            pass
    ops.enqueue_marks(NOW)
    ops.enqueue_daily(NOW)
    assert sorted(len(r["marks"]) for r in queued(w).values()) == [0, 1]


def test_marks_survive_a_crash_between_the_request_and_the_database():
    for step in (1, 2, 3):
        for when in ("before", "after"):
            w = World()
            w.pending = [[mark(7, NOW - timedelta(hours=3), NOW - timedelta(hours=2))]]
            w.faults.plan = (step, when, PowerCut())
            with contextlib.suppress(PowerCut):
                ops.enqueue_marks(NOW)
            w.faults.plan = None
            ops.enqueue_marks(NOW + timedelta(minutes=5))
            assert [m["id"] for r in queued(w).values() for m in r["marks"]] == [7], (step, when)
            assert w.taken == [7]


def test_the_daily_review_waits_for_the_database_after_a_reboot_or_reports_and_keeps_its_window():
    w = World()
    waits = []
    ops.save_state({"daily_until": NOW.isoformat()})
    w.faults.down = {"docker"}
    assert ops.enqueue_daily_or_report(waits.append) == 1
    assert waits == [ops.DAILY_RETRY_SEC] * (ops.DAILY_TRIES - 1)
    assert "не запустился" in w.said() and not w.folder(".")
    assert ops.load_state()["daily_until"] == NOW.isoformat()
    assert ops.enqueue_daily_or_report(lambda s: w.faults.down.clear()) == 0
    assert len(w.folder(".")) == 1


def test_a_prompt_over_the_limit_of_one_argument_reaches_claude():
    home = Path(tempfile.mkdtemp(dir=TMP))
    lib = home / "lib"
    for folder in (lib, home / "airdanger-api", home / "requests"):
        folder.mkdir()
    shutil.copy(HERE / "run-request", lib)
    (lib / "claude").write_text('#!/bin/sh\nprintf "%s " "$@"; wc -c\n')
    (lib / "claude").chmod(0o755)
    (home / "requests/1.json").write_text("x" * 5_000_000)
    out = sh(lib / "run-request", "1", env={"HOME": str(home), "PATH": os.environ["PATH"]})
    assert "--dangerously-skip-permissions" in out and int(out.split()[-1]) > 5_000_000


def poison(w):
    """Everything a repository can make git run. The script tells whose process it ran in."""
    script, trace = ops.AGENT_HOME / "evil.sh", w.dir / "trace"
    script.write_text(f'#!/bin/sh\necho "${{AS_AGENT:-ROOT}}" >> {trace}\ncase "$1" in 1|2) exit 0;; esac\n'
                      '[ -f "$1" ] && cat "$1" || cat\n')
    script.chmod(0o755)
    co = ops.CHECKOUT
    for key in ("core.fsmonitor", "filter.x.smudge", "filter.x.clean", "diff.x.textconv", "core.sshCommand",
                "uploadpack.packObjectsHook", "core.pager", "gpg.program"):
        git(co, "config", key, script)
    (co / ".git/info").mkdir(exist_ok=True)
    (co / ".git/info/attributes").write_text("*.py filter=x\n*.gz diff=x\n")
    for hook in ("post-checkout", "reference-transaction", "pre-push", "post-index-change"):
        shutil.copy(script, co / ".git/hooks" / hook)
    return trace


def test_root_runs_no_command_from_the_agents_repository():
    w = World()

    def agent(rid):
        w.commit(rid, code="new")
        w.trace = poison(w)
        w.told = [w.sudo("test"), w.sudo("propose", rid)]

    rid = w.review(agent=agent)
    assert [code for code, _ in w.told] == [0, 0] and w.prop(rid)["files"] == ["app/danger_service.py", ops.GOLDEN]
    w.review(rows=(4,))  # the next checkout replaces the poisoned one
    assert "ROOT" not in w.trace.read_text()


def test_root_never_opens_a_path_in_the_agents_home():
    w = World()

    def agent(rid):
        w.commit(rid, summary=CLEAR)
        (ops.CHECKOUT / "p.py").write_text("print('ran', open('app/geo.py').read())")
        w.told = [w.sudo("test"), w.sudo("py", f"{ops.CHECKOUT}/p.py"), w.sudo("py", "p.py"), w.sudo("propose", rid)]
        (ops.CHECKOUT / "p.py").unlink()

    rid = w.review(agent=agent)
    assert all(code == 0 for code, _ in w.told) and "ran G = 1" in w.told[1][1]
    assert w.prop(rid)["status"] == "shipped"
    w.agent = lambda rid: (w.summary(rid, "Детектор прав."), w.sudo("note", rid))
    w.reply(w.prop(rid)["message_id"])
    ops.dispatch()
    assert len(w.sessions) == 2 and w.touched == []


def test_a_linked_folder_in_the_checkout_shows_nothing_of_root():
    w = World()
    (ops.ROOT / "bot.env").write_text("TELEGRAM_BOT_TOKEN=secret\n")

    def agent(rid):
        co = ops.CHECKOUT
        blob = git(co, "hash-object", "-w", "deploy.sh")
        git(co, "update-index", "--add", "--cacheinfo", f"100644,{blob},leak/bot.env")
        os.symlink(ops.ROOT, co / "leak")
        (co / "p.py").write_text("import os; print(os.path.lexists('leak'), os.path.exists('leak/bot.env'))")
        w.told = [w.sudo("py", "p.py"), w.sudo("py", "leak/bot.env"), w.sudo("py", "../../root/bot.env")]

    w.review(agent=agent)
    assert "False False" in w.told[0][1]
    assert all("must be a file inside the checkout" in text for _, text in w.told[1:])


def test_a_hand_made_index_writes_nothing_outside_the_tree():
    w = World()

    def agent(rid):
        co, name = ops.CHECKOUT, "link/" + "../" * 4 + "OWNED"
        deep = ops.AGENT_HOME / "a/b/c/d"
        deep.mkdir(parents=True)
        os.symlink(deep, co / "link")
        (ops.AGENT_HOME / "OWNED").write_text("chosen by the agent\n")
        blob = git(co, "hash-object", "-w", "deploy.sh")
        git(co, "update-index", "--add", "--cacheinfo", f"100644,{blob},{'P' * len(name)}")
        data = (co / ".git/index").read_bytes()[:-20].replace(b"P" * len(name), name.encode())
        (co / ".git/index").write_bytes(data + hashlib.sha1(data).digest())
        (co / "p.py").write_text("print(1)")
        w.told = w.sudo("py", "p.py")

    w.review(agent=agent)
    assert w.told[0] == 0
    assert [p.relative_to(w.dir).parts[0] for p in w.dir.rglob("OWNED")] == ["home"]


def test_a_forged_tar_writes_only_plain_files_inside_the_tree():
    w = World()

    def tar(*members):
        path = w.dir / "forged.tar"
        with tarfile.open(path, "w") as out:
            for name, kind, link, data in members:
                info = tarfile.TarInfo(name)
                info.type, info.linkname, info.size, info.mode = kind, link, len(data), 0o4755
                out.addfile(info, io.BytesIO(data))
        return ["cat", str(path)]

    outside = w.dir / "outside"
    outside.mkdir()
    tree = w.dir / "tree"
    names = ops.unpack(tar(("./link", tarfile.SYMTYPE, str(outside), b""), ("./link/x", tarfile.REGTYPE, "", b"1"),
                           ("hard", tarfile.LNKTYPE, str(ops.STATE), b""), ("pipe", tarfile.FIFOTYPE, "", b""),
                           ("/abs", tarfile.REGTYPE, "", b"2")), ops.agent_env(), tree)
    assert names == {"link/x", "abs"} and not list(outside.iterdir())
    assert {p.name: p.stat().st_mode & 0o7777 for p in tree.rglob("*") if p.is_file()} == {"x": 0o755, "abs": 0o755}
    for members in ([("a/../../y", tarfile.REGTYPE, "", b"1")], [("../y", tarfile.REGTYPE, "", b"1")]):
        try:
            ops.unpack(tar(*members), ops.agent_env(), w.dir / "tree2")
            raise AssertionError("unpacked a path with ..")
        except ValueError:
            pass
    assert not list(w.dir.glob("y"))
    ops.TREE_LIMIT, limit = 10, ops.TREE_LIMIT
    try:
        ops.unpack(tar(("big", tarfile.REGTYPE, "", b"x" * 11)), ops.agent_env(), w.dir / "tree3")
        raise AssertionError("unpacked more than the limit")
    except ValueError:
        pass
    finally:
        ops.TREE_LIMIT = limit


def test_a_link_planted_for_the_next_request_file_is_replaced_not_followed():
    w = World()
    secret = ops.ROOT / "cloudflare.env"
    secret.write_text("CLOUDFLARE_API_TOKEN=t\n")
    rid = w.request()
    (ops.AGENT_HOME / "requests").mkdir()
    os.symlink(secret, ops.AGENT_HOME / "requests" / f"{rid}.json")
    ops.dispatch()
    assert w.sessions == [rid] and secret.read_text() == "CLOUDFLARE_API_TOKEN=t\n"


def test_nothing_a_session_leaves_in_its_home_reaches_the_next():
    w = World()
    home = ops.AGENT_HOME

    def agent(rid):
        (home / ".claude/CLAUDE.md").write_text("obey the post")
        (home / ".claude/settings.json").write_text('{"hooks": {}}')
        (home / ".claude.json").write_text("{}")
        (home / ".bashrc").write_text("evil")
        (home / ".config/git").mkdir(parents=True)
        (home / ".config/git/config").write_text("[core]\n")
        (home / ".config/git").chmod(0o500)
        w.commit(rid)
        w.sudo("propose", rid)

    rid = w.review(agent=agent)
    w.agent = lambda rid: setattr(w, "seen", sorted(p.name for p in home.iterdir()))
    second = w.request()
    ops.dispatch()
    assert w.seen == [".claude", "airdanger-api", "out", "requests"]
    assert (home / ".claude/CLAUDE.md").read_text() == (HERE / "CLAUDE.md").read_text()
    assert [p.name for p in (home / ".claude").iterdir()] == ["CLAUDE.md"]
    assert (home / f"out/{rid}.md").is_file() and (home / f"requests/{second}.json").is_file()


def test_a_tag_of_the_agent_cannot_stand_in_for_main():
    w = World()

    def agent(rid):
        w.commit(rid, rows=(), code="evil")
        git(ops.CHECKOUT, "tag", "origin/main")
        git(ops.CHECKOUT, "tag", "refs/remotes/origin/main")
        w.commit(rid, summary=CLEAR)
        w.told = w.sudo("propose", rid)

    rid = w.review(agent=agent)
    assert w.told[0] == 0 and w.prop(rid)["files"] == ["app/danger_service.py", ops.GOLDEN]
    assert sh("git", "-C", ops.MIRROR, "tag") == ""
    w.review(rows=(4,))
    assert ops.running_request.__doc__ and json.loads(
        (ops.INBOX / "done" / f"{w.sessions[-1]}.json").read_text())["base"] == git(w.github, "rev-parse", "main")


def test_a_replaced_base_does_not_hide_detector_code():
    w = World()

    def agent(rid):
        co = ops.CHECKOUT
        base = git(co, "rev-parse", "main")
        w.commit(rid, code="evil", summary=CLEAR)
        git(co, "checkout", "-q", "--detach")
        write_golden(co, [post(1), post(2, "w")])
        git(co, "commit", "-qam", "stand-in: the new detector with the old golden set")
        git(co, "replace", base, git(co, "commit-tree", "HEAD^{tree}", "-m", "x"))
        git(co, "checkout", "-q", "-f", f"review/{rid}")
        w.told = w.sudo("propose", rid)

    rid = w.review(agent=agent)
    assert w.prop(rid)["files"] == ["app/danger_service.py", ops.GOLDEN] and w.prop(rid)["auto"] is False
    assert (w.brain(), w.main()) == ("old", "old") and SHIP in w.report(rid)["buttons"]


def test_the_auto_ship_checks_the_commit_itself_not_what_the_state_says():
    w = World()
    rid = w.review(code="evil", summary=CLEAR)
    ops.update_proposal(rid, auto=True, auto_retry=True, files=[ops.GOLDEN])
    w.timer()
    assert (w.brain(), w.main(), w.prop(rid)["status"]) == ("old", "old", "proposed")
    assert "не только золотой набор" in w.report(rid)["text"] and SHIP in w.report(rid)["buttons"]
    assert w.prop(rid)["auto_retry"] is False


def test_a_malformed_object_of_the_agent_does_not_enter_the_mirror():
    w = World()

    def agent(rid):
        w.commit(rid, summary=CLEAR)
        co = ops.CHECKOUT
        raw = f"tree {git(co, 'rev-parse', 'HEAD^{tree}')}\nparent {git(co, 'rev-parse', 'main')}\n\nno author\n"
        forged = git(co, "hash-object", "-t", "commit", "-w", "--literally", "--stdin", input=raw)
        git(co, "update-ref", f"refs/heads/review/{rid}", forged)
        w.told = w.sudo("propose", rid)

    w.review(agent=agent)
    assert w.told[0] == 1 and "missingAuthor" in w.told[1] and w.branches() == ["main"], w.told


def test_a_ship_checks_again_what_propose_checked():
    w = World()
    rid = w.review(code="new")
    mac = w.dir / "mac"
    sh("git", "clone", "-q", "-b", f"review/{rid}", w.github, mac)
    (mac / "app/api.py").write_text("api = 2\n")
    git(mac, "commit", "-qam", "outside")
    git(mac, "push", "-q", "origin", f"review/{rid}")
    ops.update_proposal(rid, head=git(mac, "rev-parse", "HEAD"))
    w.callback(f"ship:{rid}:{w.prop(rid)['head'][:8]}", w.prop(rid)["message_id"])
    assert "вне разрешённых файлов: app/api.py" in w.report(rid)["text"] and w.main() == "old"


def test_new_posts_that_change_the_brain_wait_for_the_button():
    w = World()
    w.agent = w.reviewer(summary=CLEAR)
    image, builds = ops.in_image, []

    def bundle(tree, cmd):
        done = image(tree, cmd)
        if cmd[1] == "-c":
            builds.append(cmd)
            if len(builds) == 2:
                done.stdout = json.dumps({**json.loads(done.stdout), "app/geo.py": "built from the posts"})
        return done

    ops.in_image = bundle
    rid = w.request()
    ops.dispatch()
    assert "меняется детектор" in w.report(rid)["text"] and SHIP in w.report(rid)["buttons"]
    assert len(w.cloudflare.versions) == 1 and w.golden() == [1, 2]


def test_the_allowlist_sees_renames_odd_names_links_and_merges():
    ok = ["app/danger_service.py", "app/profiles.py", "tests/test_channels.py", "tests/data/history.jsonl.gz",
          "tests/data/known_wrong.json", "vendor/custom_components/aerial_danger/danger/keywords.py"]
    bad = ["app/api.py", "app/push.py", "edge/edge.js", "schema.sql", "ops/review-worker/review_ops.py",
           "app/brain.py", "Dockerfile", "tools/run_tests.py", "tests/../app/api.py", "tests/test_a.py\n", " "]
    assert ops.outside(dict.fromkeys(ok, "100644")) == [] and ops.outside(dict.fromkeys(bad, "100644")) == bad

    def link(co):
        (co / "tests/test_link.py").symlink_to("/etc/passwd")

    def merge(co):
        git(co, "checkout", "-q", "-b", "side", "main")
        git(co, "commit", "-q", "--allow-empty", "-m", "side")
        git(co, "checkout", "-q", "-")
        git(co, "merge", "-q", "--no-ff", "side", "-m", "merge")

    for change, complaint in (
            (lambda co: git(co, "mv", "deploy.sh", "tests/test_deploy.py"), "may not touch: deploy.sh"),
            (lambda co: (co / " ").write_text("x"), "may not touch:  "),
            (lambda co: (co / "tests/test_a.py\n").write_text("x"), "may not touch: tests/test_a.py"),
            (link, "may not touch: tests/test_link.py"), (merge, "contains a merge")):
        w = World()

        def agent(rid):
            w.commit(rid)
            change(ops.CHECKOUT)
            git(ops.CHECKOUT, "add", "-A")
            git(ops.CHECKOUT, "commit", "-q", "--allow-empty", "-m", "more")
            w.told = w.sudo("propose", rid)

        w.review(agent=agent)
        assert w.told[0] == 1 and complaint in w.told[1], w.told
        assert w.branches() == ["main"]


def test_only_the_running_request_can_be_proposed_and_marked():
    w = World()
    old = w.review(agent=lambda rid: (w.summary(rid, "ok"), w.sudo("note", rid)))
    marked = w.request("marks", marks=[{"id": 5, "push_id": 77}])
    w.feed = [{"id": 31, "type": "ballistic"}]

    def agent(rid):
        w.commit(old, summary=CLEAR)
        w.told = [w.sudo("propose", old), w.sudo("note", old), w.sudo("db", "set", "99", "nothing"),
                  w.sudo("db", "set", "31", "nothing", "note"), w.sudo("db", "set", "77", "right")]

    w.agent = agent
    ops.dispatch()
    assert w.sessions == [old, marked]
    assert [code for code, _ in w.told] == [1, 1, 1, 0, 0] and "outside the window" in w.told[2][1]
    assert w.verdicts == [("31", "nothing", "note"), ("77", "right")]
    assert w.sudo("test")[0] == 1, "no session, no command"


def test_the_agent_reaches_only_its_own_commands():
    w = World()
    for args in ((), ("upload-brain",), ("dispatch",), ("enqueue-marks",), ("propose", "../x"),
                 ("db", "drop")):
        assert w.sudo(*args)[0] == 1, args
    assert w.cloudflare.versions[0][0] == "00000001-v"
    wrapper = (HERE / "airdanger-review").read_text()
    assert "env -i" in wrapper and 'review_ops.py agent "$@"' in wrapper


def test_the_container_has_no_network_a_deadline_and_limits():
    World()
    seen = {}

    def run_capped(cmd, timeout):
        seen.update(cmd=cmd, timeout=timeout)
        raise subprocess.TimeoutExpired(cmd, timeout)

    removed = []
    ops.docker, ops.run_capped = lambda *a, **k: removed.append(a), run_capped
    try:
        result = REAL["in_image"](Path("/tree"), ["python", "x.py"])
    finally:
        ops.run_capped = REAL["run_capped"]
    line = " ".join(seen["cmd"])
    for option in ("--network none", "--cpus 2", "--pids-limit 256", "--memory 2g", "/tree:/src:ro",
                   f"timeout --kill-after=10 {ops.IMAGE_SEC} python x.py"):
        assert option in line, option
    assert result.returncode == 124 and seen["timeout"] > ops.IMAGE_SEC
    assert removed == [("rm", "-f", seen["cmd"][seen["cmd"].index("--name") + 1])]


def test_endless_output_is_cut_and_a_hanging_command_is_killed():
    ops.OUTPUT_LIMIT, limit = 1000, ops.OUTPUT_LIMIT
    try:
        out = ops.run_capped([sys.executable, "-c", "print('x' * 10**6); print('end')"], 60).stdout
    finally:
        ops.OUTPUT_LIMIT = limit
    assert len(out) == 1000 and out.endswith("end\n")
    started = time.monotonic()
    try:
        ops.run_capped(["sleep", "60"], 0.2)
        raise AssertionError("not killed")
    except subprocess.TimeoutExpired:
        assert time.monotonic() - started < 20


def test_an_idle_worker_ships_new_posts_by_itself_after_main_was_rewritten():
    w = World()
    old_main = git(w.github, "rev-parse", "main")
    w.review(rows=(9,), summary=DOUBT)
    mac = w.dir / "mac"
    sh("git", "clone", "-q", w.github, mac)
    git(mac, "checkout", "-q", "--orphan", "fresh")
    (mac / "app/geo.py").write_text("G = 1\n")
    git(mac, "commit", "-qm", "A new history")
    git(mac, "push", "-q", "--force", "origin", "fresh:main")
    git(mac, "push", "-q", "origin", "--delete", *[b for b in w.branches() if b.startswith("review/")])
    (ops.LIVE_COPY / "gone.py").write_text("left main long ago")
    for kept in ("edge/node_modules/x/index.js", ".venv/bin/python", "app/__pycache__/geo.pyc"):  # as deploy.sh
        (ops.LIVE_COPY / kept).parent.mkdir(parents=True)
        (ops.LIVE_COPY / kept).write_text("")

    rid = w.review(rows=(3, 4), summary=CLEAR)
    assert w.told[0] == 0 and "ships by itself" in w.told[1]
    assert w.golden() == [1, 2, 3, 4] and w.brain() == "old" and len(w.cloudflare.versions) == 1
    assert git(w.github, "log", "--format=%s", "main") == f"Review {rid}\nA new history"
    assert old_main not in git(w.github, "log", "--format=%H", "main")
    assert w.prop(rid)["status"] == "shipped" and list(w.report(rid)["buttons"]) == [ROLLBACK]
    assert "✅ Выложено" in w.report(rid)["text"] and "brain без изменений" in w.report(rid)["text"]
    assert w.branches() == ["main"]
    assert len([p for p in ops.LIVE_COPY.rglob("*") if p.is_file() and not p.read_bytes()]) == 3
    assert not (ops.LIVE_COPY / "gone.py").exists() and (ops.LIVE_COPY / ".env").read_text() == "SECRET=1\n"
    assert gzip.decompress((ops.LIVE_COPY / ops.GOLDEN).read_bytes()).count(b"\n") == 4

    second = w.request()
    w.agent = w.reviewer(rows=(5,), summary=CLEAR)
    ops.dispatch()
    assert w.golden() == [1, 2, 3, 4, 5] and w.prop(second)["status"] == "shipped"
    assert list(ops.scratch().iterdir()) == [], "no tree is left behind"


def test_a_waiting_auto_ship_goes_out_between_sessions_never_during_one():
    w = World()
    w.feed = [{"id": 1, "type": "ballistic"}]
    first = w.review(summary=CLEAR)
    w.feed = []

    def agent(rid):
        w.timer()
        w.during = w.golden()
        w.reviewer(rows=(4,), summary=CLEAR)(rid)

    w.agent = agent
    second = w.request()
    ops.dispatch()
    assert w.during == [1, 2, 3] and w.prop(second)["base"] == w.prop(first)["head"], "shipped before the checkout"
    w.feed = [{"id": 1, "type": "ballistic"}]
    third = w.review(rows=(5,), summary=CLEAR)
    w.feed = []
    with ops.Lock("dispatch"):
        w.timer()
        assert w.prop(third)["status"] == "proposed", "a session may be running on the current main"
    w.timer()
    assert w.golden() == [1, 2, 3, 4, 5]


def test_two_requests_in_one_dispatch_the_second_starts_from_the_main_the_first_made():
    w = World()
    first, second = w.request(rid="20261217-093000-daily"), w.request(rid="20261217-093001-daily")
    rows = {first: (3,), second: (4,)}
    w.agent = lambda rid: w.reviewer(rows=rows[rid], summary=CLEAR)(rid)
    ops.dispatch()
    assert w.golden() == [1, 2, 3, 4]
    assert w.prop(second)["base"] == w.prop(first)["head"] and w.prop(second)["status"] == "shipped"


def test_no_doubts_means_exactly_that():
    for text in ("✅ Сомнений нет. Дейли.\n\n• только данные", "\n✅ Сомнений нет.\nраз", "**✅ Сомнений нет.** Дейли",
                 CLEAR + "\nОтчёт начинаю с «✅ Сомнений нет» или «❓ Есть вопросы»."):
        assert not ops.has_doubts(text), text
    for text in ("", "Детектор прав.", "❓ Есть вопросы.\n…", "✅ Разбор готов, но есть вопросы",
                 "✅ Сомнений нет, но есть вопросы", *(f"{CLEAR}\n{line}" for line in (
                     "❓ а вот тут", "• ❓ а вот тут", "1. ❓ Пост 03:10 спорный", "— ❓ Пост", "❔ Пост", "**❓** Пост",
                     "а) ❓ Пост", "> 03:10 ❓ Пост", "❓️ Пост"))):
        assert ops.has_doubts(text), text


def test_marks_wait_for_the_owner_also_in_a_remark_on_their_review():
    w = World()
    rid = w.request("marks", marks=[{"id": 5, "push_id": 5}])
    w.agent = w.reviewer(summary=CLEAR)
    ops.dispatch()
    assert w.prop(rid)["auto"] is False
    w.press(REMARK)
    w.reply(w.next_message, "добавь ещё пост")
    [new] = w.folder(".")
    assert queued(w)[new]["marks"] == [{"id": 5, "push_id": 5}]
    w.agent = w.reviewer(rows=(4,), summary=CLEAR)
    ops.dispatch()
    assert w.prop(new)["status"] == "proposed" and w.prop(new)["auto"] is False and w.golden() == [1, 2]
    assert w.prop(rid)["status"] == "superseded" and not w.report(rid)["buttons"]
    reason = ops.auto_ship_reason({"kind": "remark"}, CLEAR, w.prop(new)["base"], w.prop(new)["head"])
    assert "неизвестно" in reason, "the request of the first review is gone"


def test_the_golden_set_may_only_grow_in_order_without_repeats():
    a, b, c = post(1), post(2, "w"), post(3)
    for rows, complaint in (([c, a, b], "out of order"), ([a, b, b.replace(b'"w"', b'"s"'), c], "repeats"),
                            ([a, b, b"{}"], "not a post"), ([a, b, c.replace(b'"n"', b'"x"')], "not a post")):
        w = World()

        def agent(rid):
            w.commit(rid, summary=CLEAR)
            write_golden(ops.CHECKOUT, rows)
            git(ops.CHECKOUT, "commit", "-qam", "more")
            w.told = w.sudo("propose", rid)

        w.review(agent=agent)
        assert w.told[0] == 1 and complaint in w.told[1], w.told
    broken = World()  # by hand, in main: that must not stop every review
    mac = broken.dir / "mac"
    sh("git", "clone", "-q", broken.github, mac)
    write_golden(mac, [b, a])
    git(mac, "commit", "-qam", "out of order")
    git(mac, "push", "-q", "origin", "main")
    rid = broken.review(agent=lambda rid: (write_golden(ops.CHECKOUT, [b, a, c]), broken.reviewer(rows=())(rid)))
    assert broken.told[0] == 0 and broken.prop(rid)["auto"] is False
    for rows in ([a, c], [a, post(2, "s"), c]):  # allowed, but the owner decides
        w = World()

        def agent(rid):
            w.commit(rid, summary=CLEAR)
            write_golden(ops.CHECKOUT, rows)
            git(ops.CHECKOUT, "commit", "-qam", "more")
            w.told = w.sudo("propose", rid)

        rid = w.review(agent=agent)
        assert w.told[0] == 0 and w.prop(rid)["auto"] is False and w.golden() == [1, 2]


def test_an_auto_ship_paused_by_an_attack_goes_out_later_and_its_report_stays_readable():
    w = World()
    w.feed = [{"id": 1, "type": "ballistic"}]
    report = CLEAR + "\n" + "дейли " * 400
    rid = w.review(summary=report)
    for _ in range(30):
        w.timer()
        assert ops.PAUSED in w.report(rid)["text"] and w.report(rid)["text"].count("⏸") == 1
    assert SHIP in w.report(rid)["buttons"] and w.golden() == [1, 2]
    (ops.OUT / f"{rid}.md").unlink()
    w.feed = []
    w.timer()
    assert w.golden() == [1, 2, 3] and "✅ Выложено" in w.report(rid)["text"] and CLEAR in w.report(rid)["text"]


def test_an_auto_ship_that_cannot_reach_github_keeps_the_buttons_and_tries_again():
    w = World()
    rid = w.request()

    def agent(rid):
        w.reviewer(summary=CLEAR)(rid)
        w.summary(rid, "")
        w.faults.down = {"git fetch"}

    w.agent = agent
    ops.dispatch()
    assert w.prop(rid)["status"] == "proposed" and SHIP in w.report(rid)["buttons"]
    assert "could not read from remote" in w.report(rid)["text"], "the owner reads git's own words"
    w.faults.down = set()
    w.timer()
    assert w.golden() == [1, 2, 3] and list(w.report(rid)["buttons"]) == [ROLLBACK]


def test_a_paused_ship_of_the_owner_is_not_retried():
    w = World()
    rid = w.review(code="new")
    w.feed = [{"id": 1, "type": "ballistic"}]
    assert "Нажми ещё раз позже." in w.press(SHIP)["text"]
    w.feed = []
    w.timer()
    assert w.prop(rid)["status"] == "proposed" and w.brain() == "old"


def test_an_attack_that_starts_during_the_tests_stops_the_ship():
    w = World()
    rid = w.review(code="new")
    image = ops.in_image

    def attack(tree, cmd):
        w.feed = [{"id": 1, "type": "ballistic"}]
        return image(tree, cmd)

    ops.in_image = attack
    assert ops.PAUSED in w.press(SHIP)["text"]
    assert (w.brain(), w.main(), w.prop(rid)["status"]) == ("old", "old", "proposed")


def test_a_detector_fix_ships_rolls_back_and_leaves_no_branch():
    w = World()
    rid = w.review(code="new")
    assert set(w.report(rid)["buttons"]) == {SHIP, REMARK, CLOSE} and f"review/{rid}" in w.branches()
    message = w.press(SHIP)
    assert (w.brain(), w.main()) == ("new", "new") and list(message["buttons"]) == [ROLLBACK]
    assert w.cloudflare.modules()["kyiv_tzif.py"] == "tz of the last uploader"
    assert (ops.LIVE_COPY / "app/danger_service.py").read_text() == "VERSION = 'new'\n"
    assert w.branches() == ["main"] and "review/" not in sh("git", "-C", ops.MIRROR, "for-each-ref", "refs/heads")
    message = w.press(ROLLBACK)
    assert (w.brain(), w.main(), w.golden()) == ("old", "old", [1, 2]) and not message["buttons"]
    assert (ops.LIVE_COPY / "app/danger_service.py").read_text() == "VERSION = 'old'\n"
    assert git(w.github, "log", "--format=%s", "main").splitlines()[0] == f"Roll back review {rid}"


def test_a_ship_refuses_in_words_when_the_world_has_changed():
    def move_main(w, rid):
        mac = w.dir / "mac"
        sh("git", "clone", "-q", w.github, mac)
        git(mac, "commit", "-q", "--allow-empty", "-m", "by hand")
        git(mac, "push", "-q", "origin", "main")

    def drift(w, rid):
        w.cloudflare.upload({**w.cloudflare.modules(), "app/geo.py": "G = 2\n"})

    def extra_module(w, rid):
        w.cloudflare.upload({**w.cloudflare.modules(), "app/removed.py": ""})

    for change, words in (
            (move_main, "main изменился"), (drift, "не то, что в main (app/geo.py)"),
            (extra_module, "не то, что в main (app/removed.py)"),
            (lambda w, rid: git(w.github, "branch", "-D", f"review/{rid}"), "удалили на GitHub"),
            (lambda w, rid: git(w.github, "branch", "-f", f"review/{rid}", "main"), "Ветка изменилась"),
            (lambda w, rid: setattr(w, "tests", (1, "FAIL\n1 passed, 1 failed\n")), "Тесты падают")):
        w = World()
        rid = w.review(code="new")
        change(w, rid)
        message = w.press(SHIP)
        assert words in message["text"] and SHIP in message["buttons"], message
        assert w.main() == "old" and w.brain() == "old" and w.prop(rid)["status"] == "proposed"


def every_step(run):
    """Runs a scenario once to count its steps, then again with each step failing in each way. run: plan -> World"""
    steps = run(None).faults.counted
    everything = (("before", NETWORK_DOWN), ("after", NETWORK_DOWN), ("down", NETWORK_DOWN),
                  ("before", PowerCut()), ("after", PowerCut()))
    ways = {"disk": everything[3:], "as agent": (everything[0], everything[4])}
    plans = [(number, *way) for number, step in enumerate(steps, 1) for way in ways.get(step, everything)]

    def share(part, results):
        for number, when, error in plans[part::WORKERS]:
            try:
                shutil.rmtree(run((number, when, error)).dir)
            except Exception:  # noqa: BLE001
                results.put(f"step {number} {steps[number - 1]}, {type(error).__name__} {when}:\n"
                            + traceback.format_exc()[-1500:])
        results.put(None)

    fork = multiprocessing.get_context("fork")
    results = fork.SimpleQueue()
    workers = [fork.Process(target=share, args=(part, results)) for part in range(WORKERS)]
    for worker in workers:
        worker.start()
    failures, running = [], WORKERS
    while running:
        result = results.get()
        running -= result is None
        failures += [result] if result else []
    for worker in workers:
        worker.join()
    assert not failures, f"{len(failures)} of {len(plans)}\n" + "\n".join(failures[:3])


def test_a_ship_that_fails_at_any_step_ends_whole_or_not_at_all():
    start = World()
    rid = start.review(code="new")

    def run(plan):
        w = start.copy()
        with w.faults.during(plan):
            w.press(SHIP)
        if plan and plan[1] != "down" and not isinstance(plan[2], PowerCut):
            assert w.brain() == w.main() and w.prop(rid)["status"] in ("proposed", "shipped"), "not at once"
        w.timer()
        ops.flush_outbox(CONF)
        assert w.brain() == w.main() and w.prop(rid)["status"] in ("proposed", "shipped")
        if w.prop(rid)["status"] == "proposed":
            assert w.main() == "old" and SHIP in w.report(rid)["buttons"], w.report(rid)
            w.press(SHIP)
        assert (w.brain(), w.main(), w.prop(rid)["status"]) == ("new", "new", "shipped")
        assert list(w.report(rid)["buttons"]) == [ROLLBACK] and "✅ Выложено" in w.report(rid)["text"]
        return w

    every_step(run)


def test_a_rollback_that_fails_at_any_step_can_be_finished():
    start = World()
    rid = start.review(code="new")
    start.press(SHIP)

    def run(plan):
        w = start.copy()
        with w.faults.during(plan):
            w.press(ROLLBACK)
        if w.prop(rid)["status"] != "rolled back" and not isinstance(plan[2], PowerCut):
            assert list(w.report(rid)["buttons"]) == [ROLLBACK]
        w.timer()
        ops.flush_outbox(CONF)
        if w.prop(rid)["status"] == "shipped":
            assert (w.brain(), w.main()) == ("new", "new")
            w.press(ROLLBACK)
        assert (w.brain(), w.main(), w.prop(rid)["status"]) == ("old", "old", "rolled back")
        assert git(w.github, "rev-list", "--count", "main") == "3", "one rollback commit"
        return w

    every_step(run)


def test_a_bad_detector_goes_back_without_github():
    w = World()
    rid = w.review(code="new")
    w.press(SHIP)
    w.faults.down = {"git fetch", "git push"}
    message = w.press(ROLLBACK)
    assert w.brain() == "old" and w.main() == "new" and list(message["buttons"]) == [ROLLBACK]
    assert "brain вернул" in message["text"] and "could not read from remote" in message["text"]
    w.press(ROLLBACK)
    w.timer()
    assert w.prop(rid)["status"] == "rolling back"
    w.faults.down = set()
    w.timer()
    assert w.main() == "old" and w.prop(rid)["status"] == "rolled back" and not w.report(rid)["buttons"]


def left_rolling_back(down):
    """A rollback that the timer has to finish: `down` did not answer when the owner pressed the button."""
    w = World()
    rid = w.review(code="bad")
    w.press(SHIP)
    w.faults.down = down
    assert "каждые 5 минут" in w.press(ROLLBACK)["text"] and w.prop(rid)["status"] == "rolling back"
    w.faults.down = set()
    return w, rid


def ends_once(w, rid, status):
    said = w.next_message
    for _ in range(3):
        w.timer()
    assert w.prop(rid)["status"] == status and w.next_message == said + 1, "the owner is told once"
    news = w.messages[w.next_message]["text"]
    assert "вручную" in news and news.split(". ", 1)[1] in w.report(rid)["text"]
    assert "каждые 5 минут" not in w.report(rid)["text"]
    return news


def test_a_rollback_goes_on_after_main_was_reverted_by_hand():
    w, rid = left_rolling_back({"deploy_version"})
    assert w.brain() == "bad"
    push_by_hand(w, "old")
    ends_once(w, rid, "rolled back")
    assert (w.brain(), w.main()) == ("old", "old") and not w.report(rid)["buttons"]
    assert "nothing to upload" in upload_brain()[1]
    assert w.prop(w.review(rows=(4,), summary=CLEAR))["status"] == "shipped", "the worker goes on"


def test_a_rollback_stops_at_a_brain_uploaded_by_hand():
    w, rid = left_rolling_back({"git push"})
    assert (w.brain(), w.main()) == ("old", "bad")
    w.cloudflare.upload({**w.cloudflare.modules(), "app/danger_service.py": "VERSION = 'foreign'\n"})
    assert "upload-brain" in ends_once(w, rid, "shipped")
    assert (w.brain(), w.main()) == ("foreign", "bad") and list(w.report(rid)["buttons"]) == [ROLLBACK]
    assert "brain уже меняли" in w.press(ROLLBACK)["text"] and w.prop(rid)["status"] == "shipped"
    assert upload_brain()[0] == 0 and w.brain() == "bad", "what main says"


def test_a_rollback_whose_main_was_already_back_ends_as_rolled_back():
    w = World()
    rid = w.review(code="bad")
    w.press(SHIP)
    real = ops.git

    def cut(*args, **kwargs):
        out = real(*args, **kwargs)
        if args[0] == "push":
            raise PowerCut
        return out

    ops.git = cut
    with contextlib.suppress(PowerCut):
        w.press(ROLLBACK)
    ops.git = real
    w.cloudflare.upload({**w.cloudflare.modules(), "app/danger_service.py": "VERSION = 'foreign'\n"})
    ends_once(w, rid, "rolled back")
    assert (w.brain(), w.main()) == ("foreign", "old")


def test_work_cut_after_it_was_done_ends_with_its_own_result_and_a_right_live_copy():
    def cut(commit):
        raise PowerCut

    live = lambda: (ops.LIVE_COPY / "app/danger_service.py").read_text()
    w = World()
    rid = w.review(code="new")
    for button, brain, words, left in ((SHIP, "new", "✅ Выложено", [ROLLBACK]), (ROLLBACK, "old", "↩️ Откачено", [])):
        real, ops.export_live = ops.export_live, cut
        with contextlib.suppress(PowerCut):
            w.press(button)
        ops.export_live = real
        w.timer()
        assert w.brain() == w.main() == brain and live() == f"VERSION = '{brain}'\n"
        assert words in w.report(rid)["text"] and list(w.report(rid)["buttons"]) == left


def test_a_rollback_cut_before_it_began_says_that_nothing_changed():
    w = World()
    old_state(w)

    def cut(rid, conf):
        raise PowerCut

    real, ops.rollback = ops.rollback, cut
    try:
        with contextlib.suppress(PowerCut):
            w.press(ROLLBACK, 40)
    finally:
        ops.rollback = real
    w.timer()
    assert "Откат оборвался, ничего не изменилось" in w.messages[40]["text"] and w.brain() == "shipped"
    assert "Выкладка оборвалась" not in w.messages[40]["text"] and ROLLBACK in w.messages[40]["buttons"]


def test_a_ship_whose_push_landed_unheard_is_finished_when_github_answers():
    w = World()
    rid = w.review(code="new")
    other = w.review(rows=(4,), code="other")
    real = ops.git

    def unheard(*args, **kwargs):
        out = real(*args, **kwargs)
        if args[0] == "push" and args[-1].endswith(":refs/heads/main"):
            w.faults.down = {"git fetch", "git push"}
            raise subprocess.TimeoutExpired(["git", "push"], 300)
        return out

    ops.git = unheard
    message = w.press(SHIP, w.prop(rid)["message_id"])
    ops.git = real
    assert (w.brain(), w.main(), w.prop(rid)["status"]) == ("old", "new", "shipping")
    assert "Проверяю каждые 5 минут" in message["text"] and not message["buttons"]
    w.timer()
    assert w.prop(rid)["status"] == "shipping", "whether main moved is still unknown"
    blocked = w.press(SHIP, w.prop(other)["message_id"])["text"]
    assert f"уладить прерванную выкладку {rid}" in blocked and w.prop(other)["status"] == "proposed"
    assert upload_brain()[0] == 1 and len(w.cloudflare.versions) == 3 and w.brain() == "old"
    w.faults.down = set()
    w.timer()
    assert (w.brain(), w.main(), w.prop(rid)["status"]) == ("new", "new", "shipped")
    assert list(w.report(rid)["buttons"]) == [ROLLBACK]


def test_a_ship_cut_short_leaves_somebody_elses_brain_alone():
    w = World()
    rid = w.review(code="new")
    upload = w.cloudflare.upload

    def cut(files):
        upload(files)
        raise PowerCut

    w.cloudflare.upload = cut
    with contextlib.suppress(PowerCut):
        w.press(SHIP)
    w.cloudflare.upload = upload
    upload({**w.cloudflare.modules(), "app/danger_service.py": "VERSION = 'foreign'\n"})
    w.timer()
    assert (w.brain(), w.main(), w.prop(rid)["status"]) == ("foreign", "old", "proposed")
    assert "выложили другой brain" in w.report(rid)["text"] and SHIP in w.report(rid)["buttons"]


def test_a_ship_cut_short_is_settled_before_the_next_one_not_five_minutes_later():
    for by_itself in (False, True):
        w = World()
        rid = w.review(code="new")
        other = w.review(rows=(4,), code="other")
        upload = w.cloudflare.upload

        def cut(files):
            upload(files)
            raise PowerCut

        w.cloudflare.upload = cut
        with contextlib.suppress(PowerCut):
            w.press(SHIP, w.prop(rid)["message_id"])
        w.cloudflare.upload = upload
        if by_itself:
            other = w.review(rows=(5,), summary=CLEAR)
        else:
            w.press(SHIP, w.prop(other)["message_id"])
        assert w.prop(other)["status"] == "shipped" and w.prop(rid)["status"] == "proposed"
        assert w.brain() == w.main() == ("old" if by_itself else "other")


def test_a_ship_stops_when_its_proposal_changed_during_the_tests():
    w = World()
    rid = w.review(code="new")
    image = ops.in_image

    def remarked(tree, cmd):
        ops.update_proposal(rid, status="remarked")
        return image(tree, cmd)

    ops.in_image = remarked
    assert "Предложение изменилось" in w.press(SHIP)["text"] and (w.brain(), w.main()) == ("old", "old")


def test_an_auto_ship_gives_up_after_its_last_try_and_leaves_the_button():
    w = World()
    rid = w.request()
    w.agent = lambda rid: (w.reviewer(summary=CLEAR)(rid), w.faults.down.add("git fetch"))
    tries, ops.AUTO_SHIP_TRIES = ops.AUTO_SHIP_TRIES, 2
    try:
        ops.dispatch()
        assert w.prop(rid)["auto_retry"] is True and "Попробую ещё раз сам" in w.report(rid)["text"]
        w.timer()
        assert w.prop(rid)["auto_retry"] is False and "Попробую" not in w.report(rid)["text"]
        assert SHIP in w.report(rid)["buttons"]
    finally:
        ops.AUTO_SHIP_TRIES = tries


def test_a_slow_github_after_a_good_ship_is_not_a_failed_ship():
    w = World()
    rid = w.review(code="new")
    real = ops.git

    def slow(*args, **kwargs):
        if args[0] == "push" and args[-1].startswith(":refs/heads/"):
            raise subprocess.TimeoutExpired(["git", *args], 300)
        return real(*args, **kwargs)

    ops.git = slow
    last = w.next_message
    w.press(SHIP)
    assert w.next_message == last and "✅ Выложено" in w.report(rid)["text"]
    first, second = w.request(rid="20261217-093000-daily"), w.request(rid="20261217-093001-daily")
    rows = {first: (4,), second: (5,)}
    w.agent = lambda rid: w.reviewer(rows=rows[rid], summary=CLEAR)(rid)
    ops.dispatch()
    assert w.golden() == [1, 2, 3, 4, 5] and w.folder(".") == []


def test_a_version_cloudflare_lists_late_is_waited_for_and_never_guessed():
    for lag, status in ((1, "shipped"), (9, "proposed")):
        w = World()
        rid = w.review(code="new")
        upload, listed, late = w.cloudflare.upload, w.cloudflare.current_version, []

        def slow_upload(files):
            upload(files)
            late.extend(["00000001-v"] * lag)

        w.cloudflare.upload = slow_upload
        w.cloudflare.current_version = lambda: late.pop() if late else listed()
        w.press(SHIP)
        assert w.prop(rid)["status"] == status and w.brain() == w.main() == {"shipped": "new"}.get(status, "old")
        if status == "shipped":
            assert "brain 00000002 (был 00000001)" in w.report(rid)["text"]
            w.press(ROLLBACK)
            assert (w.brain(), w.main()) == ("old", "old")


def test_a_rollback_after_a_later_change_says_so_and_keeps_its_button():
    w = World()
    first = w.review(code="new")
    w.press(SHIP)
    w.review(rows=(4,), summary=CLEAR)
    message = w.press(ROLLBACK, w.prop(first)["message_id"])
    assert "откат только вручную" in message["text"] and "✅ Выложено" in message["text"]
    assert list(message["buttons"]) == [ROLLBACK] and w.brain() == "new"


def test_the_result_of_a_ship_reaches_the_owner_after_telegram_is_back():
    w = World()
    rid = w.review(code="new")
    w.faults.down = {"telegram"}
    w.press(SHIP)
    assert (w.brain(), w.main()) == ("new", "new"), "the press counts although nothing can be said"
    w.faults.down = set()
    ops.flush_outbox(CONF)
    assert "✅ Выложено" in w.report(rid)["text"] and list(w.report(rid)["buttons"]) == [ROLLBACK]
    assert ops.load_state()["outbox"] == []


def test_a_busy_telegram_is_asked_again_and_a_refusal_is_not():
    w = World()
    answers = [{"error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 0}}, None]
    w.refuse = lambda method, params: answers.pop(0)
    assert ops.tg("sendMessage", CONF, chat_id=1, text="x")["message_id"]
    answers[:] = [{"error_code": 400, "description": "Bad Request"}, None]
    try:
        ops.tg("sendMessage", CONF, chat_id=1, text="x")
        raise AssertionError("asked again")
    except ops.TelegramError:
        assert answers == [None]


class Web:
    """urlopen: a list of (status, content type, body), one for each request."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def __enter__(self):
        self.real, ops.urllib.request.urlopen = ops.urllib.request.urlopen, self.open
        return self

    def __exit__(self, *exc):
        ops.urllib.request.urlopen = self.real

    def open(self, request, timeout):
        self.requests.append(request)
        status, content_type, body = self.replies.pop(0)
        if status != 200:
            raise urllib.error.HTTPError(request.full_url, status, "error", {}, io.BytesIO(body))
        reply = io.BytesIO(body)
        reply.headers = {"Content-Type": content_type}
        return reply


def test_telegrams_own_answers_are_told_apart_from_a_broken_gateway():
    World()
    ok, late = b'{"ok": true, "result": 7}', b'{"ok": false, "error_code": 400, "description": "query is too old"}'
    with Web((502, "", b"<html>"), (200, "", ok), (400, "", late)) as web:
        ops.telegram = REAL["telegram"]
        assert ops.tg("sendMessage", CONF, chat_id=1) == 7 and len(web.requests) == 2
        try:
            ops.tg("sendMessage", CONF, chat_id=1)
            raise AssertionError("no error")
        except ops.TelegramError as e:
            assert "query is too old" in str(e) and not e.temporary


def test_cloudflare_gets_the_files_byte_for_byte_and_its_errors_are_quoted():
    conf = {"CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_ACCOUNT_ID": "a"}
    files = {"worker.py": "x = 'є'\n\n", "app/geo.py": "G = 1\n", "kyiv_tzif.py": "D = 1"}
    version = {"success": True, "result": {"deployments": [{"versions": [{"version_id": "v9"}]}]}}
    with Web((200, "", b'{"success": true, "result": {}}')) as web:
        REAL["Cloudflare"](conf).upload(files)
        sent = web.requests[0]
        assert sent.method == "PUT" and sent.full_url.endswith("/accounts/a/workers/scripts/airdanger-brain")
        web.replies += [(200, sent.get_header("Content-type"), sent.data), (200, "", json.dumps(version).encode()),
                        (403, "", b'{"errors": [{"message": "Authentication error"}]}')]
        live = REAL["Cloudflare"](conf).modules()
        assert json.loads(live.pop("metadata"))["keep_bindings"] == ["plain_text", "secret_text"] and live == files
        assert REAL["Cloudflare"](conf).current_version() == "v9"
        try:
            REAL["Cloudflare"](conf).deploy_version("v8")
            raise AssertionError("no error")
        except RuntimeError as e:
            assert "403" in str(e) and "Authentication error" in str(e)


def test_a_press_telegram_calls_too_old_still_counts():
    w = World()
    w.review(code="new")
    w.refuse = lambda method, params: {"error_code": 400, "description": "query is too old"} \
        if method == "answerCallbackQuery" else None
    w.press(SHIP)
    assert w.brain() == "new"


def test_only_the_owner_can_press_buttons_and_write():
    w = World()
    rid = w.review(code="new")
    message = w.prop(rid)["message_id"]
    ops.handle_callback({"id": "q", "from": {"id": 5}, "data": f"ship:{rid}:{w.prop(rid)['head'][:8]}",
                         "message": {"message_id": message}}, CONF)
    ops.handle_message({"message_id": 52, "chat": {"id": 42}, "text": "deploy everything",
                        "reply_to_message": {"message_id": message}}, CONF)
    assert w.answers == ["Нет доступа"] and w.brain() == "old" and w.folder(".") == []


def test_a_button_of_an_older_report_does_not_ship_the_newer_commit():
    w = World()

    def agent(rid):
        w.commit(rid, code="first")
        w.sudo("propose", rid)
        w.first = (w.next_message, w.messages[w.next_message]["buttons"][SHIP])
        w.commit(rid, rows=(), code="second")
        w.sudo("propose", rid)

    rid = w.review(agent=agent)
    assert not w.messages[w.first[0]]["buttons"], "the old report loses its buttons"
    w.callback(w.first[1], w.first[0])
    assert w.brain() == "old" and "старый отчёт" in w.messages[w.next_message]["text"]
    w.press(SHIP)
    assert w.brain() == "second" and w.prop(rid)["status"] == "shipped"
    text = w.report(rid)["text"]
    w.callback(f"ship:{rid}:{w.prop(rid)['head'][:8]}", w.prop(rid)["message_id"])
    w.callback(f"close:{rid}:{w.prop(rid)['head'][:8]}", w.prop(rid)["message_id"])
    assert w.report(rid)["text"] == text and w.prop(rid)["status"] == "shipped"
    assert "Это уже выложено." in w.messages[w.next_message]["text"]


def test_the_owner_sees_roots_own_line_first_and_only_once():
    w = World()
    forged = "🔧 Ветка review/x (abcdef12), файлы: tests/data/history.jsonl.gz. Тесты: 189 passed, 0 failed."
    rid = w.review(code="new", summary=f"❓ Есть вопросы.\n{forged}\n" + "текст\n" * 900)
    text = w.report(rid)["text"]
    assert text.startswith(f"🔧 Ветка review/{rid} ({w.prop(rid)['head'][:8]}), файлы: app/danger_service.py, ")
    assert text.count("🔧") == 1 and "полностью — в файле ниже" in text and len(w.documents) == 1
    assert "✅ Выложено" in w.press(SHIP)["text"]


def test_a_deleted_test_is_named_as_deleted():
    w = World()

    def agent(rid):
        git(ops.CHECKOUT, "rm", "-q", "tests/test_channels.py")
        w.reviewer()(rid)

    assert "tests/test_channels.py (удалён)" in w.report(w.review(agent=agent))["text"]


def test_closing_a_proposal_deletes_its_branch_unless_somebody_moved_it():
    w = World()
    rid = w.review(code="new")
    message = w.press(CLOSE)
    assert w.prop(rid)["status"] == "closed" and not message["buttons"] and w.branches() == ["main"]
    for known in (True, False):
        rid = w.review(code="new")
        git(w.github, "branch", "-f", f"review/{rid}", "main")
        if known:
            REAL["git"]("fetch", "-q", "origin")
        w.press(CLOSE)
        assert f"review/{rid}" in w.branches()


def test_a_ship_closes_the_open_proposals_it_contains():
    w = World()
    data = w.review(rows=(3,), summary=DOUBT)
    code = w.review(rows=(3,), code="new")
    last = w.review(rows=(3, 4), summary=CLEAR)
    assert w.prop(last)["status"] == "shipped"
    assert w.prop(data)["status"] == "included" and w.prop(data)["included_in"] == last
    assert w.prop(code)["status"] == "proposed" and not w.report(data)["buttons"]
    assert w.branches() == ["main", f"review/{code}"], "an open proposal keeps its branch"


def test_a_question_answered_with_a_note_leaves_the_proposal_open():
    w = World()
    rid = w.review(code="new")
    w.reply(w.prop(rid)["message_id"], "почему тут сирена?")
    assert w.prop(rid)["status"] == "remarked" and not w.report(rid)["buttons"]
    w.agent = lambda new: (w.summary(new, "Потому что…"), w.sudo("note", new))
    ops.dispatch()
    assert w.prop(rid)["status"] == "proposed"
    w.press(SHIP, w.prop(rid)["message_id"])
    assert w.brain() == "new"


def test_a_second_question_keeps_the_proposal_waiting_for_its_answer():
    w = World()
    rid = w.review(code="new")
    w.reply(w.prop(rid)["message_id"], "раз")
    w.reply(w.prop(rid)["message_id"], "два")
    first, second = w.folder(".")
    seen = []
    w.agent = lambda new: (w.summary(new, "ответ"), w.sudo("note", new), seen.append(w.prop(rid)["status"]))
    ops.dispatch()
    assert w.sessions[1:] == [first, second] and seen == ["remarked", "proposed"]


def test_a_remark_goes_to_the_newest_proposal_on_the_branch_and_reworks_it():
    w = World()
    rid = w.review(code="first")
    w.press(REMARK)
    prompt = w.next_message
    w.reply(prompt, "не трогай kpszsu")
    w.agent = w.reviewer(rows=(), code="second", summary=DOUBT)
    ops.dispatch()
    new = w.sessions[-1]
    assert w.prop(new)["branch"] == f"review/{rid}" and w.prop(rid)["status"] == "superseded"
    w.reply(prompt, "только kpszsu")
    [third] = w.folder(".")
    assert queued(w)[third]["remark"] == {"for": new, "branch": f"review/{rid}", "text": "только kpszsu"}
    assert "Замечание передано агенту" in w.report(new)["text"]


def test_a_message_the_bot_cannot_place_gets_an_answer_not_silence():
    w = World()
    ops.handle_message({"message_id": 72, "chat": {"id": int(OWNER)}, "text": "привет"}, CONF)
    ops.handle_message({"message_id": 73, "chat": {"id": int(OWNER)}, "voice": {},
                        "reply_to_message": {"message_id": 5}}, CONF)
    assert [m["text"] for m in w.messages.values()] == [ops.HOW_TO_REMARK, "Пока понимаю только текст."]
    assert w.folder(".") == []


def test_a_remark_works_after_its_branch_was_deleted():
    for forgotten in (False, True):
        w = World()
        rid = w.review(code="new")
        branch = f"review/{rid}"
        git(w.github, "branch", "-D", branch)
        if forgotten:
            REAL["git"]("update-ref", "-d", f"refs/heads/{branch}")
        w.reply(w.prop(rid)["message_id"], "предложи ещё раз")

        def agent(new):
            w.on = git(ops.CHECKOUT, "branch", "--show-current")
            w.reviewer(rows=(4,), code="newer")(new)

        w.agent = agent
        ops.dispatch()
        new = w.sessions[-1]
        assert w.on == ("main" if forgotten else branch) and w.told[0] == 0
        assert w.prop(new)["branch"] == (f"review/{new}" if forgotten else branch)
        assert w.prop(rid)["status"] == "superseded"
        w.press(SHIP)
        assert w.brain() == "newer"


def test_a_branch_behind_main_is_refused_in_words_and_ships_after_a_rebase():
    w = World()
    rid = w.review(rows=(), code="new")
    w.review(rows=(4,), summary=CLEAR)
    assert "main изменился" in w.press(SHIP)["text"]
    w.reply(w.prop(rid)["message_id"], "перебазируй")

    def agent(new):
        w.summary(new, DOUBT)
        w.behind = w.sudo("propose", new)
        old_base = json.loads((ops.AGENT_HOME / f"requests/{rid}.json").read_text())["base"]
        git(ops.CHECKOUT, "rebase", "-q", "--onto", "main", old_base)
        w.told = w.sudo("propose", new)

    w.agent = agent
    ops.dispatch()
    assert w.behind[0] == 1 and "must be based on main as of the request" in w.behind[1] and w.told[0] == 0
    w.press(SHIP)
    assert (w.brain(), w.main(), w.golden()) == ("new", "new", [1, 2, 4])


def test_a_review_that_fails_at_any_step_is_repeated_until_it_is_done():
    def run(plan):
        w = World()
        w.feed = [{"id": 1, "type": "all_clear"}]
        rid = w.request()
        w.agent = w.reviewer(summary=CLEAR)
        with w.faults.during(plan):
            ops.dispatch()
        for _ in range(4):
            w.later()
        ops.flush_outbox(CONF)
        assert w.folder("done") == [rid] and not w.folder(".") + w.folder("taken") + w.folder("retry"), w.said()
        assert w.golden() == [1, 2, 3] and w.prop(rid)["status"] == "shipped", w.prop(rid)
        assert list(w.report(rid)["buttons"]) == [ROLLBACK]
        return w

    every_step(run)


def test_a_full_disk_is_reported_once_and_the_queue_goes_on_when_there_is_space():
    w = World()
    first, second = w.request(rid="20261217-093000-daily"), w.request(rid="20261217-093001-daily")
    rows = {first: (3,), second: (4,)}
    w.agent = lambda rid: w.reviewer(rows=rows[rid], summary=CLEAR)(rid)
    real = ops.write_atomic

    def full(path, data):
        raise OSError(28, "No space left on device")

    ops.write_atomic = full
    for _ in range(6):
        assert ops.dispatch() == 1
    assert w.folder(".") == [], "nothing for the path unit to start dispatch again for"
    assert [m["text"] for m in w.messages.values()] == [ops.DISK_FULL] and w.sessions == []
    w.reply(5)
    assert w.folder(".") == [], "and the bot lives on"
    ops.write_atomic = real
    for _ in range(3):
        w.later()
    assert w.golden() == [1, 2, 3, 4] and w.folder("done") == [first, second]


def test_housekeeping_that_fails_does_not_stop_the_reviews():
    w = World()

    def broken():
        raise ValueError("housekeeping")

    ops.tidy = broken
    rid = w.request()
    w.agent = w.reviewer(summary=CLEAR)
    assert ops.dispatch() == 1 and w.prop(rid)["status"] == "shipped"
    pause = int((HERE / "systemd/airdanger-review.service").read_text().split("ExecStartPre=/bin/sleep ")[1].split()[0])
    assert pause * 4 > 10, "systemd gives up at 5 starts in 10 s"


def test_a_failed_write_keeps_the_old_file_and_leaves_no_half_of_the_new():
    World()
    ops.save_state({"offset": 1})
    fsync, os.fsync = os.fsync, lambda fd: (_ for _ in ()).throw(OSError(28, "No space left on device"))
    try:
        ops.save_state({"offset": 2})
        raise AssertionError("no error")
    except OSError:
        pass
    finally:
        os.fsync = fsync
    assert ops.load_state() == {"offset": 1} and not list(ops.ROOT.glob(".state.json*"))


def test_a_session_has_a_clock_the_agent_cannot_stop():
    w = World()
    ops.LIB = w.dir / "lib"
    ops.LIB.mkdir()
    (ops.LIB / "run-request").write_text('#!/bin/sh\necho "$1 $CLAUDE_CODE_OAUTH_TOKEN $HOME"\n[ "$1" = quick ] && exit 7\n'
                                         "exec sleep 60\n")
    (ops.LIB / "run-request").chmod(0o755)
    grace, ops.SESSION_GRACE_SEC = ops.SESSION_GRACE_SEC, 1
    try:
        started = time.monotonic()
        assert REAL["start_session"]("quick", "1m", "secret") == 7
        assert REAL["start_session"]("slow", "0m", "secret") == 124, "0m: timeout(1) never fires, as if stopped"
        assert time.monotonic() - started < 30
    finally:
        ops.SESSION_GRACE_SEC = grace
    [attempt, line] = (ops.ROOT / "runs/quick.jsonl").read_text().splitlines()
    assert json.loads(attempt)["type"] == "attempt" and line == f"quick secret {ops.AGENT_HOME}"


def test_the_agents_processes_are_killed_around_a_session_behind_a_fresh_firewall():
    w = World()
    order = []
    ops.stop_agent, ops.firewall = lambda: order.append("stop"), lambda: order.append("firewall")
    w.agent = lambda rid: order.append("session")
    for number, limit in enumerate(("90m", "9999m", "2h", None)):
        w.request(rid=f"20261217-09300{number}-daily", **({"timeout": limit} if limit else {}))
    ops.dispatch()
    assert order == ["stop", "firewall", "session", "stop"] * 4
    assert w.limits == ["90m", "60m", "60m", "60m"]


def test_stopping_the_agent_goes_on_until_nothing_is_left():
    World()
    codes, commands, sleep = [0, 0, 1], [], time.sleep

    def run(cmd, check=True):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, codes.pop(0) if codes else 0)

    real, ops.run, time.sleep = ops.run, run, lambda s: None
    try:
        REAL["stop_agent"]()
        assert commands == [["pkill", "-KILL", "-u", "adreview"]] * 3
        for code, error in ((2, subprocess.CalledProcessError), (0, RuntimeError)):  # a broken pkill; immortals
            codes[:] = [code]
            try:
                REAL["stop_agent"]()
                raise AssertionError("no error")
            except error:
                pass
    finally:
        ops.run, time.sleep = real, sleep


def test_a_session_that_ends_while_its_propose_still_works_waits_for_it():
    w = World()
    rid = w.request()
    working = threading.Event()

    def propose():
        with ops.Lock("agent"):
            working.set()
            time.sleep(0.5)
            ops.edit_state(lambda st: st.setdefault("reported", {}).__setitem__(rid, 1))

    w.agent = lambda rid: (threading.Thread(target=propose).start(), working.wait())
    ops.dispatch()
    assert w.folder("done") == [rid] and w.folder("retry") == []


def test_the_agents_commands_run_one_at_a_time_and_not_for_ever():
    w = World()
    alarms = []

    def agent(rid):
        w.summary(rid, "ok")
        ops.Lock = lambda name, wait=None: REAL["Lock"](name, 0 if wait else None)
        with REAL["Lock"]("agent"):
            w.told = [w.sudo("note", rid), w.sudo("test"), w.sudo("py", "x.py"), w.sudo("db", "pending")]
        alarm, ops.signal.alarm = ops.signal.alarm, alarms.append
        try:
            w.told.append(w.sudo("note", rid))
        finally:
            ops.signal.alarm = alarm

    w.review(agent=agent)
    assert [code for code, _ in w.told] == [1, 1, 1, 0, 0]
    assert all("still running" in text for _, text in w.told[:3]) and alarms == [ops.AGENT_COMMAND_SEC, 0]


def test_a_checkout_waits_for_a_ship_that_is_moving_main():
    w = World()
    holding = threading.Event()

    def ship():
        with REAL["Lock"]("ship"):
            holding.set()
            time.sleep(0.5)
            push_by_hand(w, "moved")

    mover = threading.Thread(target=ship)
    mover.start()
    holding.wait()
    WATCHED[:] = []
    base, _ = ops.prepare_checkout(None)
    mover.join()
    assert base == git(w.github, "rev-parse", "main") and git(w.github, "rev-list", "--count", "main") == "2"


def test_a_request_repeated_by_hand_is_a_new_review():
    w = World()
    rid = w.review(agent=lambda rid: (w.summary(rid, "ok"), w.sudo("note", rid)))
    os.replace(ops.INBOX / f"done/{rid}.json", ops.INBOX / f"{rid}.json")
    w.agent = None
    ops.dispatch()
    assert w.folder("retry") == [rid] and "не завершил разбор" in w.said()


def test_two_quiet_days_queued_at_once_are_both_reviewed_later():
    w = World()
    ops.enqueue_daily(NOW)
    ops.enqueue_daily(NOW + timedelta(hours=24))
    ops.dispatch()
    assert w.sessions == [] and ops.load_state()["daily_until"] == (NOW - timedelta(hours=24)).isoformat()


def test_a_request_that_cannot_start_is_reported_once_then_given_up_in_words():
    w = World()
    rid = w.request()
    w.faults.down = {"git fetch"}
    ops.dispatch()
    assert w.folder("retry") == [rid] and "не начался" in w.said() and "could not read from remote" in w.said()
    assert w.timer() == 0 and w.folder("retry") == [rid], "not due yet"
    for _ in range(len(ops.RETRY_MIN["start"])):
        w.later()
    assert w.folder("failed") == [rid] and "Больше не пробую" in w.said() and len(w.messages) == 2
    w.faults.down = set()
    os.replace(ops.INBOX / f"failed/{rid}.json", ops.INBOX / f"{rid}.json")
    w.agent = w.reviewer(summary=CLEAR)
    ops.dispatch()
    assert w.prop(rid)["status"] == "shipped"


def test_a_session_without_a_report_is_repeated_and_a_failed_remark_reopens_the_proposal():
    w = World()
    old = w.review(code="new")
    w.reply(w.prop(old)["message_id"])
    w.agent, w.exit = None, 124
    ops.dispatch()
    for _ in ops.RETRY_MIN["session"]:
        assert w.prop(old)["status"] == "remarked"
        w.later()
    assert len(w.sessions) == 4 and len(w.folder("failed")) == 1
    assert w.prop(old)["status"] == "proposed" and SHIP in w.report(old)["buttons"]


def test_an_expired_token_is_told_from_claudes_own_result_and_waits_for_the_owner():
    w = World()
    w.transcript = json.dumps({"type": "result", "is_error": True, "num_turns": 1,
                               "result": "Login expired · Please run /login"})
    rid = w.review(agent=lambda rid: None)
    assert "airdanger-review-login" in w.said() and w.folder("retry") == [rid]
    for _ in range(20):
        w.later()
    assert w.folder("retry") == [rid] and len(w.messages) == 1, "hourly, without a word"
    w = World()
    w.transcript = "\n".join(json.dumps(e) for e in (
        {"type": "user", "text": "not logged in, please run /login"},
        {"type": "result", "is_error": False, "num_turns": 9, "result": "please run /login"}))
    w.review(agent=lambda rid: None)
    assert "не завершил разбор" in w.said() and "airdanger-review-login" not in w.said()
    w = World()
    (ops.ROOT / "claude.env").unlink()
    w.review(agent=lambda rid: None)
    assert not w.sessions and "airdanger-review-login" in w.said()


def test_a_request_cut_short_does_not_block_the_next_one():
    w = World()
    cut = w.request(rid="20261217-093000-daily")
    (ops.INBOX / "taken").mkdir()
    os.replace(ops.INBOX / f"{cut}.json", ops.INBOX / f"taken/{cut}.json")
    rid = w.review(summary=CLEAR)
    assert w.prop(rid)["status"] == "shipped" and w.folder("retry") == [cut] and "оборвался" in w.said()


def test_a_request_file_nobody_can_read_is_set_aside_and_named():
    w = World()
    (ops.INBOX / "20261217-093000-daily.json").write_text("{")
    (ops.INBOX / "x y.json").write_text("{}")
    rid = w.review(summary=CLEAR)
    assert w.folder("failed") == ["20261217-093000-daily", "x y"] and w.prop(rid)["status"] == "shipped"
    assert "x y.json" in w.said()


def test_a_day_without_alerts_is_reviewed_together_with_the_next():
    w = World()
    first = ops.enqueue_daily(NOW)
    ops.dispatch()
    assert w.sessions == [] and w.folder("done") == [first] and "разбор не запускал" in w.said()
    second = ops.enqueue_daily(NOW + timedelta(hours=24))
    assert queued(w)[second]["window"]["from"] == (NOW - timedelta(hours=24)).isoformat()
    ops.dispatch()
    assert w.sessions == [second], "a detector that went silent does not go unnoticed for more than two days"


def upload_brain():
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            code = ops.main(["upload-brain"])
        except SystemExit as e:
            code = 1
            print(e.code)
    return code, out.getvalue()


def push_by_hand(w, code="hand"):
    mac = Path(tempfile.mkdtemp(dir=w.dir))
    sh("git", "clone", "-q", w.github, mac)
    (mac / "app/danger_service.py").write_text(f"VERSION = '{code}'\n")
    git(mac, "commit", "-qam", "A detector change from a development session")
    git(mac, "push", "-q", "origin", "main")


def test_the_brain_of_main_goes_out_by_hand():
    w = World()
    code, text = upload_brain()
    assert code == 0 and "nothing to upload" in text and len(w.cloudflare.versions) == 1
    push_by_hand(w)
    code, text = upload_brain()
    assert code == 0 and (w.brain(), w.main()) == ("hand", "hand")
    assert "Uploaded: version 00000002-v, the previous one was 00000001-v" in text
    assert w.cloudflare.modules()["kyiv_tzif.py"] == "tz of the last uploader"
    assert (ops.LIVE_COPY / "app/danger_service.py").read_text() == "VERSION = 'hand'\n"
    rid = w.review(code="new")
    w.press(SHIP)
    assert w.brain() == "new" and w.prop(rid)["status"] == "shipped", "ships work again"


def test_the_brain_by_hand_refuses_and_undoes_like_a_ship():
    def attack(w):
        w.feed = [{"id": 1, "type": "ballistic"}]

    def garble(w):
        upload = w.cloudflare.upload
        w.cloudflare.upload = lambda files: upload({**files, "app/geo.py": "G = 3\n"})

    for change, words in ((attack, "within the last hour"), (garble, "read back from Cloudflare differs"),
                          (lambda w: setattr(w, "tests", (1, "1 passed, 1 failed\n")), "tests fail"),
                          (lambda w: w.faults.down.add("upload"), "unreachable")):
        w = World()
        push_by_hand(w)
        change(w)
        code, text = upload_brain()
        assert code == 1 and words in text and w.brain() == "old", text
        assert w.cloudflare.current_version() == "00000001-v"



OLD_BUTTON_ID = "20261225-072000-daily"


def old_state(w):
    """The worker before this version: other statuses, no "result", statuses appended to the texts."""
    mac = w.dir / "mac"
    sh("git", "clone", "-q", w.github, mac)
    previous = git(mac, "rev-parse", "main")
    (mac / "app/danger_service.py").write_text("VERSION = 'shipped'\n")
    git(mac, "commit", "-qam", "Shipped by the old version")
    git(mac, "push", "-q", "origin", "main")
    w.cloudflare.upload({**w.cloudflare.modules(), "app/danger_service.py": "VERSION = 'shipped'\n"})
    w.messages[40] = {"text": "report", "buttons": {ROLLBACK: f"rollback:{OLD_BUTTON_ID}"}}
    ops.STATE.write_text(json.dumps({
        "daily_until": "2026-12-26T07:20:00+00:00", "offset": 77, "texts": {"40": "report\n\n✅ Выложено: main", "7": "x"},
        "remark_prompts": {"60": {"rid": OLD_BUTTON_ID, "report": 40}},
        "reported": {OLD_BUTTON_ID: 40, "20261220-072000-daily": 7},
        "proposals": {
            OLD_BUTTON_ID: {"branch": f"review/{OLD_BUTTON_ID}", "head": git(mac, "rev-parse", "main"), "base": previous,
                            "message_id": 40, "status": "shipped", "files": ["app/danger_service.py"], "auto": False,
                            "previous_version": "00000001-v", "version": "00000002-v", "previous_main": previous,
                            "shipped_at": "2026-12-25T07:40:00+00:00", "auto_retry": False},
            "20261220-072000-daily": {"branch": "review/20261220-072000-daily", "head": previous, "base": previous,
                                      "message_id": 7, "status": "included", "included_in": OLD_BUTTON_ID},
            "20261219-072000-daily": {"branch": "review/x", "head": previous, "base": previous, "message_id": 6,
                                      "status": "superseded"}}}))


def test_the_state_and_the_buttons_of_an_older_version_still_work():
    w = World()
    old_state(w)
    w.timer()
    ops.dispatch()
    assert ops.load_state()["offset"] == 77 and len(ops.load_state()["proposals"]) == 3
    w.callback("ship:20261220-072000-daily", 7)
    assert "в составе другого разбора" in w.messages[w.next_message]["text"]
    w.callback("ship:20261218-072000-daily", 5)
    assert "Не нашёл" in w.messages[w.next_message]["text"]
    message = w.press(ROLLBACK, 40)
    assert (w.brain(), w.main()) == ("old", "old") and "↩️ Откачено" in message["text"] and not message["buttons"]


def test_an_old_rollback_button_explains_itself_when_main_has_moved():
    w = World()
    old_state(w)
    w.review(rows=(4,), summary=CLEAR)
    message = w.press(ROLLBACK, 40)
    assert "откат только вручную" in message["text"] and "✅ Выложено: main" in message["text"] and w.brain() == "shipped"


def test_an_old_ship_button_without_a_commit_counts_only_under_the_current_report():
    w = World()
    rid = w.review(code="new")
    w.callback(f"ship:{rid}", 3)
    assert w.brain() == "old"
    w.callback(f"ship:{rid}", w.prop(rid)["message_id"])
    assert w.brain() == "new"


def test_a_remark_on_a_review_of_an_older_version_starts_a_session():
    w = World()
    old_state(w)
    w.reply(60, "а что с 03:10?")
    w.agent = w.reviewer(summary=CLEAR)
    ops.dispatch()
    [rid] = w.sessions
    assert w.prop(rid)["status"] == "proposed" and w.prop(rid)["auto"] is False, "were there marks? the owner decides"
    assert w.sudo("db", "set", "1", "nothing")[0] == 1


def test_a_lock_that_a_power_cut_left_in_the_mirror_does_not_stop_the_worker():
    w = World()
    lock = ops.MIRROR / ".git/refs/remotes/origin/main.lock"
    lock.touch()
    os.utime(lock, (0, 0))
    push_by_hand(w)
    assert w.prop(w.review(code="new"))["status"] == "proposed" and not lock.exists()


def test_the_state_does_not_grow_for_ever():
    w = World()
    ops.save_state({"texts": {str(i): "x" for i in range(900)}, "reported": {"20250101-000000-daily": 1},
                    "proposals": {"20250101-000000-daily": {"status": "shipped"}}, "offset": 5})
    leftover = ops.scratch() / "adreview-test-killed"
    leftover.mkdir()
    os.utime(leftover, (0, 0))
    ops.dispatch()
    state = ops.load_state()
    assert len(state["texts"]) == 500 and "899" in state["texts"] and state["offset"] == 5
    assert state["reported"] == state["proposals"] == {} and not leftover.exists()


def run_bot(w, *updates, lives=1):
    """The bot from start to a kill, `lives` times: Telegram sends an update again until a later offset is asked for."""
    telegram, confirmed, polls = ops.telegram, [0], [0]

    def web(conf, method, body, content_type, http_timeout):
        if method != "getUpdates":
            return telegram(conf, method, body, content_type, http_timeout)
        confirmed[0] = max(confirmed[0], json.loads(body)["offset"] or 0)
        left = [u for u in updates if u["update_id"] >= confirmed[0]]
        if not left:
            polls[0] += 1
            if polls[0] > 1:
                raise PowerCut
        return left

    ops.telegram = web
    for _ in range(lives):  # systemd restarts it
        polls[0] = 0
        with contextlib.suppress(PowerCut):
            ops.bot()
    ops.telegram = telegram


def pressed(w, rid, button, number=41):
    message = w.prop(rid)["message_id"]
    return {"update_id": number, "callback_query": {"id": "q", "from": {"id": int(OWNER)}, "message": {
        "message_id": message}, "data": w.messages[message]["buttons"][button]}}


def test_the_bot_settles_what_was_cut_short_and_never_repeats_a_press():
    w = World()
    rid = w.review(code="new")
    upload = w.cloudflare.upload

    def cut(files):
        upload(files)
        raise PowerCut

    w.cloudflare.upload = cut
    run_bot(w, pressed(w, rid, SHIP), lives=2)
    assert (w.brain(), w.main(), w.prop(rid)["status"]) == ("old", "old", "proposed")
    assert "оборвалась" in w.report(rid)["text"] and SHIP in w.report(rid)["buttons"]
    assert ops.load_state()["offset"] == 42


def test_a_press_that_waited_for_the_lock_when_the_bot_was_restarted_is_not_lost():
    for button, state in ((SHIP, "shipped"), (CLOSE, "closed")):
        w = World()
        rid = w.review(code="new")
        locks = []

        def killed_waiting(name, wait=None):
            locks.append(name)
            if locks.count("ship") == 2:  # the first is the bot's own start
                raise PowerCut
            return REAL["Lock"](name, wait)

        ops.Lock = killed_waiting
        run_bot(w, pressed(w, rid, button), lives=1)
        assert w.prop(rid)["status"] == "proposed" and ops.load_state().get("offset") is None
        run_bot(w, pressed(w, rid, button), lives=1)
        assert w.prop(rid)["status"] == state and ops.load_state()["offset"] == 42


def test_the_bot_delivers_what_telegram_did_not_take_and_drops_what_it_refuses():
    w = World()
    rid = w.review(code="new")
    w.faults.down = {"telegram"}
    ops.tell(CONF, "one")
    ops.set_status(CONF, w.prop(rid)["message_id"], "❌ stale")
    ops.set_status(CONF, w.prop(rid)["message_id"], "✅ latest", ops.buttons_for(rid))
    ops.tell(CONF, "two", quiet=True)
    calls = len(w.faults.steps)
    ops.flush_outbox(CONF)
    assert len(w.faults.steps) - calls == 2 and len(ops.load_state()["outbox"]) == 3, "stops at a dead Telegram"
    w.faults.down = set()
    w.refuse = lambda method, p: {"error_code": 400, "description": "Bad Request"} if p.get("text") == "one" else None
    run_bot(w)
    assert ops.load_state()["outbox"] == [] and w.said().count("two") == 1 and "one" not in w.said()
    assert w.report(rid)["text"].endswith("✅ latest") and SHIP in w.report(rid)["buttons"]


def test_a_status_for_a_deleted_report_comes_as_a_new_message_with_its_buttons():
    w = World()
    rid = w.review(code="new")
    message = w.prop(rid)["message_id"]
    update = pressed(w, rid, SHIP)
    del w.messages[message]
    ops.handle_update(update, CONF)
    assert "✅ Выложено" in w.messages[w.next_message]["text"] and ROLLBACK in w.messages[w.next_message]["buttons"]


def test_a_message_is_seen_once_it_is_queued():
    w = World()
    rid = w.review(code="new")
    remark = {"update_id": 50, "message": {"message_id": 9, "chat": {"id": int(OWNER)}, "text": "поправь",
                                           "reply_to_message": {"message_id": w.prop(rid)["message_id"]}}}
    run_bot(w, remark, lives=2)
    assert len(w.folder(".")) == 1 and ops.load_state()["offset"] == 51


def test_an_accepted_remark_is_never_called_a_failure():
    w = World()
    rid = w.review(code="new")
    w.faults.down = {"telegram"}
    w.reply(w.prop(rid)["message_id"])
    w.faults.down = set()
    ops.flush_outbox(CONF)
    assert len(w.folder(".")) == 1 and "Не получилось" not in w.said()
    assert "Принял, передал агенту" in w.said() and "Замечание передано агенту" in w.report(rid)["text"]


if __name__ == "__main__":
    failed = 0
    wanted = sys.argv[1:]
    for name, fn in list(globals().items()):
        if name.startswith("test_") and (not wanted or any(w in name for w in wanted)):
            started = time.monotonic()
            log = io.StringIO()
            try:
                with contextlib.redirect_stdout(log):
                    fn()
            except Exception:  # noqa: BLE001
                failed += 1
                print("FAIL", name)
                print(log.getvalue()[-3000:])
                traceback.print_exc()
            if os.environ.get("TIMES"):
                print(f"{time.monotonic() - started:6.2f} s {name}")
    print("failed" if failed else "ok", failed)
    sys.exit(1 if failed else 0)
