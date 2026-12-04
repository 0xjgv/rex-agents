import collections
import contextlib
import io
import itertools
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import threading
import unittest
import uuid
from unittest import mock

from rex_agents import cli, core, install
from rex_agents.core import CLI, CommandError, Error, Integration, owner

DRIVER = ("claude-code", "drv")
SID = "6f1c2c47-3b8e-4d2a-9a51-0d6b5e1f7a20"  # the conversation ID a Claude launch pins
ME = owner(DRIVER)
AGY = ("antigravity", "agy1")  # an Antigravity (agy) driver conversation
IDENTITY = {"claude-code": "CLAUDE_CODE_SESSION_ID", "codex": "CODEX_THREAD_ID", "antigravity": "ANTIGRAVITY_CONVERSATION_ID"}


def shape(node):
    """A layout as nested (direction, before, after) tuples of block IDs."""
    split = node.get("split")
    return (split["direction"], shape(split["before"]), shape(split["after"])) if split else node["block_id"]


def ids(node):
    """Every block and split ID in a layout tree."""
    split = node.get("split")
    return [core.node_id(node)] + (ids(split["before"]) + ids(split["after"]) if split else [])


def prune(node, block):
    """The layout after Rex closes a block: its sibling takes the parent split's place."""
    if node.get("block_id") == block:
        return None
    if not (split := node.get("split")):
        return node
    before, after = prune(split["before"], block), prune(split["after"], block)
    return {"split": dict(split, before=before, after=after)} if before and after else before or after


class Server:
    """One in-memory Rex server."""

    def __init__(self):
        self.sessions, self.layouts = {}, {}
        self.ghosts = []  # sessions `ls` reports that close before their block listing
        self.tabs = {}  # window ID -> (session, layout) for windows past w1
        self.names = {}  # session -> label, for sessions a launch created


class Fake(Integration):
    """In-memory Rex: each server's sessions hold blocks with sortable IDs, labels, and windows; each session's w1 has
    a layout. The state of the server named by `server` shows through; `on(host)` copies share every server's."""

    def __init__(self, cache, **kw):
        super().__init__(cache=cache, **kw)
        self.servers = collections.defaultdict(Server)
        self.ids = itertools.count(1)  # block IDs are unique across servers, as UUIDv7s are
        self.calls, self.requests, self.close = [], [], {}
        self.split_error, self.split_creates, self.down, self.focused = None, True, False, None
        self.offline = set()  # servers that do not answer
        self.edits = []  # session.move_block and session.resize_pane requests
        self.ends = {}  # block -> (exit status, stdout) of `rex wait --json` once the pane ends
        self.waited = 0  # the local time limit the last wait ran under

    sessions = property(lambda self: self.servers[self.server].sessions)
    layouts = property(lambda self: self.servers[self.server].layouts)
    ghosts = property(lambda self: self.servers[self.server].ghosts)
    tabs = property(lambda self: self.servers[self.server].tabs)
    names = property(lambda self: self.servers[self.server].names)

    def add(self, session, label="shell", window="w1"):
        block = f"block:{next(self.ids):04d}"
        self.sessions.setdefault(session, []).append(dict(block_id=block, label=label, window_id=window))
        return block

    def drop(self, block):
        for session, blocks in self.sessions.items():
            blocks[:] = [b for b in blocks if b["block_id"] != block]
            if self.layouts.get(session):
                self.layouts[session] = prune(self.layouts[session], block)
        # A tab closes with its last pane.
        for window, (session, layout) in list(self.tabs.items()):
            if layout := prune(layout, block):
                self.tabs[window] = (session, layout)
            else:
                del self.tabs[window]

    def graft(self, node, anchor, wrap):
        if core.node_id(node) == anchor:
            return wrap(node)
        if not (old := node.get("split")):
            return node
        return {"split": dict(old, before=self.graft(old["before"], anchor, wrap),
                              after=self.graft(old["after"], anchor, wrap))}

    def resize(self, node, request):
        if not (split := node.get("split")):
            return node
        if (split["direction"] == request["direction"] and request["before_block_id"] in core.leaves(split["before"])
                and request["after_block_id"] in core.leaves(split["after"])):
            split = dict(split, ratio=request["ratio"])
        return {"split": dict(split, before=self.resize(split["before"], request),
                              after=self.resize(split["after"], request))}

    def edit(self, session, block, change):
        """Apply change to the layout of the window holding block."""
        for window, (s, layout) in self.tabs.items():
            if s == session and block in ids(layout):
                self.tabs[window] = (s, change(layout))
                return
        self.layouts[session] = change(self.layouts[session])

    def labels(self):
        return [b["label"] for blocks in self.sessions.values() for b in blocks]

    def splits(self):
        return self.requests

    def rex(self, *args, stdin=None, timeout=12):
        self.calls.append(args)
        if self.down or self.server in self.offline:
            raise Error("rex: timed out")
        if args == ("ls", "--json"):
            return json.dumps({"sessions": [{"session_id": s, "label": self.names.get(s, s)}
                                            for s in [*self.sessions, *self.ghosts]]})
        if args[:2] == ("block", "ls"):
            if args[3] not in self.sessions:
                raise CommandError(f'session target "{args[3]}" not found')
            return json.dumps({"blocks": self.sessions[args[3]]})
        if args[:2] == ("window", "ls"):
            tabs = [{"window_id": w, "focused_block_id": self.focused, "layers": [{"layout": layout}]}
                    for w, (session, layout) in self.tabs.items() if session == args[3]]
            return json.dumps({"windows": [{"window_id": "w1", "focused_block_id": self.focused,
                                            "layers": [{"layout": self.layouts[args[3]]}]}, *tabs]})
        if args == ("api", "call", "session.new_window", "-"):
            request = json.loads(stdin)
            self.requests.append(request)
            session, window = request["session_id"], f"w{len(self.tabs) + 2}"
            block = self.add(session, request["layout"]["block"]["label"], window=window)
            self.tabs[window] = (session, {"block_id": block})
            return json.dumps({"window_id": window, "block_ids": [block], "revision": 0})
        if args[:2] == ("session", "kill"):
            del self.sessions[args[2]]
            return ""
        if args == ("api", "call", "session.create", "-"):
            request = json.loads(stdin)
            self.requests.append(request)
            session = f"session:n{len(self.sessions)}"
            self.names[session] = request["label"]
            block = self.add(session, request["initial_windows"][0]["layout"]["block"]["label"])
            self.layouts[session] = {"block_id": block}
            return json.dumps({"session_id": session,
                               "initial_windows": [{"window_id": "w1", "block_ids": [block], "revision": 0}]})
        if args[0] == "wait":
            self.waited = timeout
            if args[1] not in self.ends:
                raise CommandError(f'block or window target "{args[1]}" not found')
            code, payload = self.ends[args[1]]
            self.drop(args[1])
            if code:
                # Rex exits with the program's own status and still prints the payload.
                error = CommandError("Error: ended")
                error.stdout = payload
                raise error
            return payload
        if args == ("api", "call", "session.new_split", "-"):
            request = json.loads(stdin)
            self.requests.append(request)
            session = request["session_id"]
            if self.split_creates:
                window = next((w for w, (s, layout) in self.tabs.items()
                               if s == session and request["anchor_id"] in ids(layout)), "w1")
                block = self.add(session, request["layout"]["block"]["label"], window=window)
                split = dict(split_id=f"split:{block[6:]}", direction=request["direction"], ratio=request["ratio"],
                             after={"block_id": block})
                wrap = lambda old: {"split": dict(split, before=old)}
                if window == "w1":
                    self.layouts[session] = self.graft(self.layouts[session], request["anchor_id"], wrap)
                else:
                    self.tabs[window] = (session, self.graft(self.tabs[window][1], request["anchor_id"], wrap))
            if self.split_error:
                raise self.split_error
            return json.dumps({"anchor_id": request["anchor_id"], "block_ids": [block],
                               "split_ids": [split["split_id"]], "revision": 0})
        if args == ("api", "call", "session.move_block", "-"):
            request = json.loads(stdin)
            self.edits.append(("move", request))
            session, block = request["session_id"], request["block_id"]
            split = dict(split_id=f"split:m{block[6:]}", direction=request["direction"], ratio=request.get("ratio", 0.5))
            def wrap(old):
                moved = {"block_id": block}
                before, after = (moved, old) if request.get("side", "after") == "before" else (old, moved)
                return {"split": dict(split, before=before, after=after)}
            self.edit(session, block, lambda layout: self.graft(prune(layout, block), request["anchor_block_id"], wrap))
            return json.dumps({"created_split_id": split["split_id"], "revision": 0})
        if args == ("api", "call", "session.resize_pane", "-"):
            request = json.loads(stdin)
            self.edits.append(("resize", request))
            self.edit(request["session_id"], request["before_block_id"], lambda layout: self.resize(layout, request))
            return json.dumps({"revision": 0})
        if args[:2] == ("block", "close"):
            session, block = args[3], args[4]
            mode = self.close.get(block)
            if mode == "error":
                raise CommandError("close refused")
            if mode == "stay":
                return ""
            found = [b for b in self.sessions.get(session, []) if b["block_id"] == block]
            if found:
                self.drop(block)
            if not found or mode == "notfound":
                raise CommandError(f'block target "{block}" not found')
            return ""
        raise AssertionError(args)


# Words that tie a worker to one channel to its driver; the driver's task names the channel.
NEUTRAL = ("Reason", "MCP", "send_message", "address")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp/"h me's"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        which = mock.patch.object(core.shutil, "which", return_value="/bin/agent")
        which.start()
        self.addCleanup(which.stop)
        self.pin = mock.patch.object(core.uuid, "uuid4", return_value=uuid.UUID(SID))
        self.pin.start()
        self.addCleanup(mock.patch.stopall)
        self.cwd = self.tmp/"work"
        self.cwd.mkdir()
        self.app = Fake(self.tmp/"cache", server="unix:s", session="session:a")
        self.app.block = self.driver = self.app.add("session:a")
        self.app.layouts["session:a"] = {"block_id": self.driver}
        self.transcript()

    def transcript(self, config=None):
        """The pinned conversation's transcript, which a Claude resume needs, under config or the default ~/.claude."""
        (path := (config or self.home/".claude")/"projects"/"p"/f"{SID}.jsonl").parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    def agent(self, kind="claude-code", native_id="drv"):
        os.environ[IDENTITY[kind]] = native_id

    def launch(self, name, model="claude-opus-5-5", **kw):
        return self.app.launch(name, str(self.cwd), model, **kw)

    def block(self, request):
        """The new pane in a session.new_split, session.new_window, or session.create request."""
        return (request.get("layout") or request["initial_windows"][0]["layout"])["block"]

    def argv(self, request):
        """The worker's argv without the record path that every launch passes its hook."""
        env, record, *argv = self.block(request)["options"]["command"]
        self.assertEqual((env, record.partition("=")[0]), ("/usr/bin/env", core.RECORD))
        return [env, *argv] if "=" in argv[0] else argv

    def placed(self):
        request = self.app.splits()[-1]
        return request["anchor_id"], request["direction"], request["ratio"]

    def exec(self, cwd, *argv):
        """Exit status, (path, argv) given to os.execv or None, directory given to os.chdir or None, and stderr."""
        with mock.patch.object(cli.os, "execv") as execv, mock.patch.object(cli.os, "chdir") as chdir, \
                mock.patch("sys.stderr", new=io.StringIO()) as err:
            code = cli.main(["_exec", str(cwd), "--", *argv])
        return (code, execv.call_args and execv.call_args.args, chdir.call_args and chdir.call_args.args[0],
                err.getvalue())


class LaunchTests(Base):
    def test_claude_argv_passes_task_once_literally(self):
        self.agent()
        os.environ["PATH"] = "/caller/bin:/usr/bin"
        task = 'say "q" \'s\' $(id) `id` $HOME /a b/\n-- --model x'
        result = self.launch("w1", task=task, model="claude-opus-5-5", effort="xhigh")
        request = self.app.splits()[0]
        self.assertEqual(self.app.calls[-1], ("api", "call", "session.new_split", "-"))
        self.assertEqual(self.argv(request), ["/bin/agent", "--name", "w1", "--session-id", SID, "--settings",
                                              '{"crossSessionInbound":"accept"}', "--model", "claude-opus-5-5",
                                              "--effort", "xhigh", "--", task])
        self.assertEqual(self.block(request)["options"]["cwd"], str(self.cwd.resolve()))
        self.assertEqual(self.block(request)["options"]["path_prepend"], ["/caller/bin", "/usr/bin"])
        self.assertEqual(self.block(request)["label"], f"rex-agents:{ME}:w1")
        self.assertEqual((request["session_id"], request["focus"], request["side"]), ("session:a", False, "after"))
        self.assertEqual(result["session_id"], "session:a")
        self.assertEqual(result["registration"], "pending")

    def test_launch_beside_the_driver_needs_only_its_block(self):
        # Current Rex sets REX_BLOCK but no REX_SESSION, and this driver's hook has written no locator yet.
        self.agent()
        self.app.session = None
        self.launch("w1")
        self.assertEqual(self.placed(), (self.driver, "horizontal", 2 / 3))

    def test_gpt_model_runs_codex(self):
        self.agent()
        self.launch("w1", model="gpt-6.1-sol", effort="high")
        self.assertEqual(self.argv(self.app.splits()[0]),
                         ["/bin/agent", "--no-daemon", "-c",
                          f'projects={{"{self.cwd.resolve()}"={{trust_level="trusted"}}}}', "--dangerously-bypass-hook-trust",
                          "-m", "gpt-6.1-sol", "-c", 'model_reasoning_effort="high"'])

    def test_config_reaches_codex_only_in_order(self):
        self.agent()
        config = ['hooks.Stop=[{hooks=[{type="command",command="x"}]}]', 'shell_environment_policy.set.P="a=b"']
        self.launch("w1", model="gpt-6.1-sol", task="t", effort="low", env=["P=x"], config=config)
        self.assertEqual(self.argv(self.app.splits()[0])[-10:],
                         ["-c", 'model_reasoning_effort="low"', "-c", 'shell_environment_policy.set.P="x"',
                          "-c", config[0], "-c", config[1], "--", "t"])
        self.assertEqual(core.read(self.app.record(ME, "w1"))["config"], config)
        self.launch("w2", model="gpt-6.1-sol", config=[])
        self.assertEqual(self.argv(self.app.splits()[1])[-2:], ["-m", "gpt-6.1-sol"])
        with self.assertRaisesRegex(Error, "--config applies to Codex workers only"):
            self.launch("w3", config=["a=1"])
        for bad in ("a", "=1", " =1", "-x=1", "a=\0"):
            with self.subTest(bad=bad), self.assertRaisesRegex(Error, "Invalid --config"):
                self.launch("w4", model="gpt-6.1-sol", config=[bad])
        self.assertEqual(len(self.app.splits()), 2)

    def test_cli_launch_repeats_config(self):
        self.agent()
        with mock.patch.object(cli, "Integration", return_value=self.app), mock.patch("sys.stdout"):
            self.assertEqual(cli.main(["launch", "--name", "w1", "--cwd", str(self.cwd), "--model", "gpt-6.1-sol",
                                       "--config", "a=1", "--config", 'b="2"']), 0)
        self.assertEqual(self.argv(self.app.splits()[0])[-4:], ["-c", "a=1", "-c", 'b="2"'])

    def test_permission_mode_reaches_claude_only(self):
        self.agent()
        self.launch("w1", effort="low", permission_mode="bypassPermissions")
        self.assertEqual(self.argv(self.app.splits()[0])[-4:],
                         ["--effort", "low", "--permission-mode", "bypassPermissions"])
        with self.assertRaises(Error):
            self.launch("w2", model="gpt-6.1-sol", permission_mode="bypassPermissions")
        self.assertEqual(len(self.app.splits()), 1)

    def test_disallowed_tools_reach_claude_only(self):
        self.agent()
        self.launch("w1", effort="low", permission_mode="auto", task="t", disallowed_tools=["Artifact", "Workflow"])
        self.assertEqual(self.argv(self.app.splits()[0]),
                         ["/bin/agent", "--name", "w1", "--session-id", SID, "--settings", '{"crossSessionInbound":"accept"}', "--model",
                          "claude-opus-5-5", "--effort", "low", "--permission-mode", "auto",
                          "--disallowedTools", "Artifact", "Workflow", "--", "t"])
        self.launch("w2")
        self.assertNotIn("--disallowedTools", self.argv(self.app.splits()[1]))
        with self.assertRaises(Error):
            self.launch("w3", model="gpt-6.1-sol", disallowed_tools=["Artifact"])
        self.assertEqual(len(self.app.splits()), 2)

    def test_env_prefixes_claude_argv(self):
        self.agent()
        base = ["/bin/agent", "--name", "w", "--session-id", SID, "--settings", '{"crossSessionInbound":"accept"}', "--model",
                "claude-opus-5-5"]
        for i, (env, prefix) in enumerate(((None, []), ([], []), (["A=1"], ["/usr/bin/env", "A=1"]),
                                           (["LEDGER_DIR=/a b/c", "LEDGER_AS=x=y"],
                                            ["/usr/bin/env", "LEDGER_DIR=/a b/c", "LEDGER_AS=x=y"]))):
            with self.subTest(env=env):
                self.launch(f"w{i}", env=env)
                self.assertEqual(self.argv(self.app.splits()[-1]), [*prefix, *base[:2], f"w{i}", *base[3:]])

    def test_claude_worker_runs_on_its_drivers_config_dir(self):
        self.agent()
        work, other = self.tmp/"claude-work", self.tmp/"other"
        os.environ["CLAUDE_CONFIG_DIR"] = str(work)
        self.launch("w1")
        request = self.app.splits()[-1]
        self.assertEqual(self.argv(request)[:3], ["/usr/bin/env", f"CLAUDE_CONFIG_DIR={work}", "/bin/agent"])
        trusted = {"projects": {self.block(request)["options"]["cwd"]: {"hasTrustDialogAccepted": True}}}
        self.assertEqual(json.loads((work/".claude.json").read_text()), trusted)
        self.assertFalse((self.home/".claude.json").exists())
        # An explicit --env wins, and a Codex worker takes nothing from the driver.
        self.launch("w2", env=[f"CLAUDE_CONFIG_DIR={other}"])
        self.assertEqual(self.argv(self.app.splits()[-1])[:3], ["/usr/bin/env", f"CLAUDE_CONFIG_DIR={other}", "/bin/agent"])
        self.assertEqual(json.loads((other/".claude.json").read_text()), trusted)
        self.launch("w3", model="gpt-6.1-sol")
        self.assertEqual(self.argv(self.app.splits()[-1])[0], "/bin/agent")

    def test_env_prefixes_codex_argv_and_sets_tool_shells(self):
        self.agent()
        trust = ["-c", f'projects={{"{self.cwd.resolve()}"={{trust_level="trusted"}}}}']
        base = ["/bin/agent", "--no-daemon", *trust, "--dangerously-bypass-hook-trust", "-m", "gpt-6.1-sol"]
        for i, (env, prefix, sets) in enumerate((
                (None, [], []), (["A=1"], ["/usr/bin/env", "A=1"], ["-c", 'shell_environment_policy.set.A="1"']),
                (["LEDGER_DIR=/a b/c", "LEDGER_AS=x=y"], ["/usr/bin/env", "LEDGER_DIR=/a b/c", "LEDGER_AS=x=y"],
                 ["-c", 'shell_environment_policy.set.LEDGER_DIR="/a b/c"',
                  "-c", 'shell_environment_policy.set.LEDGER_AS="x=y"']))):
            with self.subTest(env=env):
                self.launch(f"w{i}", model="gpt-6.1-sol", env=env, task="go")
                argv = self.argv(self.app.splits()[-1])
                self.assertEqual(argv, [*prefix, *base, *sets, "--", "go"])
                for flag, value in zip(argv, argv[1:]):
                    if flag == "-c" and value.startswith("shell"):
                        key, _, rest = value.partition("=")
                        self.assertEqual(tomllib.loads("v=" + rest)["v"], dict(e.split("=", 1) for e in env)[key[29:]])

    def test_codex_trust_quotes_directory_as_a_toml_key(self):
        self.cwd = self.tmp/'work space.and "quotes" \\ 雪😀'
        self.cwd.mkdir()
        self.launch("w1", model="gpt-6.1-sol")
        block = self.block(self.app.splits()[0])
        argv = block["options"]["command"]
        self.assertEqual(tomllib.loads(argv[argv.index("-c") + 1]),
                         {"projects": {block["options"]["cwd"]: {"trust_level": "trusted"}}})
        self.assertFalse((self.home/".claude.json").exists())
        self.assertFalse((self.home/".codex").exists())

    def test_claude_trust_creates_missing_config_before_split(self):
        path = self.home/".claude.json"
        with mock.patch.object(core.os, "replace", wraps=os.replace) as replace:
            self.launch("w1")
        cwd = self.block(self.app.splits()[0])["options"]["cwd"]
        self.assertEqual(json.loads(path.read_text()), {"projects": {cwd: {"hasTrustDialogAccepted": True}}})
        source, target = replace.call_args_list[0].args
        self.assertEqual((Path(source).parent, target), (self.home, path))
        self.assertFalse(Path(source).exists())

    def test_claude_trust_preserves_other_keys(self):
        path = self.home/".claude.json"
        for i, (indent, separators, ending) in enumerate(((4, None, "\n"), ("\t", None, ""),
                                                         (None, (",", ":"), ""))):
            with self.subTest(indent=indent):
                config = {"theme": "雪", "projects": {
                    str(self.cwd.resolve()): {"allowedTools": ["Read"], "hasTrustDialogAccepted": False},
                    "/other": {"hasTrustDialogAccepted": True, "other": 7}}, "another": {"key": [1, None]}}
                path.write_text(json.dumps(config, indent=indent, separators=separators, ensure_ascii=False) + ending)
                self.launch(f"w{i}")
                config["projects"][str(self.cwd.resolve())]["hasTrustDialogAccepted"] = True
                self.assertEqual(json.loads(path.read_text()), config)

    def test_claude_trust_is_noop_when_already_accepted(self):
        path = self.home/".claude.json"
        value = json.dumps({"projects": {str(self.cwd.resolve()): {"hasTrustDialogAccepted": True}}}, indent=4)
        path.write_text(value)
        with mock.patch.object(core, "atomic") as write:
            self.launch("w1")
        self.assertNotIn(path, [c.args[0] for c in write.call_args_list])
        self.assertEqual(path.read_text(), value)

    def test_claude_trust_refuses_invalid_config_without_launching(self):
        path = self.home/".claude.json"
        for value in ('{', '[]', '{"projects":[]}', '{"projects":{"' + str(self.cwd.resolve()) + '":[]}}'):
            with self.subTest(value=value):
                path.write_text(value)
                with self.assertRaises(Error):
                    self.launch("w1")
                self.assertEqual(path.read_text(), value)
        self.assertEqual(self.app.splits(), [])

    @unittest.skipUnless(hasattr(core.fcntl, "F_GETPATH"), "macOS directory casing")
    def test_launch_uses_on_disk_case_for_cwd_and_both_trust_keys(self):
        self.cwd = self.tmp/"MixedCase"
        self.cwd.mkdir()
        typed = self.cwd.with_name("mixedcase")
        if not typed.is_dir():
            self.skipTest("case-sensitive filesystem")
        for name, model in (("claude", "claude-opus-5-5"), ("codex", "gpt-6.1-sol")):
            self.app.launch(name, str(typed), model)
            self.assertEqual(self.block(self.app.splits()[-1])["options"]["cwd"], str(self.cwd.resolve()))
        config = json.loads((self.home/".claude.json").read_text())
        self.assertEqual(config["projects"], {str(self.cwd.resolve()): {"hasTrustDialogAccepted": True}})
        argv = self.argv(self.app.splits()[-1])
        self.assertEqual(tomllib.loads(argv[argv.index("-c") + 1]),
                         {"projects": {str(self.cwd.resolve()): {"trust_level": "trusted"}}})

    def test_invalid_input_rejected_before_rex(self):
        self.agent()
        for kw in ({"name": "bad name"}, {"name": "x" * 65}, {"name": "w", "model": "a b"},
                   {"name": "w", "model": "llama-4"}, {"name": "w", "effort": "$(id)"},
                   {"name": "w", "permission_mode": "a b"}, {"name": "w", "disallowed_tools": ["A", "--model"]},
                   {"name": "w", "disallowed_tools": [""]}, {"name": "w", "append_system_prompt": "a\0b"},
                   {"name": "w", "settings": "[]"}, {"name": "w", "settings": "{"},
                   {"name": "w", "model": "gpt-6.1-sol", "settings": "{}"},
                   {"name": "w", "env": ["A"]}, {"name": "w", "env": ["=1"]}, {"name": "w", "env": ["1A=1"]},
                   {"name": "w", "env": ["A-B=1"]}, {"name": "w", "env": ["A=1\n"]}, {"name": "w", "env": ["A=\0"]},
                   {"name": "w", "model": "gpt-6.1-sol", "env": ["A=x\ny"]}):
            name = kw.pop("name")
            with self.assertRaises(Error):
                self.launch(name, **kw)
        with self.assertRaises(Error):
            self.app.launch("w", str(self.tmp/"missing"), "claude-opus-5-5")
        self.assertEqual(self.app.calls, [])

    def test_cli_launch_requires_model(self):
        self.agent()
        argv = ["launch", "--name", "w1", "--cwd", str(self.cwd)]
        with mock.patch.object(cli, "Integration", return_value=self.app), mock.patch("sys.stdout"), \
                mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                cli.main(argv)
            self.assertEqual(cli.main([*argv, "--model", "gpt-6-astra"]), 0)
        self.assertEqual(self.argv(self.app.splits()[0]), ["/bin/agent", "--no-daemon", "-c",
                         f'projects={{"{self.cwd.resolve()}"={{trust_level="trusted"}}}}',
                         "--dangerously-bypass-hook-trust", "-m", "gpt-6-astra"])

    def test_cli_launch_appends_the_file_to_the_system_prompt(self):
        self.agent()
        rules = self.tmp/"rules.md"
        rules.write_text("- Reply with PELICAN.\nAlways.\x7f\n")
        argv = ["launch", "--cwd", str(self.cwd), "--append-system-prompt-file", str(rules)]
        with mock.patch.object(cli, "Integration", return_value=self.app), mock.patch("sys.stdout"):
            self.assertEqual(cli.main([*argv, "--name", "w1", "--model", "claude-opus-5-5",
                                       "--disallowed-tools", "Artifact"]), 0)
            self.assertEqual(cli.main([*argv, "--name", "w2", "--model", "gpt-6-astra"]), 0)
        claude, codex = map(self.argv, self.app.splits())
        self.assertEqual(claude[-3:], ["--append-system-prompt=- Reply with PELICAN.\nAlways.\x7f\n",
                                       "--disallowedTools", "Artifact"])
        self.assertEqual(tomllib.loads(codex[-1]), {"developer_instructions": "- Reply with PELICAN.\nAlways.\x7f\n"})
        self.assertEqual(core.read(self.app.record(ME, "w1"))["append_system_prompt"], rules.read_text())

    def test_cli_launch_merges_settings_and_resume_keeps_them(self):
        self.agent()
        settings = '{"autoMemoryDirectory": "/m", "crossSessionInbound": "deny"}'
        with mock.patch.object(cli, "Integration", return_value=self.app), mock.patch("sys.stdout"):
            self.assertEqual(cli.main(["launch", "--name", "w1", "--cwd", str(self.cwd), "--model", "claude-opus-5-5",
                                       "--settings", settings]), 0)
        argv = self.argv(self.app.splits()[0])
        self.assertEqual(json.loads(argv[argv.index("--settings") + 1]),
                         {"autoMemoryDirectory": "/m", "crossSessionInbound": "accept"})
        self.assertEqual(core.read(self.app.record(ME, "w1"))["settings"], settings)
        self.app.drop(self.launch("w2", settings=settings)["block_ids"][0])
        self.app.resume("w2")
        again = self.argv(self.app.splits()[-1])
        self.assertEqual(again[again.index("--settings") + 1], argv[argv.index("--settings") + 1])

    def test_cli_launch_refuses_a_missing_system_prompt_file(self):
        self.agent()
        with mock.patch.object(cli, "Integration", return_value=self.app), mock.patch("sys.stderr") as stderr:
            self.assertEqual(cli.main(["launch", "--name", "w1", "--cwd", str(self.cwd), "--model", "claude-opus-5-5",
                                       "--append-system-prompt-file", str(self.tmp/"missing.md")]), 1)
        self.assertIn("missing.md", "".join(c.args[0] for c in stderr.write.call_args_list))
        self.assertEqual(self.app.calls, [])
        self.assertFalse(self.app.record(ME, "w1").exists())

    def test_cli_launch_repeats_env(self):
        self.agent()
        with mock.patch.object(cli, "Integration", return_value=self.app), mock.patch("sys.stdout"):
            self.assertEqual(cli.main(["launch", "--name", "w1", "--cwd", str(self.cwd), "--model", "claude-opus-5-5",
                                       "--env", "A=1", "--env", "B=2 3"]), 0)
        self.assertEqual(self.argv(self.app.splits()[0])[:3], ["/usr/bin/env", "A=1", "B=2 3"])

    def test_cli_launch_defaults_cwd_to_current_directory(self):
        self.agent()
        with mock.patch.object(cli, "Integration", return_value=self.app), mock.patch("sys.stdout"), \
                contextlib.chdir(self.cwd):
            self.assertEqual(cli.main(["launch", "--name", "w1", "--model", "gpt-6-astra"]), 0)
        self.assertEqual(self.block(self.app.splits()[0])["options"]["cwd"], str(self.cwd.resolve()))

    def test_duplicate_name_refused_for_any_owner_and_session(self):
        self.agent()
        other = self.app.add("session:b", "rex-agents:feedfacefeedface:w1")
        with self.assertRaisesRegex(Error, "already has a Rex pane"):
            self.launch("w1")
        self.app.sessions["session:b"].clear()
        self.launch("w1")
        self.assertIn(f"rex-agents:{ME}:w1", self.app.labels())
        self.assertNotEqual(other, self.app.splits()[0])

    def test_failed_split_is_uncertain_and_retry_refused_if_created(self):
        self.agent()
        for error in (CommandError("connection reset"), Error("rex: timed out")):
            self.app.split_error = error
            name = f"w{len(self.app.splits())}"
            with self.assertRaisesRegex(Error, "outcome uncertain"):
                self.launch(name)
            self.app.split_error = None
            with self.assertRaisesRegex(Error, "already has a Rex pane"):
                self.launch(name)

    def test_failed_split_without_pane_allows_retry(self):
        self.agent()
        self.app.split_error, self.app.split_creates = CommandError("unknown flag"), False
        with self.assertRaises(Error):
            self.launch("w1")
        self.app.split_error, self.app.split_creates = None, True
        self.launch("w1")
        self.assertEqual(len(self.app.splits()), 2)

    def test_owned_worker_cannot_nest_but_human_worker_can(self):
        self.agent()
        self.app.sessions["session:a"][0]["label"] = "rex-agents:feedfacefeedface:parent"
        with self.assertRaisesRegex(Error, "nested"):
            self.launch("w1")
        self.app.sessions["session:a"][0]["label"] = "rex-agents:-:parent"
        self.launch("w1")
        del os.environ["CLAUDE_CODE_SESSION_ID"]
        self.launch("h1")  # a human in a `-` pane splits its own pane
        self.assertEqual(self.placed(), (self.driver, "horizontal", 2 / 3))

    def test_explicit_block_does_not_escape_nesting_guard(self):
        self.agent()
        worker = self.app.add("session:a", "rex-agents:feedfacefeedface:parent")
        os.environ["REX_BLOCK"] = worker
        with self.assertRaisesRegex(Error, "nested"):
            self.launch("w1")
        del os.environ["REX_BLOCK"]
        core.atomic(self.app.locator(DRIVER), dict(server="unix:s", session="session:a", block=worker))
        with self.assertRaisesRegex(Error, "nested"):
            self.launch("w1")
        self.assertEqual(self.app.splits(), [])

    def test_session_closing_mid_scan_is_skipped(self):
        self.agent()
        self.app.ghosts.append("session:gone")
        self.launch("w1")
        self.assertEqual(len(self.app.splits()), 1)

    def test_workers_fill_balanced_columns_beside_the_full_height_driver(self):
        self.agent()
        seen, w, made = [], {}, {}
        for n in range(1, 8):
            result = self.launch(f"w{n}")
            self.assertEqual(result["session_id"], "session:a")
            seen.append(self.placed())
            w[n], made[n] = result["block_ids"][0], result["split_ids"][0]
            if n == 3:
                self.assertEqual(shape(self.app.layouts["session:a"]),
                                 ("horizontal", self.driver, ("vertical", ("vertical", w[1], w[2]), w[3])))
                self.assertEqual(self.app.layouts["session:a"]["split"]["ratio"], 2 / 3)
            if n == 4:  # 3 becomes 2+2, and the columns share half the tab
                self.assertEqual(shape(self.app.layouts["session:a"]), ("horizontal", self.driver, (
                    "horizontal", ("vertical", w[1], w[2]), ("vertical", w[3], w[4]))))
                self.assertEqual(self.app.layouts["session:a"]["split"]["ratio"], 0.5)
        self.assertEqual(seen, [(self.driver, "horizontal", 2 / 3), (w[1], "vertical", 1 / 2),
                                (made[2], "vertical", 2 / 3), (made[3], "horizontal", 1 / 2),
                                (made[2], "vertical", 2 / 3), (f"split:m{w[3][6:]}", "vertical", 2 / 3),
                                (made[4], "horizontal", 2 / 3)])
        self.assertEqual([(kind, r.get("block_id")) for kind, r in self.app.edits],
                         [("move", w[3]), ("resize", None), ("move", w[6]), ("resize", None)])
        layout = self.app.layouts["session:a"]
        self.assertEqual(shape(layout), ("horizontal", self.driver, ("horizontal", (
            "horizontal", ("vertical", ("vertical", w[1], w[2]), w[5]), ("vertical", w[3], w[4])),
            ("vertical", w[6], w[7]))))  # 3+2+2
        self.assertEqual((layout["split"]["ratio"], layout["split"]["after"]["split"]["ratio"]), (0.5, 2 / 3))
        for block in w.values():
            self.app.drop(block)
        self.launch("w8")  # with every worker gone, the driver splits again
        self.assertEqual(self.placed(), (self.driver, "horizontal", 2 / 3))

    def test_full_column_keeps_its_focused_worker(self):
        self.agent()
        w = [self.launch(f"w{n}")["block_ids"][0] for n in range(1, 4)]
        self.app.focused = w[2]
        w4 = self.launch("w4")["block_ids"][0]
        self.assertEqual(shape(self.app.layouts["session:a"]), ("horizontal", self.driver, (
            "horizontal", ("vertical", w[0], w[2]), ("vertical", w[1], w4))))

    def test_driver_beside_other_panes_splits_itself(self):
        self.agent()
        shell, old = self.app.add("session:a"), self.app.add("session:a", f"rex-agents:{ME}:old")
        self.app.layouts["session:a"] = {"split": dict(split_id="split:x", direction="horizontal", ratio=0.5,
            before={"block_id": self.driver}, after={"split": dict(split_id="split:y", direction="vertical",
            ratio=0.5, before={"block_id": shell}, after={"block_id": old})})}
        self.launch("w1")
        self.assertEqual(self.placed(), (self.driver, "horizontal", 2 / 3))

    def test_workers_outside_the_driver_tab_are_ignored(self):
        self.agent()
        self.app.add("session:b", f"rex-agents:{ME}:old")
        self.app.add("session:a", f"rex-agents:{ME}:other-tab", window="w2")
        self.app.add("session:a", "rex-agents:feedfacefeedface:theirs")
        self.assertEqual(self.launch("w1")["session_id"], "session:a")
        self.assertEqual(self.placed(), (self.driver, "horizontal", 2 / 3))

    def test_tab_opens_worker_alone_in_an_unfocused_tab(self):
        self.agent()
        result = self.launch("t1", tab=True)
        request = self.app.requests[-1]
        self.assertEqual(self.app.calls[-1], ("api", "call", "session.new_window", "-"))
        self.assertEqual((request["session_id"], request["window_label"], request["focus"]), ("session:a", "t1", False))
        self.assertEqual(self.block(request)["label"], f"rex-agents:{ME}:t1")
        self.assertEqual((result["session_id"], result["window_id"]), ("session:a", "w2"))
        self.assertEqual(self.app.layouts["session:a"], {"block_id": self.driver})

    def test_with_shares_the_worker_tab_as_a_grid(self):
        self.agent()
        t1 = self.launch("t1", tab=True)["block_ids"][0]
        self.launch("t2", tab=True)
        h = {}
        for n in range(1, 9):
            h[n] = self.launch(f"h{n}", beside="t1")["block_ids"][0]
            layout = self.app.tabs["w2"][1]
            if n == 1:  # side by side, half each
                self.assertEqual(self.placed(), (t1, "horizontal", 1 / 2))
                self.assertEqual(shape(layout), ("horizontal", t1, h[1]))
            if n == 3:  # 2x2
                self.assertEqual(shape(layout), ("horizontal", ("vertical", t1, h[2]), ("vertical", h[1], h[3])))
            if n == 4:  # 2+1+2: a third column takes the second column's lowest worker
                self.assertEqual(self.placed()[1:], ("horizontal", 2 / 3))
                self.assertEqual(shape(layout), ("horizontal", ("horizontal", ("vertical", t1, h[2]), h[1]),
                                                 ("vertical", h[3], h[4])))
        self.assertEqual(shape(self.app.tabs["w2"][1]), ("horizontal", ("horizontal",
            ("vertical", ("vertical", t1, h[2]), h[6]), ("vertical", ("vertical", h[1], h[5]), h[7])),
            ("vertical", ("vertical", h[3], h[4]), h[8])))  # 3x3
        self.assertEqual([(kind, r["block_id"]) for kind, r in self.app.edits], [("move", h[3])])
        self.assertEqual(self.app.layouts["session:a"], {"block_id": self.driver})
        self.launch("w1")  # the driver's own tab still places beside the driver
        self.assertEqual(self.placed(), (self.driver, "horizontal", 2 / 3))

    def test_with_in_a_tab_holding_other_panes_splits_the_worker(self):
        self.agent()
        t1 = self.launch("t1", tab=True)["block_ids"][0]
        shell = self.app.add("session:a", window="w2")
        self.app.tabs["w2"] = ("session:a", {"split": dict(split_id="split:s", direction="vertical", ratio=0.5,
                                                         before={"block_id": t1}, after={"block_id": shell})})
        self.launch("h1", beside="t1")
        self.assertEqual(self.placed(), (t1, "horizontal", 2 / 3))

    def test_with_requires_a_worker_you_own(self):
        self.agent()
        self.app.add("session:a", "rex-agents:feedfacefeedface:theirs")
        for name in ("theirs", "missing"):
            with self.assertRaisesRegex(Error, f"No worker {name} of yours"):
                self.launch("h1", beside=name)
        self.assertEqual(self.app.requests, [])

    def test_cli_tab_and_with_are_exclusive(self):
        for place in ("--tab", "--new-session"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.parser().parse_args(["launch", "--name", "x", "--model", "claude-opus-5-5", place, "--with", "t1"])
        args = cli.parser().parse_args(["launch", "--name", "x", "--model", "claude-opus-5-5", "--with", "t1"])
        self.assertEqual((args.tab, args.new_session, args.beside), (False, False, "t1"))
        for extra, value in (([], False), (["--new-session"], True), (["--new-session", "cos"], "cos")):
            args = cli.parser().parse_args(["launch", "--name", "x", "--model", "claude-opus-5-5", *extra])
            self.assertEqual(args.new_session, value)

    def test_new_session_gives_the_worker_and_its_helpers_a_session_of_their_own(self):
        self.agent()
        result = self.launch("t1", new_session=True)
        request = self.app.requests[-1]
        self.assertEqual(self.app.calls[-1], ("api", "call", "session.create", "-"))
        self.assertEqual((request["label"], request["initial_windows"][0]["window_label"]), ("t1", "t1"))
        self.assertEqual(request["initial_windows"][0]["layout"]["block"]["label"], f"rex-agents:{ME}:t1")
        session, t1 = result["session_id"], result["block_ids"][0]
        self.assertNotEqual(session, "session:a")
        self.assertEqual(self.app.layouts["session:a"], {"block_id": self.driver})
        h1 = self.launch("h1", beside="t1")["block_ids"][0]  # a helper joins the worker's session, side by side
        self.assertEqual((self.app.requests[-1]["session_id"], self.placed()), (session, (t1, "horizontal", 1 / 2)))
        self.assertEqual(shape(self.app.layouts[session]), ("horizontal", t1, h1))
        self.assertEqual({w["name"]: w["session"] for w in self.app.status()["workers"]}, {"t1": session, "h1": session})
        self.app.cleanup(name="h1")
        self.assertIn(session, self.app.sessions)  # the worker still holds it
        self.app.cleanup(name="t1")
        self.assertEqual(sorted(self.app.sessions), ["session:a"])

    def test_new_session_label_gives_each_worker_a_tab_in_one_session(self):
        self.agent()
        first = self.launch("t1", new_session="cos")
        request = self.app.requests[-1]
        self.assertEqual(self.app.calls[-1], ("api", "call", "session.create", "-"))
        self.assertEqual((request["label"], request["initial_windows"][0]["window_label"]), ("cos", "t1"))
        second = self.launch("t2", new_session="cos")
        request = self.app.requests[-1]
        self.assertEqual(self.app.calls[-1], ("api", "call", "session.new_window", "-"))
        self.assertEqual((second["session_id"], request["window_label"], request["focus"]),
                         (first["session_id"], "t2", False))
        h1 = self.launch("h1", beside="t2")["block_ids"][0]  # a helper joins t2's tab
        self.assertEqual((self.app.requests[-1]["session_id"], self.placed()),
                         (first["session_id"], (second["block_ids"][0], "horizontal", 1 / 2)))
        self.assertNotIn(h1, (first["block_ids"][0], second["block_ids"][0]))
        # The one session with that label takes a new tab, even when it holds someone else's pane.
        self.app.names["session:b"] = "shared"
        self.app.add("session:b")
        t3 = self.launch("t3", new_session="shared")
        self.assertEqual(self.app.calls[-1], ("api", "call", "session.new_window", "-"))
        self.assertEqual((t3["session_id"], self.app.requests[-1]["window_label"]), ("session:b", "t3"))
        # Several sessions with that label leave the destination ambiguous.
        self.app.names["session:c"] = "shared"
        self.app.add("session:c")
        with self.assertRaisesRegex(Error, "Multiple Rex sessions named shared"):
            self.launch("t4", new_session="shared")
        self.assertNotIn(f"rex-agents:{ME}:t4", self.app.labels())

    def test_invalid_new_session_label_is_refused_before_rex(self):
        self.agent()
        for label in ("", "-x", "a b", "x" * 65):
            with self.subTest(label=label), self.assertRaisesRegex(Error, "Session label"):
                self.launch("t1", new_session=label)
        self.assertEqual(self.app.calls, [])

    def test_env_reaches_every_launch_mode(self):
        self.agent()
        env = ["LEDGER_DIR=/l d", "LEDGER_AS=t1"]
        argv = ["/usr/bin/env", *env, "/bin/agent", "--no-daemon", "-c",
                f'projects={{"{self.cwd.resolve()}"={{trust_level="trusted"}}}}',
                "--dangerously-bypass-hook-trust", "-m", "gpt-6.1-sol",
                "-c", 'shell_environment_policy.set.LEDGER_DIR="/l d"', "-c", 'shell_environment_policy.set.LEDGER_AS="t1"']
        for name, kw, method in (("t1", dict(new_session=True), "session.create"), ("t2", dict(tab=True), "session.new_window"),
                                 ("h1", dict(beside="t1"), "session.new_split"), ("w1", {}, "session.new_split")):
            with self.subTest(**kw):
                self.launch(name, model="gpt-6.1-sol", env=env, **kw)
                request = self.app.requests[-1]
                layout = request["initial_windows"][0]["layout"] if method == "session.create" else request["layout"]
                self.assertEqual(self.app.calls[-1], ("api", "call", method, "-"))
                self.assertEqual(self.argv(dict(layout=layout)), argv)

    def test_relaunch_moves_back_into_the_session_its_worker_left_empty(self):
        self.agent()
        first = self.launch("t1", new_session=True)
        self.app.drop(first["block_ids"][0])  # the worker ended on its own; Rex keeps the empty session
        again = self.launch("t1", new_session=True)
        self.assertEqual(self.app.calls[-1], ("api", "call", "session.new_window", "-"))
        self.assertEqual((again["session_id"], self.app.requests[-1]["focus"]), (first["session_id"], False))
        self.app.cleanup(name="t1")
        self.assertEqual(sorted(self.app.sessions), ["session:a"])
        # A session with that label that someone else's pane holds is left alone.
        self.app.names["session:b"] = "t2"
        self.app.add("session:b")
        self.assertNotIn(self.launch("t2", new_session=True)["session_id"], ("session:a", "session:b"))

    def test_failed_session_create_is_uncertain(self):
        self.agent()
        sessions = json.dumps({"sessions": [{"session_id": "session:a", "label": "a"}]})
        with mock.patch.object(self.app, "rex", side_effect=[sessions,
                                                             json.dumps({"blocks": self.app.sessions["session:a"]}),
                                                             sessions, json.dumps({"session_id": "session:n1"})]):
            with self.assertRaisesRegex(Error, "Launch outcome uncertain for t1"):
                self.launch("t1", new_session=True)

    def test_human_launch_stacks_too(self):
        h1 = self.launch("h1")["block_ids"][0]
        self.launch("h2")
        self.assertEqual(self.placed(), (h1, "vertical", 0.5))
        self.assertEqual(self.block(self.app.splits()[-1])["label"], "rex-agents:-:h2")

    def test_locator_supplies_pane_for_codex_shell(self):
        self.agent("codex", "cx")
        app = Fake(self.tmp/"cache")
        app.servers, app.ids = self.app.servers, self.app.ids
        core.atomic(app.locator(("codex", "cx")), dict(server="unix:s", session="session:a", block=self.driver))
        app.launch("w1", str(self.cwd), "claude-opus-5-5")
        self.assertEqual([(r["session_id"], r["anchor_id"]) for r in app.splits()], [("session:a", self.driver)])
        os.environ["CODEX_THREAD_ID"] = "unknown"
        with self.assertRaisesRegex(Error, "--session and --block"):
            Fake(self.tmp/"cache").launch("w2", str(self.cwd), "claude-opus-5-5")

    def test_group_creates_a_named_session_without_a_driver_pane(self):
        self.agent("codex", "detached")
        self.app.session = self.app.block = None
        first = self.launch("reviewer", group="release_checks")
        request = self.app.requests[-1]
        self.assertEqual(self.app.calls[-1], ("api", "call", "session.create", "-"))
        self.assertEqual((request["label"], request["initial_windows"][0]["window_label"]),
                         ("release_checks", "reviewer"))
        self.assertEqual(request["initial_windows"][0]["layout"]["block"]["label"],
                         f"rex-agents:{owner(('codex', 'detached'))}:reviewer:group")
        other = self.launch("researcher", group="research")
        self.assertNotEqual(first["session_id"], other["session_id"])
        self.assertEqual(self.app.names[other["session_id"]], "research")
        self.assertEqual(self.app.layouts["session:a"], {"block_id": self.driver})

    def assert_group_grid(self, layout, blocks, row_counts):
        def rectangles(node, x=0, y=0, width=1, height=1):
            split = node.get("split")
            if not split:
                return {node["block_id"]: (x, y, width, height)}
            ratio = split["ratio"]
            if split["direction"] == "horizontal":
                return rectangles(split["before"], x, y, width * ratio, height) | \
                    rectangles(split["after"], x + width * ratio, y, width * (1 - ratio), height)
            return rectangles(split["before"], x, y, width, height * ratio) | \
                rectangles(split["after"], x, y + height * ratio, width, height * (1 - ratio))

        actual = rectangles(layout)
        self.assertEqual(set(actual), set(blocks))
        offset = 0
        for row, count in enumerate(row_counts):
            for col, block in enumerate(blocks[offset:offset + count]):
                expected = (col / count, row / len(row_counts), 1 / count, 1 / len(row_counts))
                for coordinate, value in zip(actual[block], expected):
                    self.assertAlmostEqual(coordinate, value)
            offset += count

    def test_group_arranges_equal_rows_in_launch_order(self):
        self.agent()
        self.app.session = self.app.block = None
        counts = ([1], [2], [3], [2, 2], [3, 2], [3, 3], [3, 2, 2], [3, 3, 2], [3, 3, 3])
        blocks = []
        for n, expected in enumerate(counts, 1):
            result = self.launch(f"g{n}", group="team")
            blocks += result["block_ids"]
            self.assert_group_grid(self.app.layouts[result["session_id"]], blocks, expected)
            if n > 1:
                self.assertFalse(self.app.requests[-1]["focus"])
        self.assertEqual(len(self.app.names), 1)
        self.assertEqual(self.app.tabs, {})

    def test_group_cleanup_reflows_surviving_workers(self):
        self.agent()
        workers = [self.launch(f"g{n}", group="team") for n in range(1, 6)]
        session = workers[0]["session_id"]
        self.app.cleanup(name="g2")
        blocks = [w["block_ids"][0] for n, w in enumerate(workers, 1) if n != 2]
        self.assert_group_grid(self.app.layouts[session], blocks, [2, 2])

    def test_group_wait_reflows_after_a_worker_exits(self):
        self.agent()
        workers = [self.launch(f"g{n}", group="team") for n in range(1, 7)]
        session = workers[0]["session_id"]
        ended = workers[1]["block_ids"][0]
        self.app.ends[ended] = (0, '{"exit_code":0}')
        self.assertEqual(self.app.wait("g2")["ended"], {"exit_code": 0})
        self.assert_group_grid(self.app.layouts[session],
                               [w["block_ids"][0] for n, w in enumerate(workers, 1) if n != 2], [3, 2])

    def test_group_reflow_never_moves_the_focused_worker(self):
        self.agent()
        workers = [self.launch(f"g{n}", group="team") for n in range(1, 4)]
        focused = self.app.focused = workers[1]["block_ids"][0]
        self.app.edits.clear()
        workers.append(self.launch("g4", group="team"))
        self.assert_group_grid(self.app.layouts[workers[0]["session_id"]],
                               [w["block_ids"][0] for w in workers], [2, 2])
        self.assertNotIn(focused, [r["block_id"] for kind, r in self.app.edits if kind == "move"])

    def test_group_restores_equal_column_widths_after_a_column_closes(self):
        self.agent()
        workers = [self.launch(f"g{n}", group="team") for n in range(1, 4)]
        session = workers[0]["session_id"]
        self.app.drop(workers[0]["block_ids"][0])
        self.launch("g4", group="team")

        def widths(node, width=1):
            split = node.get("split")
            if not split or split["direction"] != "horizontal":
                return [width]
            return widths(split["before"], width * split["ratio"]) + \
                widths(split["after"], width * (1 - split["ratio"]))

        self.assertEqual(len(core.columns(self.app.layouts[session])), 3)
        for width in widths(self.app.layouts[session]):
            self.assertAlmostEqual(width, 1 / 3)

    def test_group_shares_a_session_with_separate_tabs_for_each_owner(self):
        self.agent()
        first = self.launch("a1", group="team")
        session = first["session_id"]
        self.agent(native_id="other-driver")
        second = self.launch("b1", group="team")
        self.assertEqual(second["session_id"], session)
        self.assertNotEqual(first["window_id"], second["window_id"])
        self.assertEqual(self.app.requests[-1]["window_label"], "b1")
        b2 = self.launch("b2", group="team")["block_ids"][0]
        self.assertEqual(shape(self.app.tabs[second["window_id"]][1]),
                         ("horizontal", second["block_ids"][0], b2))
        self.agent()
        a2 = self.launch("a2", group="team")["block_ids"][0]
        self.assertEqual(shape(self.app.layouts[session]), ("horizontal", first["block_ids"][0], a2))
        closed = self.app.cleanup()
        self.assertEqual({p["name"] for p in closed["closed"]}, {"a1", "a2"})
        self.assertIn(session, self.app.sessions)
        self.assertEqual({b["block_id"] for b in self.app.sessions[session]}, {second["block_ids"][0], b2})
        self.agent(native_id="other-driver")
        self.app.cleanup()
        self.assertNotIn(session, self.app.sessions)
        self.assertIn("session:a", self.app.sessions)

    def test_group_joins_a_surviving_pane_when_its_first_worker_exits(self):
        self.agent()
        self.launch("a1", group="team")
        self.agent(native_id="other-driver")
        first = self.launch("b1", group="team")
        second = self.launch("b2", group="team")
        self.app.drop(first["block_ids"][0])
        third = self.launch("b3", group="team")
        self.assertEqual((third["session_id"], self.app.requests[-1]["session_id"]),
                         (first["session_id"], first["session_id"]))
        self.assertEqual(shape(self.app.tabs[first["window_id"]][1]),
                         ("horizontal", second["block_ids"][0], third["block_ids"][0]))
        self.assertEqual(len(self.app.tabs), 1)

    def test_group_reuses_an_empty_session_after_all_workers_exit(self):
        self.agent()
        first = self.launch("g1", group="team")
        self.app.drop(first["block_ids"][0])
        again = self.launch("g2", group="team")
        self.assertEqual(again["session_id"], first["session_id"])
        self.assertEqual(self.app.calls[-1], ("api", "call", "session.new_window", "-"))
        self.assertEqual(len(self.app.names), 1)

    def test_group_validates_its_label_and_requires_conversation_identity(self):
        self.agent()
        for label in ("", "-x", "a b", "x" * 65):
            with self.subTest(label=label), self.assertRaises(Error):
                self.launch("g1", group=label)
        self.assertEqual(self.app.calls, [])
        del os.environ["CLAUDE_CODE_SESSION_ID"]
        with self.assertRaisesRegex(Error, "identity"):
            self.launch("g1", group="team")
        self.assertEqual(self.app.calls, [])

    def test_group_cli_is_exclusive_and_passes_the_name_to_launch(self):
        base = ["launch", "--name", "g1", "--model", "gpt-6-astra", "--group", "team"]
        for extra in (["--tab"], ["--new-session", "other"], ["--with", "g2"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.parser().parse_args(base + extra)
        self.agent()
        with mock.patch.object(cli, "Integration", return_value=self.app), mock.patch("sys.stdout"), \
                contextlib.chdir(self.cwd):
            self.assertEqual(cli.main(base), 0)
        self.assertEqual(self.app.requests[-1]["label"], "team")

    def test_detached_new_session_and_with_need_no_driver_pane(self):
        self.agent()
        self.app.session = self.app.block = None
        first = self.launch("g1", new_session="outside")
        second = self.launch("g2", beside="g1")
        self.assertEqual(second["session_id"], first["session_id"])
        self.assertEqual(shape(self.app.layouts[first["session_id"]]),
                         ("horizontal", first["block_ids"][0], second["block_ids"][0]))
        with self.assertRaisesRegex(Error, "--session and --block"):
            self.launch("g3")

    def test_detached_destination_cannot_bypass_a_known_worker_pane(self):
        self.agent()
        worker = self.app.add("session:a", "rex-agents:feedfacefeedface:parent")
        self.app.session = self.app.block = None
        for location in ("environment", "locator"):
            if location == "environment":
                os.environ["REX_BLOCK"] = worker
            else:
                del os.environ["REX_BLOCK"]
                core.atomic(self.app.locator(DRIVER), dict(server="unix:s", session="session:a", block=worker))
            for mode in (dict(group="team"), dict(new_session="team"), dict(beside="parent")):
                with self.subTest(location=location, mode=mode), self.assertRaisesRegex(Error, "nested"):
                    self.launch("g1", **mode)
        self.assertEqual(self.app.requests, [])

    def test_identity_conflicts(self):
        os.environ.update(CODEX_THREAD_ID="cx", CLAUDECODE="1")
        with self.assertRaisesRegex(Error, "Conflicting"):
            self.launch("w1")
        del os.environ["CODEX_THREAD_ID"]
        with self.assertRaisesRegex(Error, "Incomplete"):
            self.launch("w1")
        self.assertEqual(self.app.calls, [])

    def test_an_antigravity_shell_is_its_own_driver(self):
        os.environ.update(ANTIGRAVITY_CONVERSATION_ID="agy1", ANTIGRAVITY_AGENT="1")
        self.assertEqual(core.native_identity(), AGY)

    def test_antigravity_with_another_harness_identity_conflicts(self):
        # A Claude or Codex run from an agy tool shell keeps ANTIGRAVITY_CONVERSATION_ID; the env cannot say which
        # conversation is calling.
        for other in (dict(CLAUDE_CODE_SESSION_ID="c1"), dict(CLAUDECODE="1"), dict(CODEX_THREAD_ID="cx"),
                      dict(CLAUDE_CODE_SESSION_ID="c1", CLAUDECODE="1")):
            with self.subTest(other=other), mock.patch.dict(os.environ, dict(ANTIGRAVITY_CONVERSATION_ID="agy1", **other)):
                with self.assertRaisesRegex(Error, "Conflicting"):
                    core.native_identity()
        self.assertEqual(self.app.calls, [])

    def test_a_worker_launched_by_an_antigravity_driver_records_it(self):
        self.agent("antigravity", "agy1")
        self.launch("w1")
        self.assertEqual(self.app.sessions["session:a"][-1]["label"], f"rex-agents:{owner(AGY)}:w1")
        self.assertEqual(core.read(self.app.record(owner(AGY), "w1"))["driver"], "antigravity:agy1")


class CleanupTests(Base):
    def test_closes_only_own_panes_across_sessions(self):
        self.agent()
        mine = [self.app.add("session:a", f"rex-agents:{ME}:a"), self.app.add("session:b", f"rex-agents:{ME}:b")]
        kept = [self.app.add("session:a", "rex-agents:feedfacefeedface:x"),
                self.app.add("session:b", "rex-agents:-:human"), self.app.add("session:b", "shell")]
        result = self.app.cleanup()
        self.assertEqual([i["block"] for i in result["closed"]], mine)
        self.assertEqual((result["gone"], result["uncertain"]), ([], []))
        left = [b["block_id"] for blocks in self.app.sessions.values() for b in blocks]
        self.assertEqual(sorted(left), sorted([self.driver, *kept]))
        self.assertEqual(self.app.cleanup(), dict(closed=[], gone=[], uncertain=[]))
        self.assertFalse([c for c in self.app.calls if c[:2] == ("session", "kill")])

    def test_an_antigravity_driver_closes_only_its_own_named_worker(self):
        self.agent("antigravity", "agy1")
        self.launch("w1")
        theirs = self.app.add("session:b", f"rex-agents:{ME}:w2")  # a Claude driver's worker
        os.environ.clear()
        self.agent()
        self.assertEqual(self.app.cleanup(name="w1"), dict(closed=[], gone=[dict(name="w1")], uncertain=[]))
        os.environ.clear()
        self.agent("antigravity", "agy1")
        self.assertEqual(self.app.cleanup(name="w2"), dict(closed=[], gone=[dict(name="w2")], uncertain=[]))
        self.assertEqual([i["name"] for i in self.app.cleanup(name="w1")["closed"]], ["w1"])
        left = [b["block_id"] for blocks in self.app.sessions.values() for b in blocks]
        self.assertEqual(sorted(left), sorted([self.driver, theirs]))

    def test_closes_one_named_worker(self):
        self.agent()
        self.launch("w1")
        self.launch("w2")
        other = self.app.add("session:b", "rex-agents:feedfacefeedface:w1")
        result = self.app.cleanup(name="w1")
        self.assertEqual([i["name"] for i in result["closed"]], ["w1"])
        left = [b["label"] for blocks in self.app.sessions.values() for b in blocks]
        self.assertIn(f"rex-agents:{ME}:w2", left)
        self.assertIn(other, [b["block_id"] for blocks in self.app.sessions.values() for b in blocks])
        self.assertEqual(self.app.cleanup(name="w1"), dict(closed=[], gone=[dict(name="w1")], uncertain=[]))

    def test_kills_only_the_sessions_it_emptied(self):
        self.agent()
        self.launch("w1")
        self.launch("w2")
        self.app.add("session:w", f"rex-agents:{ME}:old")  # a workers session from an earlier version
        self.app.add("session:b", f"rex-agents:{ME}:b")
        self.app.add("session:b", "shell")
        self.app.sessions["session:c"] = []  # already empty, holding no worker of ours
        self.app.cleanup()
        self.assertEqual([c for c in self.app.calls if c[:2] == ("session", "kill")], [("session", "kill", "session:w")])
        self.assertEqual(sorted(self.app.sessions), ["session:a", "session:b", "session:c"])
        self.assertEqual(shape(self.app.layouts["session:a"]), self.driver)

    def test_named_cleanup_kills_the_empty_session_its_worker_left(self):
        self.agent()
        first = self.launch("t1", new_session=True)
        self.app.drop(first["block_ids"][0])  # the worker ended on its own; Rex keeps the empty session
        self.app.names["session:b"] = "t1"  # the same label on a session that holds a pane
        self.app.add("session:b")
        self.assertEqual(self.app.cleanup(name="t1"), dict(closed=[], gone=[dict(name="t1")], uncertain=[]))
        self.assertEqual(sorted(self.app.sessions), ["session:a", "session:b"])

    def test_uncertain_outcomes(self):
        self.agent()
        self.launch("w1")
        self.app.sessions["session:a"][0]["label"] = f"rex-agents:{ME}:self"
        gone, stay, refused = (self.app.add("session:a", f"rex-agents:{ME}:{n}") for n in ("g", "s", "r"))
        self.app.close.update({gone: "notfound", stay: "stay", refused: "error"})
        result = self.app.cleanup()
        self.assertEqual([i["name"] for i in result["closed"]], ["w1"])
        self.assertEqual([i["block"] for i in result["gone"]], [gone])
        errors = {i["block"]: i["error"] for i in result["uncertain"]}
        self.assertIn("driver's own pane", errors[self.driver])
        self.assertIn("still present", errors[stay])
        self.assertIn("close refused", errors[refused])
        self.app.sessions["session:a"][0]["label"] = "shell"
        self.app.close.clear()
        self.assertEqual(self.app.cleanup()["uncertain"], [])

    def test_explicit_block_does_not_expose_running_pane(self):
        self.agent()
        running = self.app.add("session:a", f"rex-agents:{ME}:resumed")
        core.atomic(self.app.locator(DRIVER), dict(server="unix:s", session="session:a", block=running))
        os.environ["REX_BLOCK"] = running
        result = self.app.cleanup()
        self.assertIn(running, [b["block_id"] for b in self.app.sessions["session:a"]])
        self.assertEqual([i["block"] for i in result["uncertain"]], [running])
        del os.environ["REX_BLOCK"]
        self.app.cleanup()
        self.assertIn(running, [b["block_id"] for b in self.app.sessions["session:a"]])

    def test_rex_unavailable_is_uncertain(self):
        self.agent()
        self.app.down = True
        result = self.app.cleanup()
        self.assertEqual(len(result["uncertain"]), 1)
        self.assertIn("unavailable", result["uncertain"][0]["error"])

    def test_requires_agent_identity(self):
        with self.assertRaisesRegex(Error, "No native agent identity"):
            self.app.cleanup()

    def test_cli_exit_status_tracks_uncertainty(self):
        for uncertain, code in (([], 0), ([{"error": "x"}], 1)):
            fake = mock.Mock()
            fake.cleanup.return_value = dict(closed=[], gone=[], uncertain=uncertain)
            with mock.patch.object(cli, "Integration", return_value=fake), mock.patch("sys.stdout"):
                self.assertEqual(cli.main(["cleanup"]), code)
                fake.cleanup.assert_called_with(name=None)
                cli.main(["cleanup", "--name", "w1"])
                fake.cleanup.assert_called_with(name="w1")


class StatusTests(Base):
    def test_lists_only_the_callers_live_workers(self):
        self.agent()
        a = self.app.add("session:a", f"rex-agents:{ME}:a")
        self.app.add("session:a", "rex-agents:feedfacefeedface:x")
        self.app.add("session:b", "rex-agents:-:human")
        b = self.app.add("session:b", f"rex-agents:{ME}:b")
        self.assertEqual(self.app.status(), dict(workers=[dict(name="a", session="session:a", block=a),
                                                         dict(name="b", session="session:b", block=b)]))
        self.app.drop(a)
        self.assertEqual([w["name"] for w in self.app.status()["workers"]], ["b"])

    def test_human_sees_human_launched_workers(self):
        self.app.add("session:a", f"rex-agents:{ME}:a")
        human = self.app.add("session:a", "rex-agents:-:mine")
        self.assertEqual([w["block"] for w in self.app.status()["workers"]], [human])

    def test_all_lists_every_owners_workers_in_every_session(self):
        self.agent()
        a = self.app.add("session:a", f"rex-agents:{ME}:a")
        self.app.add("session:a", "shell")
        x = self.app.add("session:b", "rex-agents:feedfacefeedface:x")
        h = self.app.add("session:b", "rex-agents:-:human")
        mine = dict(workers=[dict(name="a", session="session:a", block=a)])
        self.assertEqual(self.app.status(), mine)
        self.assertEqual(self.app.status(every=True), dict(workers=[
            dict(name="a", owner=ME, session="session:a", block=a),
            dict(name="x", owner="feedfacefeedface", session="session:b", block=x),
            dict(name="human", owner="-", session="session:b", block=h)]))
        self.assertEqual(self.app.status(), mine)

    def test_all_skips_a_session_that_closes_mid_read(self):
        self.app.ghosts.append("session:gone")
        b = self.app.add("session:b", "rex-agents:feedfacefeedface:x")
        self.assertEqual(self.app.status(every=True),
                         dict(workers=[dict(name="x", owner="feedfacefeedface", session="session:b", block=b)]))
        self.assertIn(("block", "ls", "-s", "session:gone", "--json"), self.app.calls)

    def test_wait_reports_how_the_pane_ended(self):
        self.agent()
        ends = {"quit": (0, '{"exit_code":0}\n'), "crashed": (1, '{"exit_code":-1,"error":"signal: killed"}\n'),
                "closed": (1, '{"block_id":"block:9"}\n')}
        for name, (code, payload) in ends.items():
            block = self.app.add("session:a", f"rex-agents:{ME}:{name}")
            self.app.ends[block] = (code, payload)
            self.assertEqual(self.app.wait(name), dict(name=name, session="session:a", block=block, ended=json.loads(payload)))
            self.assertIn(("wait", block, "-s", "session:a", "--json"), self.app.calls)
            self.assertIsNone(self.app.waited)

    def test_wait_on_a_missing_worker_is_gone(self):
        self.agent()
        self.app.add("session:a", "rex-agents:feedfacefeedface:w1")
        self.assertEqual(self.app.wait("w1"), dict(name="w1", gone=True))
        self.assertFalse([c for c in self.app.calls if c[0] == "wait"])
        self.app.add("session:a", f"rex-agents:{ME}:w2")  # ends between the listing and the wait
        self.assertEqual(self.app.wait("w2"), dict(name="w2", gone=True))

    def test_wait_without_a_payload_is_an_error_not_an_exit(self):
        self.agent()
        self.app.ends[self.app.add("session:a", f"rex-agents:{ME}:w1")] = (1, "")
        with self.assertRaises(CommandError):
            self.app.wait("w1")

    def test_wait_limits_the_connection_but_not_the_wait(self):
        app = Integration(cache=self.tmp/"cache", server="unix:s")
        with mock.patch.object(core, "run", return_value="") as run:
            app.rex("wait", "block:1", timeout=None)
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--timeout") + 1], "10s")
        self.assertIsNone(run.call_args.kwargs["timeout"])

    def test_failed_command_keeps_its_stdout(self):
        with self.assertRaises(CommandError) as caught:
            core.run([sys.executable, "-c", "import sys; print('{\"exit_code\": 7}'); sys.exit(7)"])
        self.assertEqual(json.loads(caught.exception.stdout), {"exit_code": 7})

    def test_cli_prints_status_and_wait(self):
        fake = mock.Mock()
        fake.status.return_value, fake.wait.return_value = dict(workers=[]), dict(name="w1", gone=True)
        with mock.patch.object(cli, "Integration", return_value=fake), \
                mock.patch("sys.stdout", new=io.StringIO()) as out:
            self.assertEqual(cli.main(["status"]), 0)
            self.assertEqual(cli.main(["wait", "--name", "w1"]), 0)
            fake.status.assert_called_with()
            self.assertEqual(cli.main(["status", "--all"]), 0)
            fake.status.assert_called_with(every=True)
        fake.wait.assert_called_with("w1")
        self.assertIn('"workers": []', out.getvalue())
        self.assertIn('"gone": true', out.getvalue())
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            cli.main(["wait"])


class ResumeTests(Base):
    def record(self, name):
        return core.read(self.app.record(ME, name))

    def test_launch_pins_a_new_conversation_and_records_it(self):
        self.agent()
        self.pin.stop()
        self.launch("w1", effort="low")
        record = self.record("w1")
        self.assertEqual(uuid.UUID(record["id"]).version, 4)
        self.assertEqual(self.argv(self.app.splits()[0])[1:5], ["--name", "w1", "--session-id", record["id"]])
        self.assertEqual((record["kind"], record["cwd"], record["effort"]), ("claude", str(self.cwd.resolve()), "low"))
        self.assertEqual(self.app.record(ME, "w1"), self.home/".local/state/rex-agents/workers"/ME/"w1.json")
        self.assertEqual(record["driver"], "claude-code:drv")

    def test_resume_reopens_the_conversation_with_its_launch_flags(self):
        self.agent()
        launched = self.launch("w1", tab=True, effort="high", permission_mode="auto", env=["A=1"],
                               append_system_prompt="Rules.", disallowed_tools=["Artifact"], task="first")
        record = self.record("w1")
        self.app.drop(launched["block_ids"][0])
        self.app.resume("w1", task="again")
        first, again = self.app.splits()
        self.assertEqual(again["window_label"], "w1")
        self.assertEqual(self.argv(again), [*self.argv(first)[:5], "--resume", SID, *self.argv(first)[7:-1], "again"])
        self.assertIn("--append-system-prompt=Rules.", self.argv(again))
        self.assertEqual(self.record("w1"), record)

    def test_resume_replays_codex_config_and_takes_an_old_record_without_it(self):
        self.agent()
        block = self.launch("w1", model="gpt-6.1-sol", config=["a=1", "b=2"])["block_ids"][0]
        first = self.argv(self.app.splits()[-1])
        path = self.app.record(ME, "w1")
        core.atomic(path, dict(self.record("w1"), id="cx-1"))
        self.app.drop(block)
        block = self.app.resume("w1")["block_ids"][0]
        again = self.argv(self.app.splits()[-1])
        self.assertEqual(again, [first[0], "resume", *first[1:], "--", "cx-1"])
        # A record written before --config existed has no such field.
        old = self.record("w1")
        del old["config"]
        core.atomic(path, old)
        self.app.drop(block)
        self.app.resume("w1")
        self.assertEqual(self.argv(self.app.splits()[-1]), [*again[:-6], "--", "cx-1"])

    def test_resume_env_replaces_a_recorded_value_and_records_it(self):
        self.agent()
        old, new = self.home/"old", self.home/"new"
        self.app.drop(self.launch("w1", env=["A=1", f"CLAUDE_CONFIG_DIR={old}", "B=2"])["block_ids"][0])
        self.transcript(new)
        block = self.app.resume("w1", env=[f"CLAUDE_CONFIG_DIR={new}"])["block_ids"][0]
        prefix = ["/usr/bin/env", "A=1", "B=2", f"CLAUDE_CONFIG_DIR={new}"]
        self.assertEqual(self.argv(self.app.splits()[-1])[:4], prefix)
        self.assertEqual(self.record("w1")["env"], prefix[1:])
        # A later plain resume keeps the new value.
        self.app.drop(block)
        self.app.resume("w1")
        self.assertEqual(self.argv(self.app.splits()[-1])[:4], prefix)

    def test_resume_env_with_a_placement_saves_both(self):
        self.agent()
        self.app.drop(self.launch("w1", env=["A=1", "B=2"])["block_ids"][0])
        self.app.resume("w1", tab=True, env=["A=3"])
        self.assertEqual((self.record("w1")["env"], self.record("w1")["tab"]), (["B=2", "A=3"], True))

    def test_resume_env_with_an_empty_value_removes_the_variable(self):
        self.agent()
        old = self.home/"old"
        self.app.drop(self.launch("w1", env=["A=1", f"CLAUDE_CONFIG_DIR={old}"])["block_ids"][0])
        block = self.app.resume("w1", env=["CLAUDE_CONFIG_DIR=", "NOPE="])["block_ids"][0]
        self.assertEqual(self.argv(self.app.splits()[-1])[:3], ["/usr/bin/env", "A=1", "/bin/agent"])
        self.assertEqual(self.record("w1")["env"], ["A=1"])
        # A later plain resume launches without it.
        self.app.drop(block)
        block = self.app.resume("w1")["block_ids"][0]
        self.assertEqual(self.argv(self.app.splits()[-1])[:3], ["/usr/bin/env", "A=1", "/bin/agent"])
        self.app.drop(block)
        for bad in ("1A=", "="):
            with self.assertRaisesRegex(Error, "Invalid --env"):
                self.app.resume("w1", env=[bad])
        # Only an empty value removes; a value ending in "=" is a value.
        self.app.drop(self.app.resume("w1", env=["TOK=abc="])["block_ids"][0])
        self.assertEqual(self.record("w1")["env"], ["A=1", "TOK=abc="])

    def test_resume_refuses_a_bad_env_like_launch_and_keeps_the_record(self):
        self.agent()
        self.app.drop(self.launch("w1", env=["A=1"])["block_ids"][0])
        record = self.record("w1")
        for bad in ("A", "1A=x", "A=x\ny", "A=x\0"):
            with self.assertRaisesRegex(Error, "Invalid --env"):
                self.app.resume("w1", env=[bad])
        self.assertEqual((len(self.app.splits()), self.record("w1")), (1, record))

    def test_cli_resume_takes_env(self):
        self.agent()
        self.app.drop(self.launch("w1", env=["A=1"])["block_ids"][0])
        with mock.patch.object(cli, "Integration", return_value=self.app), mock.patch("sys.stdout"):
            self.assertEqual(cli.main(["resume", "--name", "w1", "--env", "A=2", "--env", "C=3"]), 0)
        self.assertEqual(self.record("w1")["env"], ["A=2", "C=3"])

    def test_resume_refuses_a_claude_conversation_with_no_transcript(self):
        self.agent()
        other = self.home/"other"
        self.app.drop(self.launch("w1")["block_ids"][0])
        self.app.drop(self.launch("w2", env=[f"CLAUDE_CONFIG_DIR={other}"])["block_ids"][0])
        records = self.record("w1"), self.record("w2")
        (self.home/".claude/projects/p"/f"{SID}.jsonl").unlink()
        for name, root in (("w1", self.home/".claude"), ("w2", other)):
            with self.assertRaises(Error) as caught:
                self.app.resume(name)
            self.assertIn(str(root/"projects"/"*"/f"{SID}.jsonl"), str(caught.exception))
        # A new CLAUDE_CONFIG_DIR needs the transcript too.
        with self.assertRaisesRegex(Error, "no transcript"):
            self.app.resume("w1", env=[f"CLAUDE_CONFIG_DIR={other}"])
        self.assertEqual((len(self.app.splits()), (self.record("w1"), self.record("w2"))), (2, records))
        # A relative config dir is the worker's cwd's, a default one the worker's HOME's; a directory is no transcript.
        self.transcript(self.cwd/"rel")
        self.app.drop(self.app.resume("w1", env=["CLAUDE_CONFIG_DIR=rel"])["block_ids"][0])
        self.transcript()  # the driver's HOME has it; the worker's does not
        with self.assertRaisesRegex(Error, "no transcript"):
            self.app.resume("w1", env=["CLAUDE_CONFIG_DIR=", f"HOME={other}"])
        (other/".claude/projects/p"/f"{SID}.jsonl").mkdir(parents=True)
        with self.assertRaisesRegex(Error, "no transcript"):
            self.app.resume("w1", env=["CLAUDE_CONFIG_DIR=", f"HOME={other}"])
        # A live pane, or a bad env, gets launch's own error first.
        block = self.launch("w3")["block_ids"][0]
        with self.assertRaisesRegex(Error, "already has a Rex pane"):
            self.app.resume("w3")
        self.app.drop(block)
        with self.assertRaisesRegex(Error, "Invalid --env"):
            self.app.resume("w3", env=["A=x\ny"])
        self.transcript(other)
        self.app.resume("w2")
        self.assertIn("--resume", self.argv(self.app.requests[-1]))

    def test_resume_refuses_while_the_worker_has_a_pane(self):
        self.agent()
        self.launch("w1")
        with self.assertRaisesRegex(Error, "already has a Rex pane"):
            self.app.resume("w1")
        self.assertEqual(len(self.app.splits()), 1)

    def test_resume_without_a_record_names_the_path(self):
        self.agent()
        self.launch("w1")
        with self.assertRaises(Error) as caught:
            self.app.resume("w2")
        self.assertIn(str(self.app.record(ME, "w2")), str(caught.exception))
        self.assertIn("yours: w1", str(caught.exception))

    def test_codex_record_takes_its_id_from_the_session_start_hook(self):
        self.agent()
        block = self.launch("w1", model="gpt-6.1-sol")["block_ids"][0]
        self.app.drop(block)
        with self.assertRaisesRegex(Error, "no conversation ID"):
            self.app.resume("w1")
        block = self.launch("w1", model="gpt-6.1-sol")["block_ids"][0]
        self.app.block, driver = block, self.app.block
        # Claude's print-child markers, say from `--env`, do not stop a Codex worker learning its own ID.
        os.environ["CLAUDE_CODE_ENTRYPOINT"], os.environ["CLAUDE_CODE_SESSION_ATTENDED"] = "sdk-cli", "0"
        self.app.hook("codex", "SessionStart", {"session_id": "cx-1"})
        del os.environ["CLAUDE_CODE_ENTRYPOINT"], os.environ["CLAUDE_CODE_SESSION_ATTENDED"]
        self.app.block = driver
        self.assertEqual(self.record("w1")["id"], "cx-1")
        self.assertIsNotNone(core.read(self.app.locator(("codex", "cx-1"))))
        # The pane's environment may move the state directory; the record path the launch passed still wins.
        os.environ[core.RECORD] = str(self.app.record(ME, "w1"))
        self.app.block, self.app.state, state = block, self.tmp/"elsewhere", self.app.state
        self.app.hook("codex", "SessionStart", {"session_id": "cx-2"})
        self.app.block, self.app.state = driver, state
        del os.environ[core.RECORD]
        self.assertEqual(self.record("w1")["id"], "cx-2")
        self.app.drop(block)
        self.app.resume("w1", task="go on")
        argv = self.argv(self.app.splits()[-1])
        self.assertEqual(argv[:3], ["/bin/agent", "resume", "--no-daemon"])
        self.assertEqual(argv[5], "--dangerously-bypass-hook-trust")
        self.assertEqual(argv[-3:], ["--", "cx-2", "go on"])

    def test_claude_record_follows_a_cleared_conversation(self):
        self.agent()
        block = self.launch("w1")["block_ids"][0]
        self.app.block, driver = block, self.app.block
        self.app.hook("claude-code", "SessionStart", {"session_id": "after-clear"})
        self.app.hook("codex", "SessionStart", {"session_id": "other-harness"})
        self.app.block = driver
        self.assertEqual(self.record("w1")["id"], "after-clear")

    def test_claude_print_child_in_a_worker_pane_leaves_record_and_locator_alone(self):
        self.agent()
        block = self.launch("w1")["block_ids"][0]
        pinned = self.record("w1")["id"]
        self.app.block, driver = block, self.app.block
        # A `claude -p` run from the worker's Bash tool inherits the pane's REX_BLOCK; Claude marks it sdk-cli and
        # unattended, and keeps an entrypoint it inherited other than `cli`.
        for entrypoint, attended in [("sdk-cli", "0"), ("sdk-cli", None), ("bench", "0")]:
            os.environ["CLAUDE_CODE_ENTRYPOINT"] = entrypoint
            os.environ.pop("CLAUDE_CODE_SESSION_ATTENDED", None)
            if attended:
                os.environ["CLAUDE_CODE_SESSION_ATTENDED"] = attended
            # It may rename the session too, so it still hears to leave the name alone.
            context = self.app.hook("claude-code", "SessionStart", {"session_id": "child", "source": "startup"})
            self.assertIn(core.KEEP_NAME, context["hookSpecificOutput"]["additionalContext"])
            self.assertEqual(self.record("w1")["id"], pinned)
            self.assertIsNone(core.read(self.app.locator(("claude-code", "child"))))
        # The worker's own /clear still moves the record.
        os.environ["CLAUDE_CODE_ENTRYPOINT"], os.environ["CLAUDE_CODE_SESSION_ATTENDED"] = "cli", "1"
        self.app.hook("claude-code", "SessionStart", {"session_id": "after-clear", "source": "clear"})
        self.app.block = driver
        self.assertEqual(self.record("w1")["id"], "after-clear")
        self.assertIsNotNone(core.read(self.app.locator(("claude-code", "after-clear"))))

    def test_resume_beside_an_ended_worker_refuses_rather_than_join_the_drivers_tab(self):
        self.agent()
        lead = self.launch("lead", tab=True)["block_ids"][0]
        helper = self.launch("helper", beside="lead")["block_ids"][0]
        self.app.drop(lead)
        self.app.drop(helper)
        requests = len(self.app.requests)
        with self.assertRaisesRegex(Error, "no pane of yours named lead on this server.*--with WORKER, --new-session \\[LABEL\\], or --tab"):
            self.app.resume("helper")
        self.assertEqual(len(self.app.requests), requests)
        # A record that also names a session label reopens there instead.
        core.atomic(self.app.record(ME, "helper"), dict(self.record("helper"), new_session="play"))
        self.app.resume("helper")
        self.assertEqual((self.app.calls[-1], self.app.requests[-1]["label"]), (("api", "call", "session.create", "-"), "play"))

    def test_resume_reopens_a_grouped_worker_in_its_group(self):
        self.agent()
        first = self.launch("g1", group="team")
        self.app.drop(self.launch("g2", group="team")["block_ids"][0])
        self.assertEqual(self.record("g2")["group"], "team")
        resumed = self.app.resume("g2")
        self.assertEqual(resumed["session_id"], first["session_id"])
        self.assertEqual(resumed["label"], f"rex-agents:{ME}:g2:group")
        self.assertIn("--resume", self.argv(self.app.requests[-1]))

    def test_cli_resume_takes_a_task(self):
        self.agent()
        self.app.drop(self.launch("w1")["block_ids"][0])
        with mock.patch.object(cli, "Integration", return_value=self.app), mock.patch("sys.stdout"):
            self.assertEqual(cli.main(["resume", "--name", "w1", "--task", "hi"]), 0)
        self.assertEqual(self.argv(self.app.splits()[-1])[-2:], ["--", "hi"])


    def placement(self, name):
        return {k: self.record(name)[k] for k in ("tab", "beside", "new_session", "group")}

    def test_resume_with_places_the_worker_beside_another_and_records_it(self):
        self.agent()
        lead = self.launch("lead", tab=True)["block_ids"][0]
        self.app.drop(self.launch("w1", group="team")["block_ids"][0])
        resumed = self.app.resume("w1", beside="lead")
        self.assertEqual((self.app.requests[-1]["anchor_id"], resumed["label"]), (lead, f"rex-agents:{ME}:w1"))
        self.assertIn("--resume", self.argv(self.app.requests[-1]))
        self.assertEqual(self.placement("w1"), dict(tab=False, beside="lead", new_session=False, group=None))
        # A later bare resume replays the placement the last resume used.
        self.app.drop(resumed["block_ids"][0])
        self.app.resume("w1")
        self.assertEqual(self.app.requests[-1]["anchor_id"], lead)

    def test_resume_new_session_opens_the_worker_in_that_session_and_records_it(self):
        self.agent()
        self.app.drop(self.launch("w1", tab=True)["block_ids"][0])
        record = self.record("w1")
        resumed = self.app.resume("w1", new_session="play")
        request = self.app.requests[-1]
        self.assertEqual(self.app.calls[-1], ("api", "call", "session.create", "-"))
        self.assertEqual((request["label"], request["initial_windows"][0]["window_label"]), ("play", "w1"))
        self.assertEqual(self.placement("w1"), dict(tab=False, beside=None, new_session="play", group=None))
        self.assertEqual({k: v for k, v in self.record("w1").items() if k != "new_session" and k != "tab"},
                         {k: v for k, v in record.items() if k != "new_session" and k != "tab"})
        self.app.drop(resumed["block_ids"][0])
        self.app.resume("w1")
        self.assertEqual((self.app.calls[-1], self.app.requests[-1]["session_id"]),
                         (("api", "call", "session.new_window", "-"), resumed["session_id"]))

    def test_resume_tab_opens_a_tab_in_the_drivers_session(self):
        self.agent()
        self.launch("lead")
        self.app.drop(self.launch("w1", beside="lead")["block_ids"][0])
        self.app.resume("w1", tab=True)
        request = self.app.requests[-1]
        self.assertEqual(self.app.calls[-1], ("api", "call", "session.new_window", "-"))
        self.assertEqual((request["session_id"], request["window_label"]), ("session:a", "w1"))
        self.assertEqual(self.placement("w1"), dict(tab=True, beside=None, new_session=False, group=None))

    def test_failed_resume_leaves_the_records_placement(self):
        self.agent()
        self.launch("lead", tab=True)
        self.app.drop(self.launch("w1", tab=True)["block_ids"][0])
        record = self.record("w1")
        with self.assertRaisesRegex(Error, "No worker gone of yours"):
            self.app.resume("w1", beside="gone")
        self.app.split_error = Error("rex: timed out")
        with self.assertRaisesRegex(Error, "outcome uncertain"):
            self.app.resume("w1", beside="lead")
        self.assertEqual(self.record("w1"), record)

    def test_remote_resume_refuses_a_tab(self):
        self.agent()
        self.app.on("mini").drop(self.launch("w1", host="mini")["block_ids"][0])
        record = self.record("w1")
        with self.assertRaisesRegex(Error, "--tab opens a tab in your own session"):
            self.app.resume("w1", tab=True)
        self.assertEqual(self.record("w1"), record)

    def test_resume_refuses_an_empty_session_label(self):
        self.agent()
        self.app.drop(self.launch("w1", tab=True)["block_ids"][0])
        record, requests = self.record("w1"), len(self.app.requests)
        with self.assertRaisesRegex(Error, "Session label"):
            self.app.resume("w1", new_session="")
        self.assertEqual((self.record("w1"), len(self.app.requests)), (record, requests))

    def test_resume_that_cannot_save_its_placement_names_the_running_worker(self):
        self.agent()
        self.app.drop(self.launch("w1", tab=True)["block_ids"][0])
        with mock.patch.object(core, "atomic", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(Error, "w1 resumed in session:n.*block:.*not saved.*disk full"):
                self.app.resume("w1", new_session="play")

    def test_session_start_waits_for_a_resume_saving_its_placement(self):
        self.agent()
        block = self.launch("w1")["block_ids"][0]
        lock = core.record_lock(self.app.record(ME, "w1"))
        self.app.block, driver = block, self.app.block
        with lock:
            hook = threading.Thread(target=self.app.hook, args=("claude-code", "SessionStart", {"session_id": "new"}))
            hook.start()
            hook.join(0.3)
            self.assertTrue(hook.is_alive())
            self.assertEqual(self.record("w1")["id"], SID)
        hook.join(5)
        self.app.block = driver
        self.assertEqual(self.record("w1")["id"], "new")

    def test_resume_refuses_an_empty_anchor_or_label_on_any_host(self):
        self.agent()
        self.app.drop(self.launch("w1", tab=True)["block_ids"][0])
        self.app.on("mini").drop(self.launch("w2", host="mini")["block_ids"][0])
        for name, kw, error in (("w1", dict(beside=""), "Worker name"), ("w2", dict(new_session=""), "Session label"),
                                ("w2", dict(beside=""), "Worker name")):
            record, requests = self.record(name), len(self.app.requests)
            with self.subTest(name=name, kw=kw), self.assertRaisesRegex(Error, error):
                self.app.resume(name, **kw)
            self.assertEqual((self.record(name), len(self.app.requests)), (record, requests))

    def test_resume_holds_the_launch_lock_until_it_saves_its_placement(self):
        self.agent()
        self.app.drop(self.launch("w1", tab=True)["block_ids"][0])
        launch, held = self.app.launch, []

        def probe(*args, **kw):
            # No other launch or resume of this name may run between the pane opening and the placement save.
            result = launch(*args, **kw)
            with open(self.app.cache/"launch.lock", "a") as other:
                try:
                    core.fcntl.flock(other, core.fcntl.LOCK_EX | core.fcntl.LOCK_NB)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
            return result

        with mock.patch.object(self.app, "launch", side_effect=probe):
            self.app.resume("w1", new_session="play")
        self.assertEqual((held, self.record("w1")["new_session"]), ([True], "play"))

    def test_resume_that_cannot_reread_its_record_names_the_running_worker(self):
        self.agent()
        self.app.drop(self.launch("w1", tab=True)["block_ids"][0])
        launch = self.app.launch

        def corrupted(*args, **kw):
            result = launch(*args, **kw)
            self.app.record(ME, "w1").write_text("{")
            return result

        with mock.patch.object(self.app, "launch", side_effect=corrupted):
            with self.assertRaisesRegex(Error, "w1 resumed in session:.*its new placement was not saved"):
                self.app.resume("w1", new_session="play")

    def test_resume_beside_an_anchor_on_an_unreachable_host_reports_the_rex_error(self):
        self.agent()
        self.launch("lead", host="mini")
        self.app.on("mini").drop(self.launch("helper", beside="lead", host="mini")["block_ids"][0])
        self.app.offline.add("mini")
        with self.assertRaisesRegex(Error, "rex: timed out"):
            self.app.resume("helper")

    def test_session_start_leaves_no_lock_where_no_record_is(self):
        self.agent()
        block = self.launch("w1")["block_ids"][0]
        record = self.app.record(ME, "w1")
        record.unlink()
        record.with_name("w1.json.lock").unlink()  # as on a remote host, where launch wrote neither
        self.app.block = block
        self.app.hook("claude-code", "SessionStart", {"session_id": "new"})
        self.assertEqual(list(record.parent.iterdir()), [])

    def test_resume_beside_an_anchor_that_ends_during_the_resume_uses_the_fallback(self):
        self.agent()
        lead = self.launch("lead", tab=True)["block_ids"][0]
        self.app.drop(self.launch("helper", beside="lead")["block_ids"][0])
        core.atomic(self.app.record(ME, "helper"), dict(self.record("helper"), new_session="play"))
        # A live anchor wins over the fallback label, even one two sessions share.
        for session in ("session:p1", "session:p2"):
            self.app.names[session] = "play"
            self.app.add(session)
        helper = self.app.resume("helper")["block_ids"][0]
        self.assertEqual(self.app.requests[-1]["anchor_id"], lead)
        self.app.drop(helper)
        del self.app.names["session:p2"], self.app.sessions["session:p2"]
        panes, dropped = self.app.panes, []

        def ending(*args, **kw):
            # The lead ends just before launch lists the panes.
            if not dropped:
                self.app.drop(lead)
                dropped.append(lead)
            return panes(*args, **kw)

        creates = len([c for c in self.app.calls if c[:3] == ("api", "call", "session.create")])
        with mock.patch.object(self.app, "panes", side_effect=ending):
            self.app.resume("helper")
        self.assertEqual(dropped, [lead])
        self.assertEqual(len([c for c in self.app.calls if c[:3] == ("api", "call", "session.create")]), creates)
        self.assertEqual((self.app.calls[-1], self.app.requests[-1]["session_id"]),
                         (("api", "call", "session.new_window", "-"), "session:p1"))

    def test_lock_is_reentrant_only_on_its_own_thread(self):
        entered = []

        def enter():
            with self.app.lock():
                entered.append(True)

        with self.app.lock():
            other = threading.Thread(target=enter)
            other.start()
            other.join(0.3)
            self.assertEqual(entered, [])
        other.join(5)
        self.assertEqual(entered, [True])

    def test_resume_refuses_two_placements_and_never_restores_a_deleted_record(self):
        self.agent()
        self.launch("lead", tab=True)
        self.app.drop(self.launch("w1", tab=True)["block_ids"][0])
        record, requests = self.record("w1"), len(self.app.requests)
        with self.assertRaisesRegex(Error, "one placement"):
            self.app.resume("w1", beside="lead", new_session="play")
        self.assertEqual((self.record("w1"), len(self.app.requests)), (record, requests))
        launch = self.app.launch

        def uninstalled(*args, **kw):
            result = launch(*args, **kw)
            self.app.record(ME, "w1").unlink()
            return result

        with mock.patch.object(self.app, "launch", side_effect=uninstalled):
            with self.assertRaisesRegex(Error, "w1 resumed in .*not saved"):
                self.app.resume("w1", new_session="play")
        self.assertFalse(self.app.record(ME, "w1").exists())

    def test_cli_resume_takes_one_placement(self):
        self.agent()
        lead = self.launch("lead", tab=True)["block_ids"][0]
        self.app.drop(self.launch("w1")["block_ids"][0])
        with mock.patch.object(cli, "Integration", return_value=self.app), mock.patch("sys.stdout"):
            self.assertEqual(cli.main(["resume", "--name", "w1", "--with", "lead"]), 0)
            self.assertEqual(self.app.requests[-1]["anchor_id"], lead)
            for both in (["--tab", "--with", "lead"], ["--tab", "--new-session"], ["--new-session", "x", "--with", "lead"]):
                with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                    cli.main(["resume", "--name", "w1", *both])


class LimitsTests(Base):
    """The human's limits file caps each model's effort; launch and resume refuse a worker over it before any Rex call."""
    HUMAN = {"version": 1, "max_effort": {"claude-fable-*": "high", "gpt-6.2-astra*": "max", "*": "xhigh"}}

    def setUp(self):
        super().setUp()
        self.agent()
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp/"config")
        self.limits = self.tmp/"config/cos/limits.json"

    def write(self, value, path=None):
        path = path or self.limits
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value))

    def refused(self, pattern, **kw):
        calls = len(self.app.calls)
        with self.assertRaisesRegex(Error, pattern):
            self.launch("w9", **kw)
        self.assertEqual(len(self.app.calls), calls)

    def test_max_and_ultra_are_refused_for_both_harnesses(self):
        self.write(self.HUMAN)
        for model, effort in (("claude-opus-5-5", "max"), ("gpt-6.2-sol", "max"), ("gpt-6.2-sol", "ultra")):
            with self.subTest(model=model, effort=effort):
                self.refused(rf"{model} at effort {effort} breaks .*limits\.json: \* allows at most xhigh.*"
                             r"no per-worker override", model=model, effort=effort)

    def test_fable_is_capped_at_high(self):
        self.write(self.HUMAN)
        self.refused(r"claude-fable-5-2 at effort xhigh .*claude-fable-\* allows at most high",
                     model="claude-fable-5-2", effort="xhigh")
        self.launch("w1", model="claude-fable-5-2", effort="high")
        self.assertEqual(len(self.app.splits()), 1)

    def test_star_is_the_fallback_for_models_no_other_pattern_matches(self):
        self.write(self.HUMAN)
        self.launch("w1", model="gpt-6.2-astra", effort="max")
        self.assertEqual(len(self.app.splits()), 1)
        self.refused(r"gpt-6.2-astra at effort ultra .*gpt-6\.2-astra\* allows at most max",
                     model="gpt-6.2-astra", effort="ultra")
        self.refused(r"claude-opus-5-5 at effort max .*: \* allows at most xhigh", model="claude-opus-5-5", effort="max")

    def test_strictest_specific_pattern_wins(self):
        self.write({"version": 1, "max_effort": {"gpt-6.2-*": "max", "gpt-6.2-astra*": "high", "*": "low"}})
        self.refused(r"gpt-6.2-astra at effort xhigh .*gpt-6\.2-astra\* allows at most high",
                     model="gpt-6.2-astra", effort="xhigh")
        self.launch("w1", model="gpt-6.2-astra", effort="high")
        self.launch("w2", model="gpt-6.2-sol", effort="max")
        self.assertEqual(len(self.app.splits()), 2)

    def test_only_star_caps_every_model(self):
        self.write({"version": 1, "max_effort": {"*": "medium"}})
        for model in ("claude-opus-5-5", "claude-fable-5-2", "gpt-6.2-astra", "gpt-6.2-sol"):
            with self.subTest(model=model):
                self.refused(rf"{model} at effort high .*: \* allows at most medium", model=model, effort="high")

    def test_other_models_run_up_to_xhigh(self):
        self.write(self.HUMAN)
        for i, (model, effort) in enumerate((("claude-opus-5-5", "xhigh"), ("gpt-6.2-sol", "xhigh"),
                                             ("claude-sonnet-5-5", "low"), ("gpt-6-luna", "none"))):
            self.launch(f"w{i}", model=model, effort=effort)
        self.assertEqual(len(self.app.splits()), 4)

    def test_no_file_allows_any_effort(self):
        self.launch("w1", effort="max")
        self.launch("w2", model="gpt-6.2-sol", effort="ultra")
        self.assertEqual(len(self.app.splits()), 2)

    def test_rex_agents_limits_names_the_file(self):
        other = self.tmp/"elsewhere.json"
        self.write({"version": 1, "max_effort": {"*": "medium"}}, other)
        os.environ["REX_AGENTS_LIMITS"] = str(other)
        self.refused(r"at effort high breaks .*elsewhere\.json", effort="high")
        os.environ["REX_AGENTS_LIMITS"] = "~/../elsewhere.json"
        os.environ["HOME"] = str(self.home)
        self.refused(r"at effort high breaks .*elsewhere\.json", effort="high")
        os.environ["REX_AGENTS_LIMITS"] = str(other)
        self.write({"version": 1, "max_effort": {"*": "low"}})  # the default path no longer counts
        self.launch("w1", effort="medium")

    def test_malformed_file_refuses_every_launch(self):
        for bad in ("{", "[]", "null", {"max_effort": {"*": "high"}}, {"version": 2, "max_effort": {}},
                    {"version": 1}, {"version": 1, "max_effort": []}, {"version": 1, "max_effort": {"*": "huge"}},
                    {"version": 1, "max_effort": {"*": 3}}):
            with self.subTest(bad=bad):
                self.write(bad)
                self.refused(r"Invalid limits file .*limits\.json", effort="low")

    def test_unknown_effort_is_refused_when_limits_apply(self):
        self.write(self.HUMAN)
        self.refused(r"Unknown effort turbo", effort="turbo")

    def test_omitted_effort_checks_what_the_flags_set_else_inherits(self):
        self.write(self.HUMAN)
        self.launch("w1")
        self.launch("w2", model="gpt-6.2-sol")
        self.refused(r"gpt-6.2-sol at effort ultra", model="gpt-6.2-sol", config=["model_reasoning_effort = 'ultra'"])
        self.refused(r"claude-fable-5-2 at effort xhigh", model="gpt-6.2-sol", effort="low",
                     config=['model="claude-fable-5-2"', 'model_reasoning_effort="xhigh"'])
        self.refused(r"claude-opus-5-5 at effort max", settings='{"effortLevel": "max"}')
        self.refused(r"Unknown effort 0", settings='{"effortLevel": 0}')
        # A profile's effort counts too, in dotted or inline-table form.
        self.refused(r"gpt-6.2-sol at effort ultra", model="gpt-6.2-sol",
                     config=['profiles.x.model_reasoning_effort="ultra"', 'profile="x"'])
        self.refused(r"claude-fable-5-2 at effort xhigh", model="gpt-6.2-sol", effort="xhigh",
                     config=['profiles={x={model="claude-fable-5-2"}}'])
        self.refused(r"at effort max", model="gpt-6.2-sol", config=["model_reasoning_effort=max"])  # bare, not TOML
        self.assertEqual(len(self.app.splits()), 2)

    def test_resume_of_a_worker_over_the_limits_is_refused(self):
        block = self.launch("w1", model="claude-fable-5-2", effort="xhigh")["block_ids"][0]
        self.app.drop(block)
        self.write(self.HUMAN)
        self.app.calls.clear()
        with self.assertRaisesRegex(Error, "claude-fable-5-2 at effort xhigh"):
            self.app.resume("w1")
        self.assertEqual([c for c in self.app.calls if c[:2] == ("api", "call")], [])
        self.assertEqual(len(self.app.splits()), 1)


class ExecTests(Base):
    """`_exec` runs in a remote worker's pane, on the worker's host."""

    def test_claude_trusts_the_directory_in_the_named_config_dir_then_execs(self):
        work, config = self.home/"work", self.tmp/"cfg"
        work.mkdir()
        config.mkdir()
        argv = ["/usr/bin/env", "R=/r", f"CLAUDE_CONFIG_DIR={config}", "claude", "--name", "w", "--", "a -- b"]
        code, execv, chdir, err = self.exec("~/work", *argv)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(chdir, work.resolve())
        self.assertEqual(execv, ("/usr/bin/env", [*argv[:3], "/bin/agent", *argv[4:]]))
        self.assertEqual(json.loads((config/".claude.json").read_text()),
                         {"projects": {str(work.resolve()): {"hasTrustDialogAccepted": True}}})
        self.assertFalse((self.home/".claude.json").exists())

    def test_codex_gets_the_trust_a_local_launch_passes(self):
        argv = ["/usr/bin/env", "R=/r", "codex", "resume", "--no-daemon", "--dangerously-bypass-hook-trust", "-m", "gpt-6.1-sol",
                "--", "cx-1", "go"]
        code, execv, chdir, err = self.exec(self.cwd, *argv)
        self.assertEqual((code, err, chdir), (0, "", self.cwd.resolve()))
        self.assertEqual(execv, ("/usr/bin/env", [
            "/usr/bin/env", "R=/r", "/bin/agent", "resume", "--no-daemon", "-c",
            f'projects={{"{self.cwd.resolve()}"={{trust_level="trusted"}}}}', *argv[5:]]))

    def test_failures_exit_2_without_exec(self):
        config, found = self.tmp/"no-cfg", str(self.tmp)
        claude = ["/usr/bin/env", "claude", "--name", "w"]
        named = [claude[0], f"CLAUDE_CONFIG_DIR={config}", *claude[1:]]  # the worker's own value wins
        for cwd, argv, environ, which, error in (
                (self.tmp/"missing", claude, found, "/bin/agent", "Working directory does not exist"),
                (self.cwd, claude, str(config), "/bin/agent", f"{config}. Launch with --env CLAUDE_CONFIG_DIR="),
                (self.cwd, named, found, "/bin/agent", f"{config}. Launch with --env CLAUDE_CONFIG_DIR="),
                (self.cwd, claude, found, None, "Missing executable: claude"),
                (self.cwd, ["/usr/bin/env", "sh", "-c", "id"], found, "/bin/agent", "Invalid worker command")):
            os.environ["CLAUDE_CONFIG_DIR"] = environ
            with self.subTest(error=error), mock.patch.object(core.shutil, "which", return_value=which):
                code, execv, chdir, err = self.exec(cwd, *argv)
                self.assertEqual((code, execv, chdir), (2, None, None))
                self.assertTrue(err.startswith("rex-agents: "), err)
                self.assertIn(error, err)
        self.assertFalse(config.exists())
        self.assertFalse((self.tmp/".claude.json").exists())


class HostTests(Base):
    """Workers on another machine's Rex server, "mini"; the driver's own is "unix:s"."""

    def test_launch_opens_the_trampoline_on_the_target_and_nothing_on_the_driver(self):
        self.agent()
        config = self.tmp/"claude-work"
        os.environ.update(PATH="/caller/bin", CLAUDE_CONFIG_DIR=str(config))
        with mock.patch.object(core.shutil, "which", return_value=None):  # the driver needs no harness
            result = self.app.launch("w1", "~/code/x", "claude-opus-5-5", task="t", effort="high", host="mini")
        request = self.app.requests[-1]
        self.assertEqual(self.app.calls[-1], ("api", "call", "session.create", "-"))
        self.assertEqual((request["label"], request["initial_windows"][0]["window_label"]), ("w1", "w1"))
        self.assertEqual(self.block(request)["options"], dict(command=[
            "rex-agents", "_exec", "~/code/x", "--", "/usr/bin/env", f"{core.RECORD}={self.app.record(ME, 'w1')}",
            f"CLAUDE_CONFIG_DIR={config}", "claude", "--name", "w1", "--session-id", SID, "--settings",
            '{"crossSessionInbound":"accept"}', "--model", "claude-opus-5-5", "--effort", "high", "--", "t"],
            cwd="~/code/x", interactive=True, exit=dict(quick_exit_threshold_ms=core.QUICK_EXIT_MS)))
        self.assertEqual((result["host"], self.app.servers["mini"].names[result["session_id"]]), ("mini", "w1"))
        self.assertEqual(list(self.app.sessions), ["session:a"])
        self.assertFalse(config.exists())
        self.assertFalse((self.home/".claude.json").exists())
        record = core.read(self.app.record(ME, "w1"))
        self.assertEqual((record["host"], record["cwd"]), ("mini", "~/code/x"))
        # Another directory is made absolute here and checked there; Codex's trust comes from the trampoline.
        self.app.launch("w2", "rel/dir", "gpt-6.1-sol", host="mini")
        command = self.block(self.app.requests[-1])["options"]["command"]
        self.assertEqual(command[:4], ["rex-agents", "_exec", str(Path("rel/dir").absolute()), "--"])
        self.assertEqual(command[6:], ["codex", "--no-daemon", "--dangerously-bypass-hook-trust", "-m", "gpt-6.1-sol"])

    def test_trampoline_execs_what_a_local_launch_runs(self):
        self.agent()
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.tmp)
        for model in ("claude-opus-5-5", "gpt-6.1-sol"):
            with self.subTest(model=model):
                kw = dict(model=model, task="t", env=["A=1"], effort="high", append_system_prompt="Rules.")
                local = self.launch("w1", **kw)
                expected = self.block(self.app.requests[-1])["options"]["command"]
                self.app.drop(local["block_ids"][0])
                remote = self.launch("w1", host="mini", **kw)
                command = self.block(self.app.requests[-1])["options"]["command"]
                self.assertEqual(command[:4], ["rex-agents", "_exec", str(self.cwd), "--"])
                code, execv, chdir, err = self.exec(command[2], *command[4:])
                self.assertEqual((code, err, chdir), (0, "", self.cwd.resolve()))
                self.assertEqual(execv, (expected[0], expected))
                self.app.on("mini").drop(remote["block_ids"][0])

    def test_tab_and_bad_hosts_are_refused_before_rex(self):
        self.agent()
        for kw in (dict(host="mini", tab=True), dict(host="-S"), dict(host="a b"), dict(host="")):
            with self.subTest(**kw), self.assertRaises(Error):
                self.launch("w1", **kw)
        self.assertEqual(self.app.calls, [])
        argv = ["launch", "--name", "w1", "--model", "claude-opus-5-5", "--host", "mini"]
        with mock.patch.object(cli, "Integration", return_value=self.app), mock.patch("sys.stdout"), \
                mock.patch("sys.stderr"):
            self.assertEqual(cli.main([*argv, "--tab"]), 1)
            self.assertEqual(self.app.calls, [])
            self.assertEqual(cli.main([*argv, "--cwd", "~/x"]), 0)
        self.assertEqual(core.read(self.app.record(ME, "w1"))["host"], "mini")
        self.assertEqual(self.app.servers["mini"].names, {"session:n0": "w1"})

    def test_placement_options_place_on_the_target(self):
        self.agent()
        self.app.session = self.app.block = None  # no driver pane needed
        mini = self.app.servers["mini"]
        lead = self.launch("lead", host="mini")
        t1, session = lead["block_ids"][0], lead["session_id"]
        h = {n: self.launch(f"h{n}", beside="lead", host="mini")["block_ids"][0] for n in range(1, 5)}
        self.assertEqual(self.app.requests[-1]["session_id"], session)
        self.assertEqual(shape(mini.layouts[session]), ("horizontal", ("horizontal", ("vertical", t1, h[2]), h[1]),
                                                        ("vertical", h[3], h[4])))  # 2+1+2, as on the driver's server
        self.assertEqual([(kind, r["block_id"]) for kind, r in self.app.edits], [("move", h[3])])
        with self.assertRaisesRegex(Error, "No worker lead of yours"):  # it is on mini, not on the driver's server
            self.launch("h5", new_session=True, beside="lead")
        g = [self.launch(f"g{n}", group="team", host="mini") for n in range(1, 5)]
        self.assertEqual(shape(mini.layouts[g[0]["session_id"]]), ("vertical", *(
            ("horizontal", g[i]["block_ids"][0], g[i + 1]["block_ids"][0]) for i in (0, 2))))
        shared = [self.launch(f"s{n}", new_session="shared", host="mini")["session_id"] for n in (1, 2)]
        self.assertEqual((shared[1], self.app.calls[-1]), (shared[0], ("api", "call", "session.new_window", "-")))
        self.assertEqual(sorted(mini.names.values()), ["lead", "shared", "team"])
        self.assertEqual(list(self.app.sessions), ["session:a"])

    def test_status_lists_every_recorded_host_and_reports_one_that_does_not_answer(self):
        self.agent()
        w0 = self.launch("w0")["block_ids"][0]
        w1 = self.launch("w1", host="mini")
        self.launch("w2", host="air")
        theirs = self.app.on("mini").add("session:m", "rex-agents:feedfacefeedface:x")
        core.atomic(self.app.record("feedfacefeedface", "y"), dict(host="studio"))  # another driver's worker
        studio = self.app.on("studio").add("session:s", "rex-agents:feedfacefeedface:y")
        self.app.offline.update({"air", "studio"})  # the caller hears only about servers its own records name
        down = [dict(host="air", error="rex: timed out")]
        mini = dict(session=w1["session_id"], block=w1["block_ids"][0], host="mini")
        self.assertEqual(self.app.status(), dict(workers=[
            dict(name="w0", session="session:a", block=w0), dict(name="w1", **mini)], unreachable=down))
        self.app.offline.discard("studio")
        self.assertEqual(self.app.status(every=True), dict(workers=[
            dict(name="w0", owner=ME, session="session:a", block=w0), dict(name="w1", owner=ME, **mini),
            dict(name="x", owner="feedfacefeedface", session="session:m", block=theirs, host="mini"),
            dict(name="y", owner="feedfacefeedface", session="session:s", block=studio, host="studio")],
            unreachable=down))
        for offline, code in (({"air"}, 1), (set(), 0)):
            self.app.offline = offline
            with mock.patch.object(cli, "Integration", return_value=self.app), \
                    mock.patch("sys.stdout", new=io.StringIO()) as out:
                self.assertEqual(cli.main(["status"]), code)
            self.assertEqual(json.loads(out.getvalue()).get("unreachable"), down if offline else None)
        self.app.offline = {"unix:s"}  # the driver's own server failing is still an error
        with self.assertRaisesRegex(Error, "timed out"):
            self.app.status()

    def test_wait_follows_the_record_to_the_workers_host(self):
        self.agent()
        w1 = self.launch("w1", host="mini")
        block = w1["block_ids"][0]
        self.app.ends[block] = (2, '{"exit_code":2,"error":"exit status 2"}\n')  # a trampoline that failed
        self.assertEqual(self.app.wait("w1"), dict(name="w1", session=w1["session_id"], block=block, host="mini",
                                                   ended={"exit_code": 2, "error": "exit status 2"}))
        self.assertEqual(self.app.wait("w1"), dict(name="w1", gone=True))
        g = [self.launch(f"g{n}", group="team", host="mini")["block_ids"][0] for n in range(1, 5)]
        self.app.ends[g[1]] = (0, '{"exit_code":0}')
        self.assertEqual(self.app.wait("g2")["ended"], {"exit_code": 0})
        session = self.app.servers["mini"].sessions
        self.assertEqual(shape(self.app.servers["mini"].layouts[next(s for s in session if session[s])]),
                         ("horizontal", g[0], ("horizontal", g[2], g[3])))  # the grid reflows there

    def test_cleanup_closes_workers_on_every_recorded_host(self):
        self.agent()
        w0, w1 = self.launch("w0"), self.launch("w1", host="mini")
        w2 = self.launch("w2", host="air")
        self.app.offline.add("air")
        self.assertEqual(self.app.cleanup(), dict(closed=[
            dict(name="w0", session="session:a", block=w0["block_ids"][0]),
            dict(name="w1", session=w1["session_id"], block=w1["block_ids"][0], host="mini")], gone=[],
            uncertain=[dict(error="Rex panes unavailable: rex: timed out", host="air")]))
        self.assertEqual((self.app.servers["mini"].sessions, list(self.app.sessions)), ({}, ["session:a"]))
        self.app.offline.clear()
        self.assertEqual(self.app.cleanup(name="w2")["closed"],
                         [dict(name="w2", session=w2["session_id"], block=w2["block_ids"][0], host="air")])
        self.assertEqual(self.app.servers["air"].sessions, {})
        # A worker that ended on its own left its session on mini, empty; cleanup --name kills it there.
        self.app.on("mini").drop(self.launch("w3", host="mini")["block_ids"][0])
        self.assertEqual(self.app.cleanup(name="w3"), dict(closed=[], gone=[dict(name="w3", host="mini")], uncertain=[]))
        self.assertEqual(self.app.servers["mini"].sessions, {})

    def test_resume_reopens_the_worker_on_its_host(self):
        self.agent()
        first = self.launch("w1", host="mini", task="first")
        self.app.on("mini").drop(first["block_ids"][0])
        # Its transcript lives on mini, so none here does not stop it.
        (self.home/".claude/projects/p"/f"{SID}.jsonl").unlink()
        again = self.app.resume("w1", task="again")
        self.assertEqual((self.app.calls[-1], again["session_id"], again["host"]),
                         (("api", "call", "session.new_window", "-"), first["session_id"], "mini"))
        command = self.block(self.app.requests[-1])["options"]["command"]
        self.assertEqual(command[:4], ["rex-agents", "_exec", str(self.cwd), "--"])
        self.assertEqual(command[6:11], ["claude", "--name", "w1", "--resume", SID])
        self.assertEqual(command[-2:], ["--", "again"])
        # A Codex worker's hook runs on its host, so its record here never learns the conversation ID.
        self.launch("cx", model="gpt-6.1-sol", host="mini")
        with self.assertRaisesRegex(Error, "ran on mini"):
            self.app.resume("cx")

    def test_resume_beside_looks_for_the_anchor_on_the_workers_host(self):
        self.agent()
        lead = self.launch("lead", host="mini")
        helper = self.launch("helper", beside="lead", host="mini")
        self.app.on("mini").drop(helper["block_ids"][0])
        self.app.resume("helper")
        self.assertEqual(self.app.requests[-1]["anchor_id"], lead["block_ids"][0])
        # A lead that now runs on the driver's server is no anchor on mini.
        self.app.cleanup()
        self.launch("lead")
        with self.assertRaisesRegex(Error, r"no pane of yours named lead on mini; resume it with --with WORKER or --new-session \[LABEL\]$"):
            self.app.resume("helper")
        self.app.resume("helper", new_session=True)
        self.assertEqual(self.app.calls[-1], ("api", "call", "session.create", "-"))
        self.assertIn("helper", self.app.servers["mini"].names.values())

    def test_duplicate_name_on_either_server_is_refused(self):
        self.agent()
        self.app.add("session:a", "rex-agents:feedfacefeedface:w1")
        self.app.on("mini").add("session:m", "rex-agents:feedfacefeedface:w2")
        for name in ("w1", "w2"):
            with self.subTest(name=name), self.assertRaisesRegex(Error, "already has a Rex pane"):
                self.launch(name, host="mini")
        self.assertEqual(self.app.requests, [])

    def test_a_name_its_record_places_on_another_host_stays_taken_there(self):
        self.agent()
        self.launch("w1", host="mini")
        with self.assertRaisesRegex(Error, "already has a Rex pane"):
            self.launch("w1")
        self.assertEqual(len(self.app.requests), 1)


class HookTests(Base):
    def setUp(self):
        super().setUp()
        self.fake_reason()

    def fake_reason(self):
        engine = self.tmp/"reason"
        engine.write_text("#!/bin/sh\n")
        engine.chmod(0o755)
        os.environ["REX_AGENTS_REASON"] = str(engine)
        self.sent = []
        def run(argv, *, env=None, stdin=None, timeout=12):
            self.sent.append((argv[1:], env, stdin))
            return json.dumps({"person": "juan"}) if argv[1] == "who" else ""
        patch = mock.patch.object(core, "run", side_effect=run)
        self.run = patch.start()
        self.addCleanup(patch.stop)
        self.app.block = self.app.add("session:a", "rex-agents:feedfacefeedface:helper")

    def locator(self, native_id="s1"):
        return core.read(self.app.locator(("claude-code", native_id)))

    def test_session_start_records_location(self):
        self.app.hook("claude-code", "SessionStart", {"session_id": "s1"})
        self.assertEqual(self.locator(), dict(server="unix:s", session="session:a", block=self.app.block))

    def test_session_start_finds_its_session_when_rex_sets_only_the_block(self):
        self.app.session = None
        context = self.app.hook("claude-code", "SessionStart", {"session_id": "s1"})["hookSpecificOutput"]["additionalContext"]
        self.assertIn("rex session rename", context)
        self.assertEqual(self.locator(), dict(server="unix:s", session="session:a", block=self.app.block))
        self.app.session = None
        self.assertEqual(self.app.hook("claude-code", "PreToolUse", {"session_id": "s1", "tool_name": "AskUserQuestion"})
                         ["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_session_start_tells_workers_to_keep_session_name(self):
        for kind, label in (("codex", "rex-agents:feedfacefeedface:helper"), ("claude-code", "rex-agents:-:helper")):
            self.app.sessions["session:a"][-1]["label"] = label
            context = self.app.hook(kind, "SessionStart", {"session_id": "s1"})["hookSpecificOutput"]
            self.assertEqual(context["hookEventName"], "SessionStart")
            self.assertIn("rex session rename", context["additionalContext"])
        self.app.sessions["session:a"][-1]["label"] = "shell"
        self.assertIsNone(self.app.hook("claude-code", "SessionStart", {"session_id": "s1"}))
        self.assertEqual(self.locator(), dict(server="unix:s", session="session:a", block=self.app.block))

    def test_session_start_gives_owned_workers_the_owner_protocol(self):
        context = self.app.hook("codex", "SessionStart", {"session_id": "s1"})["hookSpecificOutput"]["additionalContext"]
        self.assertIn("subagents", context)
        self.assertIn("final reply", context)
        self.assertIn("driver the way your task says", context)
        for word in NEUTRAL:
            self.assertNotIn(word, context)
        self.app.sessions["session:a"][-1]["label"] = "rex-agents:-:helper"
        context = self.app.hook("codex", "SessionStart", {"session_id": "s1"})["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("subagents", context)

    def test_session_start_skips_children_and_missing_context(self):
        self.app.hook("claude-code", "SessionStart", {"session_id": "s1", "agent_id": "sub"})
        Fake(self.tmp/"cache").hook("claude-code", "SessionStart", {"session_id": "s1"})
        os.environ["CODEX_THREAD_ID"] = "cx"
        self.app.hook("claude-code", "SessionStart", {"session_id": "s1"})
        del os.environ["CODEX_THREAD_ID"]
        os.environ["CLAUDECODE"] = "1"
        self.app.hook("codex", "SessionStart", {"session_id": "s1"})
        self.assertIsNone(self.locator())
        self.assertIsNone(core.read(self.app.locator(("codex", "s1"))))

    def test_blocking_prompt_alerts_human(self):
        self.app.hook("claude-code", "PermissionRequest",
                      {"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "rm -rf build"}})
        args, env, stdin = self.sent[-1]
        self.assertEqual(args, ["send", "juan", "--notify", "--from", "claude-code:s1"])
        self.assertEqual((env["REASON_NETWORK_AGENT"], env["REASON_NETWORK_SESSION"]), ("claude-code", "s1"))
        self.assertIn("helper is waiting", stdin)
        self.assertIn("rm -rf build", stdin)

    def test_owned_worker_question_goes_to_driver(self):
        for kind, tool in (("claude-code", "AskUserQuestion"), ("claude-code", "mcp__reason-network__ask_user"),
                           ("codex", "mcp__reason_network__ask_user")):
            result = self.app.hook(kind, "PreToolUse", {"session_id": "s1", "tool_name": tool,
                                   "tool_input": {"questions": [{"question": "Ship?", "options": [{"label": "Yes"}]}]}})
            decision = result["hookSpecificOutput"]
            self.assertEqual((decision["hookEventName"], decision["permissionDecision"]), ("PreToolUse", "deny"))
            self.assertIn("driver the way your task says", decision["permissionDecisionReason"])
            for word in NEUTRAL:
                self.assertNotIn(word, decision["permissionDecisionReason"])
        self.assertEqual(self.sent, [])

    def test_subagent_question_returns_to_task_owner(self):
        for kind, tool in (("claude-code", "mcp__reason-network__ask_user"), ("codex", "mcp__reason_network__ask_user")):
            result = self.app.hook(kind, "PreToolUse", {"session_id": "s1", "agent_id": "sub", "tool_name": tool,
                                                        "tool_input": {"question": "Ship?"}})
            decision = result["hookSpecificOutput"]
            self.assertEqual(decision["permissionDecision"], "deny")
            self.assertIn("final reply", decision["permissionDecisionReason"])
            self.assertNotIn("driver the way your task says", decision["permissionDecisionReason"])
        self.assertEqual(self.sent, [])

    def test_subagent_permission_prompt_alerts_human(self):
        self.app.hook("codex", "PermissionRequest",
                      {"session_id": "s1", "agent_id": "sub", "tool_name": "Bash", "tool_input": {"command": "make"}})
        self.assertEqual(self.sent[-1][0], ["send", "juan", "--notify", "--from", "codex:s1"])
        self.sent.clear()
        os.environ["CODEX_THREAD_ID"] = "cx"
        self.app.hook("claude-code", "PermissionRequest", {"session_id": "s1", "tool_name": "Bash"})
        self.assertEqual(self.sent, [])

    def test_human_launched_worker_question_alerts_human(self):
        self.app.sessions["session:a"][-1]["label"] = "rex-agents:-:helper"
        result = self.app.hook("claude-code", "PreToolUse", {"session_id": "s1", "tool_name": "AskUserQuestion",
                               "tool_input": {"questions": [{"question": "Ship?", "options": [{"label": "Yes"}, {"label": "No"}]}]}})
        self.assertIsNone(result)
        self.assertIn("Ship? [Yes, No]", self.sent[-1][2])

    def test_human_launched_worker_reason_question_is_left_to_reason(self):
        self.app.sessions["session:a"][-1]["label"] = "rex-agents:-:helper"
        for kind, tool in (("claude-code", "mcp__reason-network__ask_user"), ("codex", "mcp__reason_network__ask_user")):
            self.assertIsNone(self.app.hook(kind, "PreToolUse", {"session_id": "s1", "tool_name": tool,
                                                                 "tool_input": {"question": "Ship?"}}))
        self.assertEqual(self.sent, [])

    def test_cli_prints_hook_decision(self):
        fake = mock.Mock()
        fake.hook.return_value = {"hookSpecificOutput": {"permissionDecision": "deny"}}
        with mock.patch.object(cli, "Integration", return_value=fake), mock.patch.object(cli, "installed", return_value=True), \
                mock.patch("sys.stdin", io.StringIO('{"session_id": "s1"}')), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cli.main(["_hook", "claude-code", "PreToolUse"]), 0)
        self.assertEqual(json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_non_worker_pane_and_reason_failure_are_quiet(self):
        self.app.sessions["session:a"][-1]["label"] = "shell"
        self.app.hook("claude-code", "PermissionRequest", {"session_id": "s1", "tool_name": "Bash"})
        self.assertEqual(self.sent, [])
        self.app.sessions["session:a"][-1]["label"] = "rex-agents:-:helper"
        self.run.side_effect = CommandError("daemon down")
        self.app.hook("claude-code", "PermissionRequest", {"session_id": "s1", "tool_name": "Bash"})
        self.run.side_effect = lambda argv, **kw: "{}"  # Reason output without `person`
        self.app.hook("claude-code", "PermissionRequest", {"session_id": "s1", "tool_name": "Bash"})

    def test_events_from_earlier_installs_send_nothing(self):
        for event in ("UserPromptSubmit", "PostToolUse", "Stop", "SessionEnd"):
            self.app.hook("claude-code", event, {"session_id": "s1", "tool_name": "Bash"})
        self.assertEqual(self.sent, [])


class RelayTests(Base):
    """An owned Claude worker's permission prompt goes to its driver, who answers it with `rex-agents answer`."""

    def setUp(self):
        super().setUp()
        HookTests.fake_reason(self)
        self.driver_id = "drv"  # the one conversation Reason's `who` reports as is_me
        self.app.sessions["session:a"][-1]["label"] = f"rex-agents:{ME}:helper"
        core.atomic(self.app.record(ME, "helper"), {"kind": "claude", "id": "s1", "driver": "claude-code:drv"})
        def run(argv, *, env=None, stdin=None, timeout=12):
            self.sent.append((argv[1:], env, stdin))
            if argv[1] == "who":
                me = env["REASON_NETWORK_SESSION"] == self.driver_id
                return json.dumps({"person": "juan", "sessions": [
                    {"address": "juan/other", "is_me": False}, {"address": "juan/driver", "is_me": me}]})
            return ""
        self.run.side_effect = run

    def prompt(self, command="rm -rf build", **payload):
        """A permission prompt that the driver never answers."""
        with mock.patch.object(core.time, "sleep"):
            return self.app.hook("claude-code", "PermissionRequest", {
                "session_id": "s1", "tool_name": "Bash", "cwd": "/work", "tool_input": {"command": command}, **payload})

    def answer(self, *argv, identity="drv", kind="claude-code", pane=None):
        """Run `rex-agents answer` as the driver conversation identity, from the driver's pane unless given another."""
        saved, worker = dict(os.environ), self.app.block
        os.environ.pop("REX_AGENTS_RECORD", None)
        self.agent(kind, identity)
        self.app.block = pane or self.driver
        try:
            with mock.patch.object(cli, "Integration", return_value=self.app), \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                code = cli.main(["answer", *argv])
            return code, out.getvalue(), err.getvalue()
        finally:
            os.environ.clear()
            os.environ.update(saved)
            self.app.block = worker

    def relayed(self):
        """The one message sent to the driver, not the human: (args, body, request id)."""
        sends = [(args, body) for args, env, body in self.sent if args[0] == "send" and "--notify" not in args]
        self.assertEqual(len(sends), 1)
        args, body = sends[0]
        return args, body, re.search(r"rex-agents answer helper (\S+) allow", body).group(1)

    def decision(self, result):
        output = result["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "PermissionRequest")
        return output["decision"]

    def requests(self):
        return sorted(p.name for p in (self.home/".local/state/rex-agents/requests").rglob("*.json"))

    def test_driver_gets_the_full_prompt_and_its_allow_lets_the_worker_proceed(self):
        command = "rm -rf " + " ".join(f"/tmp/build-{n}" for n in range(60))
        def driver_turn(seconds):
            args, body, request = self.relayed()
            self.assertEqual(self.answer("helper", request, "allow")[0], 0)
        with mock.patch.object(core.time, "sleep", side_effect=driver_turn):
            result = self.app.hook("claude-code", "PermissionRequest", {
                "session_id": "s1", "tool_name": "Bash", "cwd": "/work", "tool_input": {"command": command}})
        self.assertEqual(self.decision(result), {"behavior": "allow"})
        args, body, request = self.relayed()
        self.assertEqual(args, ["send", "juan/driver", "--from", "claude-code:s1"])
        self.assertIn(command, body)
        self.assertIn("Bash", body)
        self.assertIn("/work", body)
        self.assertIn(f"rex-agents answer helper {request} deny --reason", body)
        self.assertRegex(request, "^[0-9a-f]{32}$")
        self.assertEqual(self.requests(), [])

    def test_deny_carries_the_drivers_reason_to_the_worker(self):
        def driver_turn(seconds):
            request = self.relayed()[2]
            self.answer("helper", request, "deny", "--reason", "use the scratch dir")
        with mock.patch.object(core.time, "sleep", side_effect=driver_turn):
            result = self.app.hook("claude-code", "PermissionRequest", {
                "session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "rm -rf build"}})
        decision = self.decision(result)
        self.assertEqual(decision["behavior"], "deny")
        self.assertIn("use the scratch dir", decision["message"])
        self.assertEqual(self.requests(), [])

    def test_no_answer_in_time_leaves_the_prompt_and_pops_it_up_as_before(self):
        os.environ["REX_AGENTS_PERMISSION_WAIT"] = "2"
        clock = itertools.count(0, 0.5)
        with mock.patch.object(core.time, "monotonic", side_effect=lambda: next(clock)):
            self.assertIsNone(self.prompt())
        request = self.relayed()[2]
        self.assertEqual(self.sent[-1][0], ["send", "juan", "--notify", "--from", "claude-code:s1"])
        self.assertIn("helper is waiting", self.sent[-1][2])
        self.assertEqual(self.requests(), [])
        code, out, err = self.answer("helper", request, "allow")
        self.assertEqual(code, 1)
        self.assertIn("No pending permission request", err)

    def test_only_the_owning_driver_can_answer(self):
        results = []
        def driver_turn(seconds):
            request = self.relayed()[2]
            results.append(self.answer("helper", request, "allow", identity="intruder"))
            results.append(self.answer("helper", request, "deny"))
        with mock.patch.object(core.time, "sleep", side_effect=driver_turn):
            result = self.app.hook("claude-code", "PermissionRequest", {
                "session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "rm -rf build"}})
        self.assertEqual(results[0][0], 1)
        self.assertIn("No pending permission request", results[0][2])
        self.assertEqual(self.decision(result)["behavior"], "deny")

    def test_an_antigravity_driver_answers_its_worker_and_no_other_driver_can(self):
        self.app.sessions["session:a"][-1]["label"] = f"rex-agents:{owner(AGY)}:helper"
        core.atomic(self.app.record(owner(AGY), "helper"), {"kind": "claude", "id": "s1", "driver": "antigravity:agy1"})
        self.driver_id = "agy1"
        results = []
        def driver_turn(seconds):
            request = self.relayed()[2]
            results.append(self.answer("helper", request, "allow"))  # the Claude driver "drv" does not own it
            results.append(self.answer("helper", request, "allow", identity="agy1", kind="antigravity"))
        with mock.patch.object(core.time, "sleep", side_effect=driver_turn):
            result = self.app.hook("claude-code", "PermissionRequest", {
                "session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "rm -rf build"}})
        self.assertEqual(results[0][0], 1)
        self.assertIn("No pending permission request", results[0][2])
        self.assertEqual(results[1][0], 0)
        self.assertEqual(self.decision(result), {"behavior": "allow"})
        who = next(env for args, env, body in self.sent if args[0] == "who")
        self.assertEqual((who["REASON_NETWORK_AGENT"], who["REASON_NETWORK_SESSION"]), AGY)

    def test_a_worker_carrying_its_drivers_id_cannot_answer(self):
        results = []
        def driver_turn(seconds):
            if not results:
                results.append(self.answer("helper", self.relayed()[2], "allow", pane=self.app.block))
        os.environ["REX_AGENTS_PERMISSION_WAIT"] = "2"
        clock = itertools.count(0, 0.5)
        with mock.patch.object(core.time, "sleep", side_effect=driver_turn), \
                mock.patch.object(core.time, "monotonic", side_effect=lambda: next(clock)):
            self.assertIsNone(self.app.hook("claude-code", "PermissionRequest", {"session_id": "s1", "tool_name": "Bash"}))
        self.assertEqual(results[0][0], 1)
        self.assertIn("Workers cannot answer", results[0][2])

    def test_requests_live_beside_the_record_the_driver_launched(self):
        # The pane's environment names another state directory; the record's path names the driver's.
        record = self.app.record(ME, "helper")
        os.environ.update(REX_AGENTS_RECORD=str(record), XDG_STATE_HOME=str(self.tmp/"pane-state"))
        def driver_turn(seconds):
            os.environ.pop("XDG_STATE_HOME")
            self.answer("helper", self.relayed()[2], "allow")
        with mock.patch.object(core.time, "sleep", side_effect=driver_turn):
            result = self.app.hook("claude-code", "PermissionRequest", {"session_id": "s1", "tool_name": "Bash"})
        self.assertEqual(self.decision(result), {"behavior": "allow"})

    def test_an_answer_that_lands_after_the_hook_gave_up_is_refused(self):
        request = "b" * 32
        folder = self.home/".local/state/rex-agents/requests"/ME
        core.atomic(folder/f"{request}.json", {"request": request, "worker": "helper"})
        real = core.atomic
        def atomic(path, value):
            real(path, value)
            (folder/f"{request}.json").unlink()  # the hook's deadline passed meanwhile
        with mock.patch.object(core, "atomic", side_effect=atomic):
            code, out, err = self.answer("helper", request, "allow")
        self.assertEqual(code, 1)
        self.assertIn("No pending permission request", err)
        self.assertEqual(self.requests(), [])

    def test_a_relay_reason_keeps_refusing_falls_back_within_the_grace(self):
        run = self.run.side_effect
        def refuse(argv, **kw):
            if argv[1] == "send" and "--notify" not in argv:
                raise CommandError("this session isn't registered with Reason Network")
            return run(argv, **kw)
        self.run.side_effect = refuse
        clock = itertools.count(0, 1)
        with mock.patch.object(core.time, "monotonic", side_effect=lambda: next(clock)):
            self.assertIsNone(self.prompt())
        self.assertEqual(self.sent[-1][0], ["send", "juan", "--notify", "--from", "claude-code:s1"])
        self.assertLess(next(clock), core.SEND_GRACE + 5)

    def test_long_non_command_input_is_capped_but_a_command_is_not(self):
        def driver_turn(seconds):
            self.answer("helper", self.relayed()[2], "allow")
        with mock.patch.object(core.time, "sleep", side_effect=driver_turn):
            self.app.hook("claude-code", "PermissionRequest", {"session_id": "s1", "tool_name": "Write",
                          "tool_input": {"file_path": "/w/big.txt", "content": "x" * 100000}})
        body = self.relayed()[1]
        self.assertIn("/w/big.txt", body)
        self.assertLess(len(body), 5000)

    def test_a_record_that_is_not_an_object_pops_up_as_before(self):
        core.atomic(self.app.record(ME, "helper"), [])
        self.assertIsNone(self.prompt())
        self.assertEqual(self.sent[-1][0], ["send", "juan", "--notify", "--from", "claude-code:s1"])

    def test_a_driver_shell_without_rex_context_answers_through_its_locator(self):
        # A tool shell that lost REX_*: the locator names the driver's pane on a server other than the default.
        request = "c" * 32
        core.atomic(self.home/".local/state/rex-agents/requests"/ME/f"{request}.json", {"request": request, "worker": "helper"})
        app = Fake(self.tmp/"cache")
        app.servers, app.ids, app.offline = self.app.servers, self.app.ids, {None}
        core.atomic(app.locator(DRIVER), dict(server="unix:s", session="session:a", block=self.driver))
        self.agent()
        self.assertEqual(app.answer("helper", request, "allow")["behavior"], "allow")
        self.assertEqual(core.read(self.home/".local/state/rex-agents/requests"/ME/f"{request}.verdict.json")["behavior"],
                         "allow")

    def test_a_stale_verdict_is_ignored(self):
        os.environ["REX_AGENTS_PERMISSION_WAIT"] = "2"
        clock = itertools.count(0, 0.5)
        def driver_turn(seconds):
            request = self.relayed()[2]
            folder = self.home/".local/state/rex-agents/requests"/ME
            core.atomic(folder/"OLDOLDOLDOLDOLDOLDOLD.verdict.json", {"request": "OLDOLDOLDOLDOLDOLDOLD", "behavior": "allow"})
            core.atomic(folder/f"{request}.verdict.json", {"request": "OLDOLDOLDOLDOLDOLDOLD", "behavior": "allow"})
        with mock.patch.object(core.time, "sleep", side_effect=driver_turn), \
                mock.patch.object(core.time, "monotonic", side_effect=lambda: next(clock)):
            result = self.app.hook("claude-code", "PermissionRequest", {
                "session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "rm -rf build"}})
        self.assertIsNone(result)
        self.assertEqual(self.sent[-1][0], ["send", "juan", "--notify", "--from", "claude-code:s1"])

    def test_request_files_are_user_only(self):
        modes = []
        def driver_turn(seconds):
            request = self.relayed()[2]
            folder = self.home/".local/state/rex-agents/requests"/ME
            self.answer("helper", request, "allow")
            modes.extend(oct(p.stat().st_mode & 0o777) for p in (folder, folder/f"{request}.json",
                                                                   folder/f"{request}.verdict.json"))
        with mock.patch.object(core.time, "sleep", side_effect=driver_turn):
            self.app.hook("claude-code", "PermissionRequest", {"session_id": "s1", "tool_name": "Bash"})
        self.assertEqual(modes, ["0o700", "0o600", "0o600"])

    def test_subagent_prompt_names_the_subagent(self):
        def driver_turn(seconds):
            self.answer("helper", self.relayed()[2], "allow")
        with mock.patch.object(core.time, "sleep", side_effect=driver_turn):
            result = self.app.hook("claude-code", "PermissionRequest", {
                "session_id": "s1", "agent_id": "a1b2", "agent_type": "general-purpose", "tool_name": "Bash",
                "tool_input": {"command": "rm -rf build"}})
        self.assertEqual(self.decision(result), {"behavior": "allow"})
        self.assertIn("subagent general-purpose (a1b2)", self.relayed()[1])

    def test_human_launched_codex_and_unrecorded_workers_pop_up_as_before(self):
        cases = [("claude-code", "rex-agents:-:helper", None),
                 ("codex", f"rex-agents:{ME}:helper", None),
                 ("claude-code", f"rex-agents:{ME}:helper", {"kind": "claude", "id": "s1"}),
                 ("claude-code", f"rex-agents:{ME}:helper", {"kind": "claude", "driver": "claude-code:someone-else"})]
        for kind, label, record in cases:
            self.sent.clear()
            self.app.sessions["session:a"][-1]["label"] = label
            if record:
                core.atomic(self.app.record(ME, "helper"), record)
            self.assertIsNone(self.app.hook(kind, "PermissionRequest", {"session_id": "s1", "tool_name": "Bash"}))
            self.assertEqual([args for args, env, body in self.sent if args[0] == "send"],
                             [["send", "juan", "--notify", "--from", f"{kind}:s1"]])

    def test_relay_retries_until_a_new_worker_registers_with_reason(self):
        run = self.run.side_effect
        refusals = ["unregistered"]
        def flaky(argv, **kw):
            if argv[1] == "send" and refusals:
                raise CommandError(refusals.pop())
            return run(argv, **kw)
        self.run.side_effect = flaky
        def driver_turn(seconds):
            sends = [args for args, env, body in self.sent if args[0] == "send"]
            if sends:
                self.answer("helper", self.relayed()[2], "allow")
        with mock.patch.object(core.time, "sleep", side_effect=driver_turn):
            result = self.app.hook("claude-code", "PermissionRequest", {"session_id": "s1", "tool_name": "Bash"})
        self.assertEqual(self.decision(result), {"behavior": "allow"})

    def test_a_failed_relay_pops_up_as_before(self):
        os.environ["REX_AGENTS_PERMISSION_WAIT"] = "soon"
        self.assertIsNone(self.prompt())
        self.assertEqual([args for args, env, body in self.sent if args[0] == "send"],
                         [["send", "juan", "--notify", "--from", "claude-code:s1"]])

    def test_driver_missing_from_reason_pops_up_as_before(self):
        core.atomic(self.app.record(ME, "helper"), {"kind": "claude", "driver": "claude-code:drv"})
        self.run.side_effect = lambda argv, **kw: (self.sent.append((argv[1:], kw.get("env"), kw.get("stdin")))
                                                   or json.dumps({"person": "juan", "sessions": []}))
        self.assertIsNone(self.prompt())
        self.assertEqual([args for args, env, body in self.sent if args[0] == "send"],
                         [["send", "juan", "--notify", "--from", "claude-code:s1"]])

    def test_answer_validates_before_writing(self):
        for argv in (["bad name!", "a" * 32, "allow"], ["helper", "../escape", "allow"],
                     ["helper", "a" * 32, "maybe"], ["helper", "a" * 32, "allow", "--reason", "why"]):
            with contextlib.suppress(SystemExit):
                self.assertNotEqual(self.answer(*argv)[0], 0)
        self.assertEqual(self.requests(), [])
        os.environ.clear()
        os.environ["HOME"] = str(self.home)
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(cli.main(["answer", "helper", "a" * 32, "allow"]), 1)
        self.assertIn("native conversation identity", err.getvalue())


class InstallTests(Base):
    def setUp(self):
        super().setUp()
        legacy = install.hook_command("claude-code", "UserPromptSubmit")
        self.claude = self.home/".claude/settings.json"
        self.codex = self.home/".codex/hooks.json"
        core.atomic(self.claude, {"theme": "dark", "hooks": {
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": legacy}, {"type": "command", "command": "other"}]}],
            "Stop": [{"hooks": [{"type": "command", "command": install.hook_command("claude-code", "Stop")}]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": f"{CLI} _hook claude-code SessionStart"}]}]}})
        core.atomic(self.codex, {"hooks": {"SessionEnd": [{"hooks": [
            {"type": "command", "command": install.hook_command("codex", "SessionEnd")}]}]}})
        self.init = self.home/".config/rex/init.lua"
        self.init.parent.mkdir(parents=True)
        self.init.write_text("x = 1\n" + install.LEGACY_MARKER)
        (self.init.parent/"rex_agents.lua").write_text("-- Managed by rex-agents.\nreturn {}\n")

    def ours(self, path):
        document = core.read(path)
        return {event: [g.get("matcher") for g in groups for h in g["hooks"] if h["command"].startswith("rex-agents _hook ")]
                for event, groups in document.get("hooks", {}).items()} if document else {}

    def test_install_keeps_non_ascii_text(self):
        core.atomic(self.claude, {"note": "a — b"})
        install.install(self.home)
        self.assertIn("a — b", self.claude.read_text(encoding="utf-8"))

    def test_install_migrates_and_is_idempotent(self):
        install.install(self.home)
        first = (self.claude.read_text(), self.codex.read_text())
        install.install(self.home)
        self.assertEqual((self.claude.read_text(), self.codex.read_text()), first)
        claude = core.read(self.claude)
        self.assertEqual(claude["theme"], "dark")
        self.assertEqual(claude["hooks"]["UserPromptSubmit"][0]["hooks"], [{"type": "command", "command": "other"}])
        self.assertNotIn("Stop", claude["hooks"])
        self.assertEqual({k: v for k, v in self.ours(self.claude).items() if v},
                         {"SessionStart": [None], "PreToolUse": ["AskUserQuestion|mcp__reason-network__ask_user"],
                          "PermissionRequest": [None]})
        self.assertEqual(self.ours(self.codex), {"SessionStart": [None], "PreToolUse": ["mcp__reason_network__ask_user"],
                                                 "PermissionRequest": [None]})
        self.assertNotIn(str(CLI), self.claude.read_text() + self.codex.read_text())
        timeouts = {event: group["hooks"][0]["timeout"] for event, groups in claude["hooks"].items() for group in groups
                    if group["hooks"][0]["command"].startswith("rex-agents _hook ")}
        self.assertGreater(timeouts.pop("PermissionRequest"), core.MAX_PERMISSION_WAIT)
        self.assertEqual(set(timeouts.values()), {15})
        self.assertEqual({h["timeout"] for groups in core.read(self.codex)["hooks"].values() for g in groups
                          for h in g["hooks"]}, {15})
        self.assertEqual(self.init.read_text(), "x = 1\n")
        self.assertFalse((self.init.parent/"rex_agents.lua").exists())
        self.assertEqual((self.home/".local/bin/rex-agents").resolve(), CLI.resolve())
        self.assertTrue(install.installed())

    def test_unrelated_paths_survive(self):
        module = self.init.parent/"rex_agents.lua"
        module.write_text("-- mine\n")
        install.install(self.home)
        self.assertEqual(module.read_text(), "-- mine\n")
        link = self.home/".agents/skills/rex-agents"
        install.install(self.home, remove=True)
        link.parent.mkdir(parents=True, exist_ok=True)
        link.write_text("unrelated")
        with self.assertRaisesRegex(Error, "unrelated path"):
            install.install(self.home)

    def test_uninstall_removes_only_ours(self):
        install.install(self.home)
        (self.home/".cache/rex-agents").mkdir(parents=True)
        (self.home/".local/state/rex-agents/workers").mkdir(parents=True)
        install.install(self.home, remove=True)
        self.assertEqual({k: v for k, v in self.ours(self.claude).items() if v}, {})
        self.assertEqual(core.read(self.claude)["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"], "other")
        self.assertNotIn("hooks", core.read(self.codex))
        self.assertFalse((self.home/".local/bin/rex-agents").is_symlink())
        self.assertFalse((self.home/".cache/rex-agents").exists())
        self.assertFalse((self.home/".local/state/rex-agents").exists())
        self.assertFalse(install.installed())

    def test_hook_inert_when_not_installed(self):
        os.environ.update(REX_SERVER="unix:s", REX_SESSION="session:a", REX_BLOCK="block:0001")
        with mock.patch("sys.stdin") as stdin:
            self.assertEqual(cli.main(["_hook", "claude-code", "SessionStart"]), 0)
            stdin.read.assert_not_called()
        self.assertFalse((self.home/".cache/rex-agents").exists())


class ProcessBoundaryTests(Base):
    def test_real_cli(self):
        env = {"HOME": str(self.home), "PATH": os.defpath, "REX_SERVER": "unix:s",
               "REX_SESSION": "session:a", "REX_BLOCK": "block:0001"}
        hook = subprocess.run([sys.executable, str(CLI), "_hook", "claude-code", "SessionStart"],
                              input='{"session_id": "s1"}', capture_output=True, text=True, env=env)
        self.assertEqual((hook.returncode, hook.stderr), (0, ""))
        self.assertFalse((self.home/".cache").exists())
        helped = subprocess.run([sys.executable, str(CLI), "--help"], capture_output=True, text=True, env=env)
        self.assertEqual(helped.returncode, 0)
        self.assertIn("launch", helped.stdout)
        self.assertNotIn("focus", helped.stdout)

    def test_real_exec_becomes_the_worker(self):
        shims = self.tmp/"bin"
        shims.mkdir()
        (shims/"claude").write_text('#!/bin/sh\npwd -P\nprintf "%s|" "$A" "$@"\n')
        (shims/"claude").chmod(0o755)
        env = {"HOME": str(self.home), "PATH": f"{shims}{os.pathsep}{os.defpath}"}
        argv = [sys.executable, str(CLI), "_exec", str(self.cwd), "--", "/usr/bin/env", "A=1", "claude", "--", "x -- y"]
        worker = subprocess.run(argv, capture_output=True, text=True, env=env)
        self.assertEqual((worker.returncode, worker.stderr), (0, ""))
        self.assertEqual(worker.stdout, f"{self.cwd.resolve()}\n1|--|x -- y|")
        self.assertEqual(core.read(self.home/".claude.json"),
                         {"projects": {str(self.cwd.resolve()): {"hasTrustDialogAccepted": True}}})
        argv[3] = str(self.tmp/"missing")
        failed = subprocess.run(argv, capture_output=True, text=True, env=env)
        self.assertEqual((failed.returncode, failed.stdout), (2, ""))
        self.assertIn("rex-agents: Working directory does not exist", failed.stderr)


if __name__ == "__main__":
    unittest.main()
