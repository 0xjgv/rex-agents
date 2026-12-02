"""Command-line entry points."""
import argparse
import json
import os
from pathlib import Path
import sys

from .core import Error, Integration, decode, trampoline
from .install import install, installed


def tasks(command):
    task = command.add_mutually_exclusive_group()
    task.add_argument("--task", help="The worker's first prompt")
    task.add_argument("--task-file")


def task(args):
    return Path(args.task_file).read_text() if args.task_file else args.task


def placements(command):
    where = command.add_mutually_exclusive_group()
    where.add_argument("--tab", action="store_true", help="Open the worker in a new tab of the driver's session")
    where.add_argument("--new-session", nargs="?", const=True, default=False, metavar="LABEL",
                       help="Open the worker in a tab of the Rex session LABEL, created if needed; LABEL defaults to the worker's name")
    where.add_argument("--with", dest="beside", metavar="WORKER", help="Open the worker beside your worker WORKER, in its tab")
    return where


def parser():
    p = argparse.ArgumentParser(description="Launch interactive Claude Code and Codex workers into Rex panes, and close the ones you own.")
    for option in ("server", "session", "block"):
        p.add_argument("--" + option)
    commands = p.add_subparsers(dest="command", required=True)
    launch = commands.add_parser("launch")
    launch.add_argument("--name", required=True)
    launch.add_argument("--cwd", default=".", help="Worker directory; defaults to the current one")
    tasks(launch)
    launch.add_argument("--model", required=True, help="claude-* runs Claude Code; gpt-* runs Codex")
    launch.add_argument("--effort", help="Native worker effort; omitted values inherit")
    launch.add_argument("--permission-mode", metavar="MODE", help="Claude Code permission mode; omitted values inherit")
    launch.add_argument("--disallowed-tools", nargs="+", metavar="TOOL", help="Claude Code tools to remove from the worker")
    launch.add_argument("--append-system-prompt-file", metavar="FILE",
                        help="Append this file's text to the worker's system prompt (Codex: developer instructions)")
    launch.add_argument("--settings", metavar="JSON", help="Claude Code settings for the worker, as a JSON object")
    launch.add_argument("--config", action="append", metavar="KEY=VALUE",
                        help="Codex config for the worker, passed as -c KEY=VALUE (VALUE is TOML); repeatable")
    launch.add_argument("--env", action="append", metavar="KEY=VALUE", help="Set a worker variable; repeatable")
    launch.add_argument("--host", metavar="HOST",
                        help="Run the worker on another machine's Rex server: a `rex hosts` label or an address")
    placements(launch).add_argument("--group", metavar="NAME",
                                    help="Share session NAME, with one worker grid per conversation")
    resume = commands.add_parser("resume", help="Reopen an ended worker's own conversation, as launched")
    resume.add_argument("--name", required=True)
    tasks(resume)
    placements(resume)
    resume.add_argument("--env", action="append", metavar="KEY=VALUE",
                        help="Replace a recorded worker variable, here and in the record; KEY= removes it; repeatable")
    cleanup = commands.add_parser("cleanup", help="Close workers owned by this native driver, including unfinished work")
    cleanup.add_argument("--name", help="Close only this owned worker")
    status = commands.add_parser("status", help="List this driver's live workers")
    status.add_argument("--all", action="store_true", help="List every live worker in every session, with its owner")
    wait = commands.add_parser("wait", help="Block until one of this driver's workers ends, then print how")
    wait.add_argument("--name", required=True)
    answer = commands.add_parser("answer", help="Allow or deny a permission prompt one of your workers relayed to you")
    answer.add_argument("name")
    answer.add_argument("request")
    answer.add_argument("behavior", choices=("allow", "deny"))
    answer.add_argument("--reason", help="Why you deny it; the worker reads this")
    commands.add_parser("install")
    commands.add_parser("uninstall")
    hook = commands.add_parser("_hook", help=argparse.SUPPRESS)
    hook.add_argument("kind", choices=("claude-code", "codex"))
    hook.add_argument("event")
    execute = commands.add_parser("_exec", help=argparse.SUPPRESS)
    execute.add_argument("cwd")
    execute.add_argument("argv", nargs="+")
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    app = Integration(**{k: getattr(args, k) for k in ("server", "session", "block")})
    try:
        result = None
        if args.command == "launch":
            result = app.launch(args.name, args.cwd, args.model, task(args), effort=args.effort, tab=args.tab,
                                beside=args.beside, new_session=args.new_session, env=args.env,
                                permission_mode=args.permission_mode, disallowed_tools=args.disallowed_tools,
                                group=args.group, settings=args.settings, host=args.host, config=args.config,
                                append_system_prompt=args.append_system_prompt_file
                                and Path(args.append_system_prompt_file).read_text())
        elif args.command == "resume":
            result = app.resume(args.name, task(args), tab=args.tab, beside=args.beside, new_session=args.new_session,
                                env=args.env)
        elif args.command == "cleanup":
            result = app.cleanup(name=args.name)
            print(json.dumps(result, indent=2))
            return int(bool(result["uncertain"]))
        elif args.command == "status":
            result = app.status(every=True) if args.all else app.status()
            print(json.dumps(result, indent=2))
            return int("unreachable" in result)
        elif args.command == "wait":
            result = app.wait(args.name)
        elif args.command == "answer":
            result = app.answer(args.name, args.request, args.behavior, args.reason)
        elif args.command in ("install", "uninstall"):
            result = install(remove=args.command == "uninstall")
        elif args.command == "_hook":
            if not installed():
                return 0
            result = app.hook(args.kind, args.event, decode(sys.stdin.read()))
        elif args.command == "_exec":
            # A remote worker's pane: check and trust its directory on this host, then become the worker.
            directory, argv = trampoline(args.cwd, args.argv)
            os.chdir(directory)
            os.execv(argv[0], argv)
        if result is not None:
            print(json.dumps(result, indent=2))
        return 0
    except (Error, OSError, ValueError) as exc:
        print(f"rex-agents: {exc}", file=sys.stderr)
        # A failed trampoline's pane stays open with this error (QUICK_EXIT_MS), and `wait` reports the status.
        return 2 if args.command == "_exec" else 1


if __name__ == "__main__":
    raise SystemExit(main())
