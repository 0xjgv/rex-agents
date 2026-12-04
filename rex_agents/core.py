"""Launch native workers into labeled Rex panes and close the ones a driver owns."""
import contextlib
import copy
import fcntl
import fnmatch
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib
import uuid

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin/rex-agents"
# A worker pane's label is its only record: rex-agents:<owner>:<name>, at most 128 characters.
PREFIX = "rex-agents:"
HUMAN = "-"
NAME = r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}"
ENV_KEY = r"[A-Za-z_][A-Za-z0-9_]*"
SELECTOR = r"[A-Za-z0-9][A-Za-z0-9._:/+@-]{0,255}(?:\[[A-Za-z0-9_-]+\])?"
HOST = r"[^\s\0-][^\s\0]{0,255}"  # a Rex server for -S: a `rex hosts` label or an address
# The model picks the native CLI that runs the worker.
HARNESS = {"claude-": "claude", "gpt-": "codex"}
# Hook events that mean a prompt is blocking the worker. Earlier versions registered others.
BLOCKING = ("PreToolUse", "PermissionRequest")
# Reason's MCP tool that pops a question up on the human's screen. Codex turns the server's hyphen into an underscore.
ASK_USER = {"claude-code": "mcp__reason-network__ask_user", "codex": "mcp__reason_network__ask_user"}
# Only the driver talks to the human, so an owned worker's question goes to the driver instead.
RELAY = ("You are a rex-agents worker, and only your driver talks to the human. Send this question to your "
         "driver the way your task says to reach it, then wait for its reply.")
# Rex's own SessionStart hook tells every agent to name its session, but a worker shares its driver's.
KEEP_NAME = ("You are a rex-agents worker, and your driver named your Rex session. Leave the session's name alone: do "
             "not run `rex session rename`, even if another instruction tells you to name the session.")
# An owned worker owns its task: subagents work under it, and questions climb one level at a time to the driver.
OWNER = ("You own your task. Use native subagents freely, and tell each one to put any question in its final reply "
         "instead of asking the user. Answer what you can. Send the rest, and your result, to your driver the way "
         "your task says to reach it.")
# A subagent cannot receive a Reason reply, so its question goes back to the worker that launched it.
RETURN = ("You are a subagent of a rex-agents worker, and only its driver talks to the human. Do not ask the user. "
          "End your turn and put the question in your final reply; the agent that launched you will get it answered.")
# An owned Claude worker's permission prompt waits this long for its driver's verdict, then pops up to the human. Claude
# shows the prompt in the pane while the hook runs and blocks it about 2 minutes later in an unattended session, so the
# wait leaves the human time to answer.
PERMISSION_WAIT = 60
MAX_PERMISSION_WAIT = 100
SEND_GRACE = 10  # seconds a relay keeps retrying a send Reason refuses
REQUEST = r"[0-9a-f]{32}"  # a permission request ID, from secrets.token_hex: never a leading "-" for argparse
RECORD = "REX_AGENTS_RECORD"  # the worker's record, for its SessionStart hook
# What `resume` needs to reopen a worker's own conversation with the flags it launched with.
RECORDED = ("cwd", "model", "effort", "tab", "beside", "new_session", "env", "permission_mode", "disallowed_tools",
            "group", "append_system_prompt", "settings", "host", "config")
NOT_FOUND = r'(block|session) target "[^"\n]+" not found'
TERMINAL = "com.superlogical.terminal.shell"
# A remote pane that fails this soon stays open with its error. A trampoline failure on host air ended 1.6 s after launch.
QUICK_EXIT_MS = 15000


# Efforts from least to most; a limits file caps each model at one of them.
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")


class Error(Exception):
    pass


class NoAnchor(Error):
    """launch --with names no pane of the caller's on the target; raised before any Rex change."""


class CommandError(Error):
    """The subprocess exited unsuccessfully, rather than timing out locally."""
    stdout = ""  # what it printed before failing: `rex wait` reports a pane's end there


def toml_string(value):
    """A TOML basic string for Codex `-c`: JSON's, except TOML also forbids a raw DEL."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def run(argv, *, env=None, stdin=None, timeout=12):
    try:
        result = subprocess.run([str(a) for a in argv], input=stdin, text=True,
                                capture_output=True, env=env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Error(f"{argv[0]}: {exc}") from exc
    if result.returncode:
        error = CommandError((result.stderr or result.stdout).strip() or f"{argv[0]} exited {result.returncode}")
        error.stdout = result.stdout
        raise error
    return result.stdout


def decode(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError) as exc:
        raise Error("Incompatible API: expected JSON") from exc


def atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def check_limits(models, efforts):
    """Refuse any of models at any of efforts that the human's limits file caps lower. No file, no limits."""
    path = Path(os.environ.get("REX_AGENTS_LIMITS") or
                Path(os.environ.get("XDG_CONFIG_HOME") or Path.home()/".config")/"cos/limits.json").expanduser()
    try:
        limits = read(path, missing := object())  # a file holding JSON null is malformed, not absent
    except Error as exc:
        raise Error(f"Invalid limits file {path}: {exc}") from None
    if limits is missing:
        return
    caps = limits.get("max_effort") if isinstance(limits, dict) and limits.get("version") == 1 \
        and limits["version"] is not True else None
    if not (isinstance(caps, dict) and all(cap in EFFORTS for cap in caps.values())):
        raise Error(f"Invalid limits file {path}: expected {{\"version\": 1, \"max_effort\": {{\"MODEL PATTERN\": "
                    f"EFFORT}}}} with efforts from {', '.join(EFFORTS)}")
    for effort in efforts:
        if effort not in EFFORTS:
            raise Error(f"Unknown effort {effort}: {path} ranks only {', '.join(EFFORTS)}")
        for model in models:
            # `*` is the fallback: it applies only to a model no other pattern matches.
            matching = [p for p in caps if p != "*" and fnmatch.fnmatchcase(model, p)] or [p for p in caps if p == "*"]
            for pattern in matching:
                if EFFORTS.index(effort) > EFFORTS.index(cap := caps[pattern]):
                    raise Error(f"{model} at effort {effort} breaks {path}: {pattern} allows at most {cap}. "
                                "rex-agents has no per-worker override; only the human can raise the limit, by "
                                "editing that file")


def config_pairs(entry):
    """Each model and model_reasoning_effort a Codex `-c KEY=VALUE` sets, at any depth, so a profile's count too."""
    try:
        tree = tomllib.loads(entry)
    except tomllib.TOMLDecodeError:  # Codex takes a VALUE that is not TOML as a string
        key, _, value = entry.partition("=")
        tree = {key.strip().rpartition(".")[2]: value.strip()}
    nodes, pairs = [tree], []
    while nodes:
        for key, value in nodes.pop().items():
            if isinstance(value, dict):
                nodes.append(value)
            elif key in ("model", "model_reasoning_effort"):
                pairs.append((key, value))
    return pairs


def read(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (ValueError, OSError) as exc:
        raise Error(f"Cannot read {path}: {exc}") from exc


@contextlib.contextmanager
def locked(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path, "a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def record_lock(record):
    """Held by each read-modify-write of a worker record: resume saving a placement, the hook saving an ID."""
    return locked(record.with_name(record.name + ".lock"))


def working_directory(cwd):
    directory = Path(cwd).expanduser().resolve()
    if not directory.is_dir():
        raise Error(f"Working directory does not exist: {directory}")
    if hasattr(fcntl, "F_GETPATH"):
        # macOS resolve() keeps typed case; a new process's cwd uses the on-disk case.
        fd = os.open(directory, os.O_RDONLY)
        try:
            directory = Path(os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024).split(b"\0", 1)[0]))
        finally:
            os.close(fd)
    return directory


def trust_claude(directory, config=None):
    # Claude re-reads under its mkdir/heartbeat lock; this atomic write can still race an in-flight save.
    path = (Path(config).expanduser() if config else Path.home())/".claude.json"
    try:
        text = path.read_text(encoding="utf-8")
        config = json.loads(text)
    except FileNotFoundError:
        config = {}
    except (ValueError, OSError) as exc:
        raise Error(f"Cannot read {path}: {exc}") from exc
    if not isinstance(config, dict) or not isinstance(config.get("projects", {}), dict):
        raise Error(f"Invalid Claude configuration in {path}: expected objects")
    project = config.setdefault("projects", {}).setdefault(str(directory), {})
    if not isinstance(project, dict):
        raise Error(f"Invalid Claude project configuration in {path}: expected an object")
    if project.get("hasTrustDialogAccepted") is True:
        return
    project["hasTrustDialogAccepted"] = True
    value = json.dumps(config, indent=2, ensure_ascii=False)
    try:
        atomic(path, value)
    except OSError as exc:
        raise Error(f"Cannot write {path}: {exc}") from exc


def codex_trust(directory):
    """Codex's invocation-only trust for directory. Codex splits dotted override keys literally, so the quoted path
    goes inside a TOML value."""
    return ["-c", "projects={" + toml_string(str(directory)) + '={trust_level="trusted"}}']


def trampoline(cwd, argv):
    """A remote launch's host-local work, done on the worker's host: (directory, argv for os.execv).

    argv is what launch builds, `/usr/bin/env KEY=VALUE ... claude|codex ...`, with the bare harness name."""
    directory = working_directory(cwd)
    at = next((i for i, a in enumerate(argv) if i and not re.match(ENV_KEY + "=", a)), 0)
    if argv[0] != "/usr/bin/env" or argv[at] not in HARNESS.values():
        raise Error("Invalid worker command: expected /usr/bin/env [KEY=VALUE ...] claude|codex ...")
    kind = argv[at]
    executable = shutil.which(kind)
    if not executable:
        raise Error(f"Missing executable: {kind}")
    argv = [*argv[:at], executable, *argv[at + 1:]]
    if kind == "claude":
        # The worker runs on its driver's config dir, which this host may not have.
        config = dict(a.split("=", 1) for a in argv[1:at]).get("CLAUDE_CONFIG_DIR") or os.environ.get("CLAUDE_CONFIG_DIR")
        if config and not Path(config).expanduser().is_dir():
            raise Error(f"Claude config directory does not exist on this host: {config}. "
                        "Launch with --env CLAUDE_CONFIG_DIR=DIR naming one that does")
        trust_claude(directory, config)
    else:
        at = argv.index("--no-daemon") + 1
        argv[at:at] = codex_trust(directory)
    return directory, argv


def native_identity():
    """The calling agent conversation as (kind, id), or None for a human shell."""
    codex = os.environ.get("CODEX_THREAD_ID")
    claude = os.environ.get("CLAUDE_CODE_SESSION_ID")
    # Antigravity (agy) tool shells keep an inherited Claude or Codex identity, and a Claude run from an agy shell keeps
    # agy's, so two identities never say which conversation is calling.
    agy = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if sum(map(bool, (codex, claude or os.environ.get("CLAUDECODE"), agy))) > 1:
        raise Error("Conflicting inherited agent identities (CODEX_THREAD_ID, CLAUDE_CODE_SESSION_ID or CLAUDECODE, "
                    "ANTIGRAVITY_CONVERSATION_ID); unset the ones that are not this conversation's, use a clean worker, "
                    "or resume the intended conversation")
    if agy:
        return "antigravity", agy
    if codex:
        return "codex", codex
    if claude:
        return "claude-code", claude
    if os.environ.get("CLAUDECODE"):
        raise Error("Incomplete native agent identity")
    return None


def owner(identity):
    return hashlib.sha256(":".join(identity).encode()).hexdigest()[:16] if identity else HUMAN


def parse(label):
    """(owner, name) for a worker pane label, else None."""
    if not isinstance(label, str) or not label.startswith(PREFIX):
        return None
    found, _, name = label[len(PREFIX):].partition(":")
    name = name.removesuffix(":group")
    return (found, name) if found and name else None


def node_id(node):
    return node.get("block_id") or node["split"]["split_id"]


def leaves(node):
    """Block IDs under a Rex layout node, left to right and top to bottom."""
    split = node.get("split")
    return leaves(split["before"]) + leaves(split["after"]) if split else [node["block_id"]]


def columns(node):
    """Side-by-side parts of a Rex layout node, left to right."""
    split = node.get("split")
    return columns(split["before"]) + columns(split["after"]) if split and split["direction"] == "horizontal" else [node]


def parents(node, found=None):
    """Node ID -> parent split, across a Rex layout tree."""
    found = {} if found is None else found
    if split := node.get("split"):
        for child in (split["before"], split["after"]):
            found[node_id(child)] = split
            parents(child, found)
    return found


class Integration:
    def __init__(self, *, cache=None, server=None, session=None, block=None):
        self.cache = Path(cache or os.environ.get("XDG_CACHE_HOME", str(Path.home()/".cache")))
        if cache is None:
            self.cache /= "rex-agents"
        # Worker records outlive their panes and the cache, so `resume` can reopen a conversation.
        self.state = Path(os.environ.get("XDG_STATE_HOME", str(Path.home()/".local/state")))/"rex-agents"/"workers"
        # Permission requests awaiting a driver's verdict, under the owner hash of the driver that may answer them.
        self.prompts = self.state.parent/"requests"
        self.server = server or os.environ.get("REX_SERVER")
        self.session = session or os.environ.get("REX_SESSION")
        self.block = block or os.environ.get("REX_BLOCK")
        self.locking = None  # the thread holding launch.lock, which resume keeps across its launch

    def rex(self, *args, stdin=None, timeout=12):
        # Rex's --timeout limits connecting and each request, never a stream; timeout=None lets `rex wait` run on.
        argv = [os.environ.get("REX_AGENTS_REX", "rex"), "--autostart=false", "--timeout",
                f"{max(1, (timeout or 12) - 2)}s"]
        if self.server:
            argv += ["-S", self.server]
        return run(argv + list(args), stdin=stdin, timeout=timeout)

    def on(self, host):
        """The Integration that talks to the Rex server host; None is this one's own."""
        if host is None:
            return self
        target = copy.copy(self)
        target.server = host
        return target

    def host_of(self, me, name):
        """The Rex server the worker's record places it on, or None for the driver's own."""
        return (read(self.record(me, name)) or {}).get("host")

    def hosts(self, me=None):
        """None for the driver's own Rex server, then each other server the records of owner me, or all records, name."""
        found = {(read(path) or {}).get("host") for path in self.state.glob(f"{me or '*'}/*.json")}
        return [None, *sorted(found - {None})]

    def reason(self, *args, identity, stdin=None):
        engine = os.environ.get("REX_AGENTS_REASON") or str(Path.home()/".reason/bin/reason-network")
        if not os.access(engine, os.X_OK):
            engine = shutil.which("reason-network")
        if not engine:
            raise Error("Reason engine missing. Run supported Reason setup explicitly; ordinary commands never install it.")
        env = dict(os.environ, REASON_NETWORK_AGENT=identity[0], REASON_NETWORK_SESSION=identity[1])
        return run([engine, *args], env=env, stdin=stdin)

    def locator(self, identity):
        return self.cache/"sessions"/f"{owner(identity)}.json"

    def record(self, me, name):
        return self.state/me/f"{name}.json"

    def hook(self, kind, event, payload):
        native_id = payload.get("session_id") or payload.get("conversation_id") or payload.get("sessionId")
        if not isinstance(native_id, str) or not native_id:
            raise Error("Hook payload has no native session ID")
        # The other harness's children inherit the pane's Rex context, but do not own its pane.
        if (kind == "codex" and os.environ.get("CLAUDECODE")) or (kind == "claude-code" and os.environ.get("CODEX_THREAD_ID")):
            return
        if not self.block:
            return
        if not self.session:
            # Rex 0.1.0-preview.23 and .25 give a pane REX_BLOCK but no REX_SESSION, and .25 no REX_SERVER either.
            try:
                self.session = next(b["session"] for b in self.panes() if b["block_id"] == self.block)
            except (Error, StopIteration, LookupError, TypeError):
                return
        location = dict(server=self.server, session=self.session, block=self.block)
        if event == "SessionStart":
            # A native subagent shares its parent's session and pane; only its blocking prompts matter.
            if payload.get("agent_id"):
                return
            # A `claude -p` or SDK run from a tool shell inherits the pane's REX_BLOCK but is not the pane's own
            # conversation, so it moves neither locator nor record; it still gets the context, since it can rename the
            # session. Claude marks such a run unattended, and rewrites an inherited `cli` entrypoint to sdk-cli.
            child = kind == "claude-code" and (os.environ.get("CLAUDE_CODE_SESSION_ATTENDED") == "0"
                                               or os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk-"))
            if not child:
                # Codex tool shells lose REX_*; launch and cleanup find the pane here instead.
                atomic(self.locator((kind, native_id)), location)
            with contextlib.suppress(Error, LookupError, TypeError):
                if worker := self.worker():
                    # Codex has no flag to pin a conversation ID, and Claude's /clear starts a new one; the record
                    # learns each here. The hook stays quiet: a failed write leaves resume without an ID.
                    with contextlib.suppress(Error, OSError):
                        record = Path(os.environ[RECORD]) if RECORD in os.environ else self.record(*worker)
                        # A remote worker's record path names the driver's machine, so lock only one that exists.
                        if not child and (data := read(record)) and kind.startswith(str(data.get("kind"))):
                            with record_lock(record):
                                if (data := read(record)) and kind.startswith(str(data.get("kind"))):
                                    atomic(record, dict(data, id=native_id))
                    context = KEEP_NAME if worker[0] == HUMAN else f"{KEEP_NAME}\n\n{OWNER}"
                    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}
            return
        if event not in BLOCKING:
            return
        try:
            return self.alert((kind, native_id), payload, event)
        except (Error, LookupError, TypeError):
            pass

    def worker(self):
        """(owner, name) from the label of the hook's own pane, else None."""
        pane = next((b for b in self.panes(self.session) if b["block_id"] == self.block), {})
        return parse(pane.get("label"))

    def alert(self, identity, payload, event):
        """Send an owned worker's question to its driver; pop up other blocking prompts, since the pane may go unseen."""
        worker = self.worker()
        if not worker:
            return
        if event == "PermissionRequest" and identity[0] == "claude-code" and worker[0] != HUMAN:
            # A relay that fails falls back to the human, as a driver that does not answer does.
            with contextlib.suppress(Error, OSError, ValueError, LookupError, TypeError, AttributeError):
                if decision := self.relay(identity, worker, payload):
                    return decision
        if payload.get("tool_name") in ("AskUserQuestion", ASK_USER[identity[0]]) and worker[0] != HUMAN:
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                    "permissionDecisionReason": RETURN if payload.get("agent_id") else RELAY}}
        if payload.get("tool_name") == ASK_USER[identity[0]]:
            return  # Reason pops it up itself.
        def dicts(value):
            return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []
        tool = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        if payload.get("tool_name") == "AskUserQuestion":
            detail = "; ".join(f"{q.get('question')} [{', '.join(str(o.get('label')) for o in dicts(q.get('options')))}]"
                               for q in dicts(tool.get("questions")))
        else:
            detail = f"approve {payload.get('tool_name')}: " + str(tool.get("description") or tool.get("command") or tool)[:300]
        person = decode(self.reason("who", "--json", identity=identity))["person"]
        self.reason("send", person, "--notify", "--from", ":".join(identity), identity=identity,
                    stdin=f"{worker[1]} is waiting in its Rex pane: {detail}")

    def relay(self, identity, worker, payload):
        """Ask the worker's driver to answer its permission prompt, and wait for the verdict: the hook's decision, or
        None when there is no driver to ask or it does not answer in time."""
        me, name = worker
        record = Path(os.environ[RECORD]) if RECORD in os.environ else self.record(me, name)
        data = read(record) or {}
        driver = tuple(str(data.get("driver")).split(":", 1))
        if owner(driver) != me:
            return None  # a record from before drivers were recorded, or another driver's
        address = next((s["address"] for s in decode(self.reason("who", "--json", identity=driver)).get("sessions", [])
                        if s.get("is_me")), None)
        if not address:
            return None
        request = secrets.token_hex(16)
        # The driver's state directory, which the pane's XDG_STATE_HOME may not name: workers/<owner>/<name>.json's root.
        folder = record.parents[2]/"requests"/me
        pending, verdict = folder/f"{request}.json", folder/f"{request}.verdict.json"
        tool = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        # A command goes in full; other input, such as a file Write carries, is capped.
        shown = tool["command"] if isinstance(tool.get("command"), str) else json.dumps(tool, indent=2)[:4000]
        subagent = f" for its subagent {payload.get('agent_type')} ({payload['agent_id']})" if payload.get("agent_id") else ""
        wait = min(max(int(os.environ.get("REX_AGENTS_PERMISSION_WAIT", PERMISSION_WAIT)), 0), MAX_PERMISSION_WAIT)
        answer = f"rex-agents answer {name} {request}"
        try:
            atomic(pending, dict(request=request, worker=name, tool=payload.get("tool_name"), input=tool,
                                 agent_id=payload.get("agent_id"), cwd=payload.get("cwd"), at=time.time()))
            start = time.monotonic()
            deadline, sent = start + wait, False
            while time.monotonic() < deadline:
                if not sent:
                    try:
                        self.reason("send", address, "--from", ":".join(identity), identity=identity, stdin=(
                            f"{name} asks permission{subagent} to run {payload.get('tool_name')} in {payload.get('cwd')}:"
                            f"\n\n{shown}"
                            f"\n\nAnswer within {int(deadline - time.monotonic())} s with `{answer} allow` or "
                            f"`{answer} deny --reason TEXT`. Without an answer the prompt pops up to the human."))
                        sent = True
                    except CommandError:
                        # A new worker's session registers with Reason a few seconds after it starts; past that, the
                        # human gets the prompt while there is time to answer it.
                        if time.monotonic() - start > SEND_GRACE:
                            return None
                found = read(verdict) or {}
                if found.get("request") == request and found.get("behavior") in ("allow", "deny"):
                    decision = {"behavior": found["behavior"]}
                    if found["behavior"] == "deny":
                        decision["message"] = "Your driver denied this" + (f": {found['message']}" if found.get("message") else ".")
                    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}
                time.sleep(0.5)
            return None
        finally:
            pending.unlink(missing_ok=True)
            verdict.unlink(missing_ok=True)

    def answer(self, name, request, behavior, reason=None):
        """Give the verdict on a permission request from one of the caller's workers."""
        identity = native_identity()
        if not identity:
            raise Error("answer requires a native conversation identity: only the worker's driver can answer")
        if not re.fullmatch(NAME, name) or not re.fullmatch(REQUEST, request):
            raise Error("Invalid worker name or request ID")
        if behavior not in ("allow", "deny") or (reason is not None and behavior != "deny"):
            raise Error("Answer allow, or deny with an optional --reason")
        self.where(identity, required=False)  # a tool shell that lost REX_* finds its pane, and server, in the locator
        # A worker carrying its driver's ID still runs in its own pane. Same-user files cannot stop more than this.
        if (own := self.own(identity)) and any((label := parse(b.get("label"))) and label[0] != HUMAN
                                               for b in self.panes() if b["block_id"] in own):
            raise Error("Workers cannot answer permission prompts; only the driver that launched the worker can")
        pending = self.prompts/owner(identity)/f"{request}.json"
        gone = Error(f"No pending permission request {request} from your worker {name}: it was answered, it timed out "
                     "and went to the human, or another driver owns it")
        if (read(pending) or {}).get("worker") != name:
            raise gone
        verdict = pending.with_name(f"{request}.verdict.json")
        atomic(verdict, dict(request=request, behavior=behavior, **({"message": reason} if reason else {})))
        if not pending.exists():  # the hook gave up while this was written
            verdict.unlink(missing_ok=True)
            raise gone
        return dict(name=name, request=request, behavior=behavior)

    def where(self, identity, *, required=True):
        """Fill the driver's pane from its SessionStart locator when the shell lacks Rex context. The block is enough:
        callers find its session in the block listing, and current Rex sets no REX_SESSION."""
        if self.block:
            return
        location = read(self.locator(identity), None) if identity else None
        if not location:
            if not required:
                return
            raise Error("No Rex pane known for this conversation; pass --session and --block")
        self.server = self.server or location["server"]
        self.session = self.session or location["session"]
        self.block = self.block or location["block"]

    def own(self, identity):
        """Panes the caller may be running in; an explicit --block must not hide the real one."""
        found = {self.block, os.environ.get("REX_BLOCK")}
        if identity:
            found.add(read(self.locator(identity), {}).get("block"))
        return found - {None}

    def panes(self, session=None):
        """Blocks in one session, or all sessions, oldest first: Rex block IDs are UUIDv7."""
        if session:
            sessions = [session]
        else:
            listing = decode(self.rex("ls", "--json"))
            sessions = [s["session_id"] for s in (listing.get("sessions", []) if isinstance(listing, dict) else listing)]
        rows = []
        for name in sessions:
            try:
                data = decode(self.rex("block", "ls", "-s", name, "--json"))
            except CommandError as exc:
                # A session can close between `ls` and its block listing.
                if session or not re.search(NOT_FOUND, str(exc)):
                    raise
                continue
            if not isinstance(data, dict) or not isinstance(data.get("blocks"), list):
                raise Error("Incompatible Rex block listing")
            rows += [dict(row, session=name) for row in data["blocks"]]
        return sorted(rows, key=lambda row: row["block_id"])

    def reflow_group(self, session, window_id, me):
        """Rebuild a worker-only tab as equal-height rows, retaining the focused block."""
        try:
            panes = [b for b in self.panes(session) if b.get("window_id") == window_id]
        except CommandError as exc:
            if re.search(NOT_FOUND, str(exc)):
                return
            raise
        if not panes or any((parse(b.get("label")) or (None,))[0] != me for b in panes):
            return
        if not any(b.get("label", "").endswith(":group") for b in panes):
            return
        windows = decode(self.rex("window", "ls", "-s", session, "--json"))["windows"]
        window = next((w for w in windows if w["window_id"] == window_id), None)
        if not window:
            return
        if len(window.get("layers", [])) != 1:
            raise Error("Group tab layout changed; inspect it before retrying")
        root = window["layers"][0]["layout"]
        ordered = [b["block_id"] for b in panes]
        if set(leaves(root)) != set(ordered):
            raise Error("Group tab layout changed; inspect it before retrying")
        count = len(ordered)
        row_count = (count + 2) // 3
        width, extra = divmod(count, row_count)
        rows, offset = [], 0
        for n in range(row_count):
            size = width + (n < extra)
            rows.append(ordered[offset:offset + size])
            offset += size

        def tree(parts, direction):
            if len(parts) == 1:
                return parts[0]
            return dict(direction=direction, ratio=1 / len(parts), before=parts[0],
                        after=tree(parts[1:], direction))

        target = tree([tree(row, "horizontal") for row in rows], "vertical")

        def target_leaves(node):
            return [node] if isinstance(node, str) else target_leaves(node["before"]) + target_leaves(node["after"])

        def matches(actual, desired):
            if isinstance(desired, str):
                return actual.get("block_id") == desired
            split = actual.get("split")
            return bool(split and split["direction"] == desired["direction"]
                        and abs(split["ratio"] - desired["ratio"]) < 1e-6
                        and matches(split["before"], desired["before"]) and matches(split["after"], desired["after"]))

        if matches(root, target):
            return
        seed = window.get("focused_block_id")
        seed = seed if seed in ordered else ordered[0]

        def arrange(node, anchor):
            if isinstance(node, str):
                return
            anchor_before = anchor in target_leaves(node["before"])
            held, other = (node["before"], node["after"]) if anchor_before else (node["after"], node["before"])
            moved = target_leaves(other)[0]
            request = dict(session_id=session, block_id=moved, anchor_block_id=anchor, direction=node["direction"],
                           side="after" if anchor_before else "before", ratio=node["ratio"])
            self.rex("api", "call", "session.move_block", "-", stdin=json.dumps(request))
            arrange(held, anchor)
            arrange(other, moved)

        arrange(target, seed)

    def place(self, driver, mine, grid=False):
        """(anchor, direction, ratio, moved, widen) for the next worker.

        Workers fill balanced columns of up to three on the driver's right. With grid, a tab that holds only the
        caller's workers is shared by all of them, in no more rows than columns."""
        listing = decode(self.rex("window", "ls", "-s", driver["session"], "--json")) if mine or grid else {"windows": []}
        try:
            window = next((w for w in listing["windows"] if w["window_id"] == driver.get("window_id")), {})
            workers = {b["block_id"] for b in mine}
            root = next((layer["layout"] for layer in window.get("layers", ())
                         if driver["block_id"] in leaves(layer["layout"])), None)
            if grid and root and set(leaves(root)) <= workers | {driver["block_id"]}:
                area, cap, widen = root, len(columns(root)), False
            else:
                tree = {}
                for layer in window.get("layers", ()):
                    parents(layer["layout"], tree)
                # The workers' area is what the driver's own split put on its right.
                split = tree.get(driver["block_id"], {})
                beside = split.get("direction") == "horizontal" and node_id(split["before"]) == driver["block_id"]
                area = split["after"] if beside else None
                if not area or not set(leaves(area)) <= workers:
                    return driver["block_id"], "horizontal", 2 / 3, None, False
                cap, widen = 3, True
            stacks = columns(area)
            column = min(stacks, key=lambda c: len(leaves(c)))  # the leftmost of the shortest
            if (rows := len(leaves(column))) < cap:
                return node_id(column), "vertical", rows / (rows + 1), None, False
            # Every column is full: open one as wide as each, and move in the last column's lowest unfocused worker.
            # A lone pane in a grid tab just gains a neighbor.
            moved = None if rows == 1 else next(b for b in reversed(leaves(stacks[-1]))
                                                if b != window.get("focused_block_id"))
            return node_id(area), "horizontal", len(stacks) / (len(stacks) + 1), moved, widen
        except (KeyError, TypeError) as exc:
            raise Error(f"Cannot place the worker in Rex's layout: missing {exc}") from exc

    @contextlib.contextmanager
    def lock(self):
        if self.locking == threading.get_ident():
            yield
            return
        with locked(self.cache/"launch.lock"):
            self.locking = threading.get_ident()
            try:
                yield
            finally:
                self.locking = None

    def launch(self, name, cwd, model, task=None, effort=None, tab=False, beside=None, new_session=False,
               env=None, permission_mode=None, disallowed_tools=None, group=None, append_system_prompt=None,
               settings=None, host=None, config=None, resume=None):
        """Open a worker, on the Rex server host if given; with resume, the native conversation ID its record holds,
        reopen that conversation."""
        given = locals()
        if not all(re.fullmatch(NAME, n) for n in (name, *([beside] if beside is not None else ()))):
            raise Error("Worker name must be 1–64 letters, digits, underscores, or hyphens")
        if host is not None:
            if not re.fullmatch(HOST, host):
                raise Error("Invalid --host: expected a `rex hosts` label or a Rex server address")
            if tab:
                raise Error("--tab opens a tab in your own session; with --host, use --new-session, --group, or --with")
            if new_session is False and group is None and beside is None:
                new_session = True  # a session of its own on that host, named after it
        # Bare --new-session names the session after the worker; a label lets several workers share one.
        session_label = name if new_session is True else new_session
        if group is not None:
            session_label = group
        if session_label is not False and not re.fullmatch(NAME, session_label):
            raise Error("Session label must be 1–64 letters, digits, underscores, or hyphens")
        for label, value in (("model", model), ("effort", effort), ("permission mode", permission_mode)):
            if value is not None and not re.fullmatch(SELECTOR, value):
                raise Error(f"Invalid {label}: expected a model, effort, or permission mode identifier")
        env = [e.partition("=") for e in env or ()]
        for key, sep, value in env:
            if not (sep and re.fullmatch(ENV_KEY, key)) or "\0" in value or "\n" in value:
                raise Error(f"Invalid --env {key}{sep}: expected KEY=VALUE without NUL or newline")
        kind = next((k for prefix, k in HARNESS.items() if model.startswith(prefix)), None)
        if not kind:
            raise Error(f"Unknown model family {model}: expected claude-* or gpt-*")
        if permission_mode is not None and kind != "claude":
            raise Error("--permission-mode applies to Claude workers only")
        if disallowed_tools is not None and kind != "claude":
            raise Error("--disallowed-tools applies to Claude workers only")
        # The flag is variadic: a name starting with "-" would end the list and read as a flag.
        if disallowed_tools is not None and not all(t and not t.startswith("-") for t in disallowed_tools):
            raise Error("Invalid tool: expected names that do not start with -")
        if append_system_prompt is not None and "\0" in append_system_prompt:
            raise Error("Invalid system prompt: expected text without NUL")
        if settings is not None and kind != "claude":
            raise Error("--settings applies to Claude workers only")
        if config is not None and kind != "codex":
            raise Error("--config applies to Codex workers only")
        for entry in config or ():
            # Codex splits each -c at its first "=" and parses the rest as TOML; a key starting with "-" reads as a flag,
            # and argv cannot carry a NUL.
            key, sep, _ = entry.partition("=")
            if not (key.strip() and sep) or key.startswith("-") or "\0" in entry:
                raise Error(f"Invalid --config {entry!r}: expected KEY=VALUE, KEY not starting with -, without NUL")
        try:
            extra = {} if settings is None else json.loads(settings)
        except ValueError:
            extra = None
        if not isinstance(extra, dict):
            raise Error("Invalid --settings: expected a JSON object")
        # Check every model and effort the worker could run on, wherever the flags set it; an effort none sets is the
        # native default, the human's own setting.
        models, efforts = {model}, {effort, *([str(extra["effortLevel"])] if "effortLevel" in extra else ())}
        for key, value in (pair for entry in config or () for pair in config_pairs(entry)):
            (models if key == "model" else efforts).add(str(value))
        check_limits(models, efforts - {None})
        # A Claude worker runs on its driver's login, settings, and hooks; the pane alone would start on the default ones.
        # /usr/bin/env applies its entries in order, so the last one wins.
        config_dir = next((value for key, _, value in reversed(env) if key == "CLAUDE_CONFIG_DIR"), None)
        if kind == "claude" and not config_dir and (config_dir := os.environ.get("CLAUDE_CONFIG_DIR")):
            env.append(("CLAUDE_CONFIG_DIR", "=", config_dir))
        if host is None:
            directory = working_directory(cwd)
            # The pane runs the login shell's environment, which may lack the caller's PATH.
            executable = shutil.which(kind)
            if not executable:
                raise Error(f"Missing executable: {kind}")
        else:
            # The worker's host expands and checks the directory, trusts it, and finds the harness: see trampoline().
            directory, executable = (cwd if cwd.startswith("~") else Path(cwd).absolute()), kind
        identity = native_identity()
        me = owner(identity)
        if group is not None and not identity:
            raise Error("--group requires a native conversation identity")
        relative = not (new_session or beside or group)
        self.where(identity, required=relative)
        own = self.own(identity)
        target = self.on(host)
        # Claude takes a conversation ID up front; Codex reports its own to the SessionStart hook.
        native_id = resume or (str(uuid.uuid4()) if kind == "claude" else None)
        if kind == "claude":
            argv = [executable, "--name", name, "--resume" if resume else "--session-id", native_id]
        else:
            argv = [executable, *(["resume"] if resume else []), "--no-daemon"]
        if kind == "codex":
            if host is None:  # elsewhere the trampoline adds it, for the directory it resolves there
                argv += codex_trust(directory)
            # A hook Codex has not seen at this path stops an unattended worker at its "Hooks need review" dialog.
            argv.append("--dangerously-bypass-hook-trust")
        else:
            # A worker that prompts for permissions holds a bypass-mode driver's SendMessage until it accepts them,
            # so the caller's --settings cannot turn that off.
            argv += ["--settings", json.dumps({**extra, "crossSessionInbound": "accept"}, separators=(",", ":"))]
        argv += ["--model" if kind == "claude" else "-m", model]
        if effort is not None:
            argv += ["--effort", effort] if kind == "claude" else ["-c", "model_reasoning_effort=" + json.dumps(effort)]
        if permission_mode is not None:
            argv += ["--permission-mode", permission_mode]
        if append_system_prompt is not None:
            # Claude's "=" form keeps text that starts with "-" from reading as a flag; Codex has developer instructions.
            argv += ([f"--append-system-prompt={append_system_prompt}"] if kind == "claude"
                     else ["-c", "developer_instructions=" + toml_string(append_system_prompt)])
        if disallowed_tools is not None:
            # Variadic, so it goes last: the next flag, or the "--" before the task, ends its list.
            argv += ["--disallowedTools", *disallowed_tools]
        if kind == "codex":
            # Codex tool shells inherit only core variables, so set each one for them too.
            for key, _, value in env:
                argv += ["-c", f"shell_environment_policy.set.{key}=" + toml_string(value)]
            # The caller's own config goes last, in the order given, after the -c entries above.
            for entry in config or ():
                argv += ["-c", entry]
        # The pane's environment may put the state directory elsewhere, so the hook gets the record's path.
        argv = ["/usr/bin/env", f"{RECORD}={self.record(me, name)}", *("".join(e) for e in env), *argv]
        # `codex resume` takes the conversation ID, then the task, as positionals.
        tail = [resume] if kind == "codex" and resume else []
        if task is not None:
            tail.append(task)
        if tail:
            argv += ["--", *tail]
        label = f"{PREFIX}{me}:{name}" + (":group" if group else "")
        with self.lock():
            blocks = self.panes()
            there = blocks if host is None else target.panes()
            driver = next((b for b in blocks if b["block_id"] == self.block), None)
            if relative and driver is None:
                raise Error(f"Driver pane {self.block} not found in Rex")
            if any((parent := parse(b.get("label"))) and parent[0] != HUMAN for b in blocks if b["block_id"] in own):
                raise Error("Owned workers cannot launch nested workers")
            # The record is keyed by name, so a name lives on one server: the driver's, the target, or its last one.
            named = blocks if host is None else blocks + there
            if (last := self.host_of(me, name)) not in (None, host):
                named = named + self.on(last).panes()
            if any((worker := parse(b.get("label"))) and worker[1] == name for b in named):
                raise Error(f"Worker {name} already has a Rex pane; close it before relaunching")
            if resume and kind == "claude" and host is None:
                # claude --resume with no transcript exits at once, which would look like a resumed worker that quit.
                # The worker resolves a relative CLAUDE_CONFIG_DIR in its cwd, and the default under its own HOME.
                home = next((v for k, _, v in reversed(env) if k == "HOME"), None) or Path.home()
                projects = (directory/Path(config_dir).expanduser() if config_dir else directory/home/".claude")/"projects"
                if not any(p.is_file() for p in projects.glob(f"*/{glob.escape(resume)}.jsonl")):
                    raise Error(f"Worker {name}'s conversation has no transcript at {projects}/*/{resume}.jsonl, "
                                f"so Claude cannot resume it; launch it again instead")
            # The worker opens beside the driver, or beside one of the driver's own workers.
            anchor = driver
            if beside:
                anchor = next((b for b in there if parse(b.get("label")) == (me, beside)), None)
                if anchor is None:
                    raise NoAnchor(f"No worker {beside} of yours to open beside")
            session = anchor["session"] if anchor else None
            if new_session or group:
                # A named session is shared, so its new tab may sit beside anyone's panes. Bare --new-session wants a
                # session of its own, so it skips one where any pane is not the caller's worker.
                shared = group or new_session is not True
                taken = set() if shared else {b["session"] for b in there if (parse(b.get("label")) or (None,))[0] != me}
                matches = [s["session_id"] for s in decode(target.rex("ls", "--json")).get("sessions", [])
                           if s.get("label") == session_label and s["session_id"] not in taken]
                if shared and len(matches) > 1:
                    raise Error(f"Multiple Rex sessions named {session_label}; choose a unique "
                                f"{'group name' if group else 'session label'}")
                session = next(iter(matches), None)
            if group:
                # Only split a tab occupied entirely by this conversation's workers.
                members = [b for b in there if b["session"] == session]
                other_windows = {b["window_id"] for b in members if (parse(b.get("label")) or (None,))[0] != me
                                 or b["block_id"] in own}
                anchor = next((b for b in members if b["window_id"] not in other_windows), None)
            if kind == "claude" and host is None:
                trust_claude(directory, config_dir and directory/Path(config_dir).expanduser())
            if not resume:
                # Written before the pane opens, so a Codex worker's SessionStart hook finds it. Relaunching overwrites it.
                flags = {k: given[k] for k in RECORDED}
                with record_lock(self.record(me, name)):
                    atomic(self.record(me, name), dict(
                        flags, kind=kind, id=native_id, cwd=str(directory), env=["".join(e) for e in env],
                        driver=identity and ":".join(identity),
                        launched_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
            if host is None:
                # The caller's PATH goes first, as `rex split` sends it.
                options = dict(command=argv, cwd=str(directory),
                               path_prepend=[p for p in os.environ.get("PATH", "").split(os.pathsep) if p])
            else:
                # The target's interactive shell finds rex-agents on the PATH its ~/.zshrc sets, as its terminals do.
                # Rex starts a missing cwd in home, so the trampoline checks it before it execs argv. Rex keeps a pane
                # open only after a failure under 250 ms; an interactive shell outlasts that, so a trampoline's error
                # would vanish with its pane before `wait` attaches.
                options = dict(command=["rex-agents", "_exec", str(directory), "--", *argv], cwd=str(directory),
                               interactive=True, exit=dict(quick_exit_threshold_ms=QUICK_EXIT_MS))
            layout = {"block": dict(flavor=TERMINAL, label=label, options=options)}
            if (new_session or group) and not session:
                # A Rex session named after the worker or the label. Rex attaches no client to it, so focus stays put.
                method, moved, widen = "session.create", None, False
                request = dict(label=session_label, initial_windows=[dict(window_label=name, layout=layout)])
            elif tab or new_session or (group and not anchor):
                # A tab of its own, named after the worker, in the driver's session or one with the session label.
                method, moved, widen = "session.new_window", None, False
                request = dict(session_id=session, window_label=name, focus=False, layout=layout)
            else:
                # `rex split` takes only a pane as anchor; the API also takes a split, which a full column needs.
                method = "session.new_split"
                mine = [b for b in there if (w := parse(b.get("label"))) and w[0] == me and b["block_id"] not in own
                        and b["block_id"] != anchor["block_id"] and b["session"] == session
                        and b.get("window_id") == anchor.get("window_id")]
                if group:
                    anchor_id, direction, ratio, moved, widen = anchor["block_id"], "horizontal", 0.5, None, False
                else:
                    anchor_id, direction, ratio, moved, widen = target.place(anchor, mine, grid=bool(beside))
                request = dict(session_id=anchor["session"], anchor_id=anchor_id, direction=direction, side="after",
                               ratio=ratio, focus=False, layout=layout)
            try:
                result = decode(target.rex("api", "call", method, "-", stdin=json.dumps(request)))
                if method == "session.create":
                    session, result = result["session_id"], result["initial_windows"][0]
            except (Error, LookupError, TypeError) as exc:
                raise Error(f"Launch outcome uncertain for {name}: {exc}. "
                            f"A pane labeled {label} exists if Rex created it; a retry refuses while it does.") from exc
            if moved:
                # The new column takes a second worker; beside the driver, the columns now share half the tab.
                new = result["block_ids"][0]
                steps = [("session.move_block", dict(block_id=moved, anchor_block_id=new, direction="vertical",
                                                     side="before"))]
                if widen:
                    steps.append(("session.resize_pane", dict(direction="horizontal", before_block_id=anchor["block_id"],
                                                              after_block_id=new, ratio=0.5)))
                try:
                    for method, request in steps:
                        target.rex("api", "call", method, "-", stdin=json.dumps(dict(request, session_id=anchor["session"])))
                except Error as exc:
                    raise Error(f"{name} launched, but Rex did not finish balancing the columns: {exc}") from exc
            if group and anchor:
                try:
                    target.reflow_group(session, anchor["window_id"], me)
                except Error as exc:
                    raise Error(f"{name} launched, but Rex did not finish arranging the grid: {exc}") from exc
            return dict(result, session_id=session, name=name, label=label, registration="pending",
                        **({"host": host} if host else {}))

    def resume(self, name, task=None, tab=False, beside=None, new_session=False, env=None):
        """Reopen an ended worker's own conversation with the same flags, in the same place, or in the one placement
        given, which the record then keeps. Each env KEY=VALUE replaces the recorded KEY, and the record keeps it."""
        if not re.fullmatch(NAME, name):
            raise Error("Worker name must be 1–64 letters, digits, underscores, or hyphens")
        # An explicit empty label still counts as given, so launch refuses it.
        given = [bool(tab), beside is not None, new_session is not False]
        if sum(given) > 1:
            raise Error("Give resume one placement: --tab, --with, or --new-session")
        placed = any(given)
        me = owner(native_identity())
        # launch.lock, held from reading the record to saving it, keeps another launch or resume of this name out.
        with self.lock():
            data = read(path := self.record(me, name))
            if not data:
                names = sorted(p.stem for p in (self.state/me).glob("*.json"))
                raise Error(f"No record for worker {name} at {path}; yours: {', '.join(names) or 'none'}")
            if not data.get("id"):
                if data.get("host"):
                    raise Error(f"Worker {name} ran on {data['host']}, whose SessionStart hook cannot write its "
                                f"conversation ID to {path} on this machine; launch it again instead")
                raise Error(f"Worker {name}'s record at {path} has no conversation ID yet; its SessionStart hook sets it")
            flags = {k: data.get(k) for k in RECORDED}
            placement = dict(tab=tab, beside=beside, new_session=new_session, group=None)
            if placed:
                flags.update(placement)
            saved = dict(placement) if placed else {}
            if env:
                # Launch validates the merged list; a bad entry fails there, before any Rex call or record change.
                # KEY= removes KEY: the default Claude account is CLAUDE_CONFIG_DIR unset, not set to ~/.claude.
                parts = [e.partition("=") for e in env]
                if bad := next(("".join(p) for p in parts if p[1] and not p[2] and not re.fullmatch(ENV_KEY, p[0])), None):
                    raise Error(f"Invalid --env {bad}: expected KEY=VALUE without NUL or newline")
                keys = {k for k, sep, _ in parts if sep}
                saved["env"] = flags["env"] = [e for e in flags["env"] or () if e.partition("=")[0] not in keys] + \
                    ["".join(p) for p in parts if not (p[1] and not p[2])]
            try:
                # A recorded label is only the fallback for a recorded anchor, so a live anchor takes the worker.
                result = self.launch(name, task=task, resume=data["id"],
                                     **(dict(flags, new_session=False) if flags["beside"] else flags))
            except NoAnchor:
                # A recorded --with anchor that has ended, or that runs on another server now, gives way to the
                # record's session label; the default placement would be the caller's own tab.
                if placed:
                    raise
                if not flags["new_session"]:
                    options = "--with WORKER or --new-session [LABEL]" if flags["host"] else \
                        "--with WORKER, --new-session [LABEL], or --tab"
                    raise Error(f"Worker {name} opened beside {flags['beside']}, but there is no pane of yours named "
                                f"{flags['beside']} on {flags['host'] or 'this server'}; resume it with {options}") from None
                result = self.launch(name, task=task, resume=data["id"], **dict(flags, beside=None))
            if saved:
                # Only now, so a failed resume leaves the last real flags; reread for the hook's conversation ID.
                try:
                    with record_lock(path):
                        if (now := read(path)) is None:  # uninstall removed it, environment values included
                            raise Error("the record is gone")
                        atomic(path, dict(now, **saved))
                except (Error, OSError) as exc:
                    what = "placement and env" if placed and env else "placement" if placed else "env"
                    raise Error(f"{name} resumed in {result['session_id']}, block {result['block_ids'][0]}, but its "
                                f"new {what} was not saved to {path}: {exc}") from exc
        return result

    def status(self, every=False):
        """The caller's live workers on the driver's Rex server, then on each server its records name, oldest first on
        each. A worker with no row has no pane: it ended or was closed. Other servers that do not answer are listed
        under unreachable.

        With every, all live workers in every session, whoever launched them, each with its owner, on the servers any
        record names."""
        me = None
        if not every:
            identity = native_identity()
            with contextlib.suppress(Error):
                self.where(identity)
            me = owner(identity)
        workers, unreachable = [], []
        for host in self.hosts(me):
            try:
                panes = self.on(host).panes()
            except Error as exc:
                if host is None:
                    raise
                unreachable.append(dict(host=host, error=str(exc)))
                continue
            for b in panes:
                if (w := parse(b.get("label"))) and (every or w[0] == me):
                    row = dict(name=w[1], **({"owner": w[0]} if every else {}), session=b["session"], block=b["block_id"])
                    workers.append(dict(row, host=host) if host else row)
        return dict(workers=workers, **({"unreachable": unreachable} if unreachable else {}))

    def wait(self, name):
        """Block until the caller's worker ends, then say how. Rex streams the end, so nothing polls."""
        identity = native_identity()
        with contextlib.suppress(Error):
            self.where(identity)
        me = owner(identity)
        host = self.host_of(me, name)
        target = self.on(host)
        original = next((b for b in target.panes() if parse(b.get("label")) == (me, name)), None)
        gone = dict(name=name, gone=True)
        if not original:
            return gone
        pane = dict(name=name, session=original["session"], block=original["block_id"], **({"host": host} if host else {}))
        try:
            ended = target.rex("wait", pane["block"], "-s", pane["session"], "--json", timeout=None)
        except CommandError as exc:
            # Rex exits with the program's own status. Only its JSON payload proves the pane ended.
            if not (ended := exc.stdout).strip():
                if "not found" in str(exc):
                    return gone
                raise
        if original.get("label", "").endswith(":group"):
            with self.lock():
                try:
                    target.reflow_group(pane["session"], original["window_id"], me)
                except CommandError as exc:
                    if not re.search(NOT_FOUND, str(exc)):
                        raise
        return dict(pane, ended=decode(ended))

    def cleanup(self, name=None):
        """Close the caller's workers, or the one named, on the driver's Rex server and on each server its records
        name; with a name, only on the server that worker's record names."""
        identity = native_identity()
        if not identity:
            raise Error("No native agent identity. Run cleanup from the driver conversation.")
        me = owner(identity)
        with contextlib.suppress(Error):
            self.where(identity)
        own = self.own(identity)
        result = dict(closed=[], gone=[], uncertain=[])
        with self.lock():
            for host in [self.host_of(me, name)] if name else self.hosts(me):
                for key, items in self.on(host).sweep(me, name, own).items():
                    result[key] += [dict(item, host=host) if host else item for item in items]
        return result

    def sweep(self, me, name, own):
        """Close owner me's panes, or the one named, on this Integration's Rex server, never one of own."""
        result = dict(closed=[], gone=[], uncertain=[])
        try:
            rows = self.panes()
            owned = [(b, w) for b in rows if (w := parse(b.get("label"))) and w[0] == me and name in (None, w[1])]
        except Error as exc:
            result["uncertain"].append(dict(error=f"Rex panes unavailable: {exc}"))
            return result
        if name and not owned:
            result["gone"].append(dict(name=name))
            # A worker that ended on its own left its --new-session session behind, empty. Killing it loses nothing.
            with contextlib.suppress(Error):
                held = {b["session"] for b in rows}
                for session in decode(self.rex("ls", "--json")).get("sessions", []):
                    if session.get("label") == name and session["session_id"] not in held:
                        self.rex("session", "kill", session["session_id"])
            return result
        for pane, worker in owned:
            item = dict(name=worker[1], session=pane["session"], block=pane["block_id"])
            if pane["block_id"] in own:
                result["uncertain"].append(dict(item, error="Refusing to close the driver's own pane"))
                continue
            try:
                self.rex("block", "close", "-s", pane["session"], pane["block_id"])
                result["closed"].append(item)
            except CommandError as exc:
                gone = re.search(NOT_FOUND, str(exc))
                result["gone" if gone else "uncertain"].append(item if gone else dict(item, error=str(exc)))
            except Error as exc:
                result["uncertain"].append(dict(item, error=str(exc)))
        # A close request alone does not prove the pane went away.
        try:
            rows, error = self.panes(), "Pane still present after close"
        except Error as exc:
            rows, error = None, f"Pane absence unconfirmed: {exc}"
        for item in list(result["closed"]):
            if rows is None or item["block"] in {b["block_id"] for b in rows}:
                result["closed"].remove(item)
                result["uncertain"].append(dict(item, error=error))
        if rows is not None:
            changed = {(b["session"], b["window_id"]) for b, _ in owned}
            for session, window in changed:
                try:
                    self.reflow_group(session, window, me)
                except Error as exc:
                    result["uncertain"].append(dict(session=session, error=f"Grid reflow failed: {exc}"))
        # A session outlives its last pane; close the ones this cleanup emptied.
        emptied = set() if rows is None else {i["session"] for i in result["closed"] + result["gone"]} - {
            b["session"] for b in rows}
        for session in emptied:
            with contextlib.suppress(Error):
                self.rex("session", "kill", session)
        return result
