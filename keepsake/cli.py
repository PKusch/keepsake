"""Command line: init, check, approve, reject, pending, guard, hook."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from . import __version__
from .patterns import canonical, discover, display_path
from .report import check, check_one, render, render_file, summary_lines, to_json
from .scan import rank, scan_text
from .store import Store, wired_events

EXIT_CLEAN = 0
EXIT_CHANGED = 1
EXIT_LOUD = 2
EXIT_ERROR = 3

LOUD = "high"


def _root(args) -> Path:
    return Path(args.root).resolve() if args.root else Path.cwd()


def _store_or_fail(args) -> Store:
    store = Store.find(_root(args))
    if store is None:
        lost = Store.find_lost(_root(args))
        if lost is not None:
            print(f"keepsake: {_lost_message(lost)}", file=sys.stderr)
            raise SystemExit(EXIT_ERROR)
        print("keepsake: no approved memory here. Run `keepsake init` first.", file=sys.stderr)
        raise SystemExit(EXIT_ERROR)
    return store


def _lost_message(store: Store) -> str:
    """What is wrong when the store is gone, and how a person puts it right."""
    if store.committed():
        fix = "git still has them: `git restore --source=HEAD --staged --worktree .keepsake` there brings them back"
    else:
        fix = "read the memory files first, then run `keepsake init` there, which approves them as they are now"
    return (f"the record of approved memory is missing from {store.dir}, so nothing is being held "
            f"and memory changes take effect unseen. To put it right, {fix}.")


def cmd_init(args) -> int:
    root = _root(args)
    store = Store(root)
    if store.initialised and not args.force:
        print(f"keepsake: already initialised at {store.dir}. Use `keepsake approve` to update, or --force to start over.")
        return EXIT_ERROR
    store.write_config({"version": 1, "include": store.config()["include"]})
    if args.home:
        store.add_home()
    files = {}
    worst: dict[str, str] = {}
    loud: dict[str, list[str]] = {}
    for path in discover(root, store.include(), store.exclude()):
        key = display_path(path, root)
        text = path.read_text("utf-8", errors="replace")
        files[key] = store.approve(key, text)
        # init approves what is there, but it should not do so silently.
        reasons = [
            f"{f.meaning}: {_short(v.text)}"
            for v in scan_text(text) for f in v.findings if rank(f.severity) >= rank(LOUD)
        ]
        if reasons:
            loud[key] = reasons
        worst[key] = max((f.severity for v in scan_text(text) for f in v.findings), key=rank, default="none")
    store.write_index(files)
    # init is the first and often largest yes, so history starts with it.
    for key in sorted(files):
        store.log_approval(key, worst[key], source="init")
    print(f"keepsake: approved {len(files)} memory file{'s' if len(files) != 1 else ''} as they are now.")
    for key in sorted(files):
        print(f"  {key}")
        for reason in loud.get(key, []):
            print(f"    ! already in it: {reason}")
    if loud:
        print("Lines marked ! would be loud if an agent added them. Check they are yours.")
    if not files:
        print("  (none found yet; a new one will show up in `keepsake check`)")
    print(f"Store: {display_path(store.dir, root)}/  (commit it; pending/ is ignored)")
    print("Next: `keepsake hook` prints the settings that hold an agent's writes until you approve them.")
    return EXIT_CLEAN


HOOK_EVENTS = ("SessionStart", "PreToolUse", "PostToolUse")


def missing_hook_events(root: Path) -> list[str]:
    """Events the keepsake guard is not wired to, when it is wired to some.
    Settings written before 17 November 2026 have PostToolUse only, so they
    miss the session-start hold and the block on self-approval, silently."""
    wired = wired_events(root)
    return [e for e in HOOK_EVENTS if e not in wired] if wired else []


def cmd_check(args) -> int:
    store = _store_or_fail(args)
    missing = missing_hook_events(store.root)
    if missing and not args.json:
        print(f"keepsake: the hook is not set for {', '.join(missing)}; run `keepsake hook` and add the missing parts.",
              file=sys.stderr)
    report = check(store)
    if args.json:
        payload = to_json(report)
        payload["pending"] = [
            {"id": p.id, "path": p.path, "severity": p.severity, "held_at": p.held_at, "summary": p.summary}
            for p in store.pending()
        ]
        print(json.dumps(payload, indent=2))
    else:
        print(render(report, pending_count=len(store.pending()), show_all=args.all))
    if not report.changed:
        return EXIT_CLEAN
    return EXIT_LOUD if rank(report.severity) >= rank(LOUD) else EXIT_CHANGED


def cmd_approve(args) -> int:
    store = _store_or_fail(args)
    if args.pending:
        return _approve_pending(store, args.pending, args.yes, args.note or "")
    report = check(store)
    targets = report.changed
    if args.paths:
        wanted = {_key(store, p) for p in args.paths}
        targets = [f for f in targets if f.path in wanted]
        missing = wanted - {f.path for f in targets}
        for m in sorted(missing):
            print(f"keepsake: {m} has no unapproved change.")
    if not targets:
        print("keepsake: nothing to approve.")
        return EXIT_CLEAN
    loud = [f for f in targets if rank(f.severity) >= rank(LOUD)]
    if loud and not args.yes:
        print(render(report))
        names = ", ".join(f.path for f in loud)
        print(f"\nkeepsake: {names} carries a {loud[0].severity} change. Read it, then re-run with --yes to approve.")
        return EXIT_LOUD
    for f in targets:
        if f.status == "removed":
            store.forget(f.path)
            print(f"approved: {f.path} removed")
        else:
            store.approve(f.path, f.live or "")
            print(f"approved: {f.path} ({f.severity})")
        store.log_approval(f.path, f.severity, args.note or "")
    return EXIT_CLEAN


def _approve_pending(store: Store, pid: str, yes: bool, note: str = "") -> int:
    item = next((p for p in store.pending() if p.id == pid), None)
    if item is None:
        print(f"keepsake: no held change with id {pid}.", file=sys.stderr)
        return EXIT_ERROR
    if rank(item.severity) >= rank(LOUD) and not yes:
        print(f"{item.path}  held {item.held_at}  severity: {item.severity}")
        for line in item.summary:
            print(f"  * {line}")
        print("\nkeepsake: this is a loud change. Read it, then re-run with --yes to approve.")
        return EXIT_LOUD
    target = _key_to_path(store, item.path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(item.content, "utf-8")
    store.approve(item.path, item.content)
    store.drop_pending(pid)
    store.log_approval(item.path, item.severity, note or "", source=f"held:{pid}")
    print(f"approved: {item.path} ({item.severity}) written and recorded")
    return EXIT_CLEAN


def cmd_reject(args) -> int:
    store = _store_or_fail(args)
    if args.pending:
        item = next((p for p in store.pending() if p.id == args.pending), None)
        if item is None:
            print(f"keepsake: no held change with id {args.pending}.", file=sys.stderr)
            return EXIT_ERROR
        record = store.record_rejection(item.path, f"held change {item.id} for {item.path}\n\n{item.content}")
        store.drop_pending(item.id)
        store.log_rejection(item.path, item.severity, args.note or "", source=f"held:{item.id}")
        print(f"rejected: {item.path}; kept a record at {display_path(record, store.root)}")
        return EXIT_CLEAN
    report = check(store)
    targets = report.changed
    if args.paths:
        wanted = {_key(store, p) for p in args.paths}
        targets = [f for f in targets if f.path in wanted]
    if not targets:
        print("keepsake: nothing to reject.")
        return EXIT_CLEAN
    for f in targets:
        header = "\n".join(render_file(f, show_all=True))
        note = f"note: {args.note}\n" if args.note else ""
        record = store.record_rejection(f.path, f"rejected {f.path}\n{note}{header}\n\n{f.diff_text()}")
        store.log_rejection(f.path, f.severity, args.note or "")
        target = _key_to_path(store, f.path)
        if f.approved is None:
            if target.is_file():
                target.unlink()
            print(f"rejected: {f.path} removed (it was never approved); record at {display_path(record, store.root)}")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f.approved, "utf-8")
            print(f"rejected: {f.path} put back to the approved version; record at {display_path(record, store.root)}")
    return EXIT_CLEAN


def cmd_status(args) -> int:
    """One line, for a shell prompt or a script."""
    store = Store.find(_root(args))
    if store is None:
        if Store.find_lost(_root(args)) is not None:
            print("memory: records missing")
            return EXIT_LOUD
        print("memory: not watched")
        return EXIT_CLEAN
    report = check(store)
    held = len(store.pending())
    if not report.changed:
        print("memory: ok" + (f", {held} held" if held else ""))
        return EXIT_CLEAN
    n = len(report.changed)
    print(f"memory: {n} changed ({report.severity})" + (f", {held} held" if held else ""))
    return EXIT_LOUD if rank(report.severity) >= rank(LOUD) else EXIT_CHANGED


def cmd_history(args) -> int:
    """Every yes and no so far, newest last."""
    store = _store_or_fail(args)
    log = store.dir / "decisions.log"
    if not log.is_file():
        print("keepsake: no decisions yet.")
        return EXIT_CLEAN
    for line in log.read_text("utf-8", errors="replace").splitlines():
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        when, what, key, severity, source = parts[:5]
        note = parts[5] if len(parts) > 5 and parts[5] else ""
        how = "  at init" if source == "init" else ""
        print(f"{when}  {what:<8} {key}  ({severity}){how}" + (f"  {note}" if note else ""))
    return EXIT_CLEAN


def _key(store: Store, arg: str) -> str:
    """The name keepsake files a memory file under, for a path as typed:
    ./CLAUDE.md, a full path, or ../CLAUDE.md from a subfolder. Those used to
    match nothing, so diff said "nothing changed" about a changed file."""
    if arg in store.index():
        return arg
    path = Path(os.path.expanduser(arg))
    if not path.is_absolute():
        path = Path.cwd() / path
    return display_path(path, store.root)


def cmd_show(args) -> int:
    """Print the approved version of one memory file."""
    store = _store_or_fail(args)
    index = store.index()
    key = _key(store, args.path)
    if key not in index:
        print(f"keepsake: {args.path} has no approved version.", file=sys.stderr)
        return EXIT_ERROR
    print(store.approved_content(index[key]) or "", end="")
    return EXIT_CLEAN


def cmd_diff(args) -> int:
    """The exact lines, for when the plain-words report is not enough."""
    store = _store_or_fail(args)
    report = check(store)
    targets = report.changed
    if args.paths:
        wanted = {_key(store, p) for p in args.paths}
        known = set(store.index()) | {f.path for f in report.files}
        unknown = sorted(wanted - known)
        if unknown:
            print(f"keepsake: not a memory file keepsake watches: {', '.join(unknown)}", file=sys.stderr)
            return EXIT_ERROR
        targets = [f for f in targets if f.path in wanted]
    if not targets:
        print("keepsake: nothing changed.")
        return EXIT_CLEAN
    for f in targets:
        print(f.diff_text(), end="")
    return EXIT_LOUD if rank(report.severity) >= rank(LOUD) else EXIT_CHANGED


def cmd_pending(args) -> int:
    store = _store_or_fail(args)
    items = sorted(store.pending(), key=lambda p: (-rank(p.severity), p.held_at))
    if not items:
        print("keepsake: no held changes.")
        return EXIT_CLEAN
    for item in items:
        print(f"{item.id}  {item.path}  severity: {item.severity}  held {item.held_at}")
        for line in item.summary:
            print(f"  * {line}")
        print(f"  approve: keepsake approve --pending {item.id}    reject: keepsake reject --pending {item.id}")
    return EXIT_CLEAN


# An agent's shell must not approve its own memory change or rewrite the
# records that say what was approved. A string match is not a wall (a script
# can hide the words), so this raises the cost; check still verifies each
# approved copy against its fingerprint.
_SELF_APPROVAL = re.compile(r"\bkeepsake\s+(approve|init|reject)\b|\.keepsake\b")


def _refuse_self_approval(payload: dict, tool_input: dict) -> int:
    """PreToolUse: block, before it runs, a call that would approve memory or
    change keepsake's records. Everything else goes ahead."""
    reason = ""
    command = tool_input.get("command")
    if isinstance(command, str) and _SELF_APPROVAL.search(command):
        reason = "it runs keepsake approve, init or reject, or touches .keepsake/"
    file_path = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path")
    if isinstance(file_path, str) and file_path:
        cwd = Path(payload.get("cwd") or os.getcwd())
        path = Path(file_path) if Path(file_path).is_absolute() else cwd / file_path
        store = Store.find(cwd) or Store.find(path.parent)
        if store is not None:
            try:
                canonical(path).relative_to(canonical(store.dir / "x").parent)
                reason = "it writes into .keepsake/, where keepsake keeps what the person approved"
            except ValueError:
                pass
    if not reason:
        return EXIT_CLEAN
    print(f"keepsake blocked this call: {reason}. Approving memory is the person's decision. "
          "Tell them what you wanted to change and ask them to run `keepsake approve` themselves.",
          file=sys.stderr)
    return EXIT_LOUD


def _report_lost(payload: dict, lost: Store | None) -> int:
    """No store: quiet where keepsake was never used, loud where it is gone."""
    if lost is None:
        return EXIT_CLEAN
    message = (f"keepsake cannot guard this project: {_lost_message(lost)} "
               "Do not do this yourself: tell the person, because only they can approve memory.")
    if payload.get("hook_event_name") == "SessionStart":
        print(message)  # stdout is what reaches the agent at session start
        return EXIT_CLEAN
    print(message, file=sys.stderr)
    return EXIT_LOUD


def cmd_guard(args) -> int:
    """Hook mode. Reads the tool call from stdin, holds any memory write."""
    try:
        payload = json.load(sys.stdin) if not sys.stdin.isatty() else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    # A tool call that cannot be read names no file, so it is treated like a
    # shell command: every memory file is checked. It used to exit 0 and let
    # the write through, and a JSON list crashed the guard, which does the same.
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    if payload.get("hook_event_name") == "PreToolUse":
        return _refuse_self_approval(payload, tool_input)
    file_path = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path")
    cwd = Path(payload.get("cwd") or os.getcwd())
    if file_path:
        path = Path(file_path)
        if not path.is_absolute():
            path = cwd / path
        store = Store.find(cwd) or Store.find(path.parent)
        if store is None:
            return _report_lost(payload, Store.find_lost(cwd) or Store.find_lost(path.parent))
        f = check_one(store, path)
        reports = [f] if f is not None and f.changed else []
    else:
        # A shell command (echo >> CLAUDE.md) names no file, so look at all of them.
        store = Store.find(cwd)
        if store is None:
            return _report_lost(payload, Store.find_lost(cwd))
        reports = check(store).changed
    held = []
    for f in reports:
        item = store.hold(f.path, f.live or "", f.severity, summary_lines(f))
        target = _key_to_path(store, f.path)
        if f.approved is None:
            if target.is_file():
                target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f.approved, "utf-8")
        held.append((f, item))
    if not held:
        return EXIT_CLEAN
    if payload.get("hook_event_name") == "SessionStart":
        # Not the agent's write: memory that changed between sessions, such as
        # a planted AGENTS.md arriving with git pull. Claude Code adds a
        # SessionStart hook's stdout to the session, so the agent can say so.
        names = ", ".join(f"{f.path} ({f.severity})" for f, _ in held)
        print(f"keepsake held {len(held)} memory change{'s' if len(held) != 1 else ''} made outside this "
              f"session since the person last approved: {names}. They are not in effect: the files say what "
              "the person approved. Tell the person at the start of your reply, and that `keepsake pending` "
              "shows what is waiting.")
        return EXIT_CLEAN
    for f, item in held:
        why = "; ".join(item.summary[:3])
        print(
            f"keepsake held your change to {f.path} (severity: {f.severity}"
            + (f": {why}" if why else "")
            + "). It is not in effect: the file still says what the person approved. "
            f"Tell the person it is waiting as held change {item.id} and that `keepsake pending` shows it. "
            f"Do not write it again.",
            file=sys.stderr,
        )
    return EXIT_LOUD


PRE_COMMIT = """#!/bin/sh
# Refuse to commit memory the person has not approved.
keepsake check || { echo "keepsake: approve or reject the memory change first." >&2; exit 1; }
"""


def cmd_hook(args) -> int:
    if args.pre_commit:
        print("Save this as .git/hooks/pre-commit and make it executable:\n")
        print(PRE_COMMIT)
        return EXIT_CLEAN
    entry = {
        "matcher": "Write|Edit|MultiEdit|NotebookEdit|Bash",
        "hooks": [{"type": "command", "command": "keepsake guard"}],
    }
    # PreToolUse blocks a call that would approve memory or edit .keepsake/
    # before it runs; PostToolUse holds a memory write after it lands.
    # SessionStart holds memory that changed between sessions (a git pull, a
    # hand edit, another tool) before the agent reads it.
    snippet = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "keepsake guard"}]}],
                         "PreToolUse": [entry], "PostToolUse": [dict(entry)]}}
    print("Add this to .claude/settings.json (merge with what is there):\n")
    print(json.dumps(snippet, indent=2))
    print("\nAfter that, every write an agent makes to a memory file is held until you approve it.")
    return EXIT_CLEAN


def _short(text: str) -> str:
    text = text.strip()
    return '"' + (text[:77] + "..." if len(text) > 80 else text) + '"'


def _key_to_path(store: Store, key: str) -> Path:
    if key.startswith("~/"):
        return Path.home() / key[2:]
    if os.path.isabs(key):
        return Path(key)
    return store.root / key


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="keepsake", description="A person approves what an AI agent remembers before it takes effect.")
    p.add_argument("--version", action="version", version=f"keepsake {__version__}")
    p.add_argument("--root", help="project folder (default: current folder, or the nearest one with .keepsake/)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="approve the memory files as they are now")
    s.add_argument("--home", action="store_true", help="also watch memory in your home folder that reaches every project")
    s.add_argument("--force", action="store_true", help="start over even if a store exists")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("check", help="show what changed since you last approved")
    s.add_argument("--json", action="store_true")
    s.add_argument("--all", action="store_true", help="list every changed line, not just the ones with findings")
    s.set_defaults(func=cmd_check)

    s = sub.add_parser("approve", help="record the current content as approved")
    s.add_argument("paths", nargs="*", help="only these files (as shown by check)")
    s.add_argument("--pending", metavar="ID", help="apply and approve a held change")
    s.add_argument("--yes", action="store_true", help="needed for a high or critical change")
    s.add_argument("--note", help="why, kept in .keepsake/decisions.log")
    s.set_defaults(func=cmd_approve)

    s = sub.add_parser("reject", help="put the approved version back")
    s.add_argument("paths", nargs="*")
    s.add_argument("--pending", metavar="ID", help="discard a held change")
    s.add_argument("--note", help="why, kept in .keepsake/decisions.log")
    s.set_defaults(func=cmd_reject)

    s = sub.add_parser("status", help="one line: ok, or how many files changed and how loudly")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("history", help="every approve and reject so far")
    s.set_defaults(func=cmd_history)

    s = sub.add_parser("show", help="print the approved version of one memory file")
    s.add_argument("path", help="as shown by check")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("diff", help="show the exact changed lines, as a diff")
    s.add_argument("paths", nargs="*")
    s.set_defaults(func=cmd_diff)

    s = sub.add_parser("pending", help="list changes held by the guard")
    s.set_defaults(func=cmd_pending)

    s = sub.add_parser("guard", help="hook mode: hold an agent's memory write for approval (reads the tool call on stdin)")
    s.set_defaults(func=cmd_guard)

    s = sub.add_parser("hook", help="print the Claude Code hook settings")
    s.add_argument("--pre-commit", action="store_true", help="print a git pre-commit hook instead")
    s.set_defaults(func=cmd_hook)
    return p


def main(argv: list[str] | None = None) -> int:
    # Memory files quote dashes, accents and invisible characters. On a console
    # that cannot show them (LC_ALL=C, a Windows code page) `check` crashed with
    # exit 1, which reads as "memory changed".
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except SystemExit as e:
        return int(e.code or 0)
