"""edit-guard: a PreToolUse hook that blocks stale concurrent edits."""

import argparse
import json
import os
import shutil
import sys
import tempfile
import math

from . import __version__

from . import guard
from . import inject


def _hook_input():
    """Read the hook's stdin JSON defensively."""
    try:
        raw = sys.stdin.read()
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _tool_path(tool_name, tool_input, cwd=None):
    if not isinstance(tool_input, dict):
        return None
    for key in ("file_path", "notebook_path", "path", "file", "filename"):
        v = tool_input.get(key)
        if isinstance(v, str) and v:
            v = os.path.expanduser(v)
            if not os.path.isabs(v) and isinstance(cwd, str) and cwd:
                v = os.path.join(cwd, v)
            return os.path.realpath(v)
    return None


def cmd_hook(args):
    """Entry point for the PreToolUse/PostToolUse hooks.

    Exits 0 (allow) or 2 (block). PostToolUse (--post-write) only records
    the post-write digest and never blocks.
    """
    try:
        data = _hook_input()
        tool = data.get("tool_name", "")
        session = str(data.get("session_id") or data.get("transcript_path") or "unknown")
        if tool not in guard.WATCHED:
            return 0
        path = _tool_path(tool, data.get("tool_input"), data.get("cwd"))
        if not path:
            return 0

        if getattr(args, "post_write", False):
            # PostToolUse: the write has landed; record the new digest so
            # this session's next PreToolUse check sees its own change.
            if tool in guard.WRITE_TOOLS:
                guard.record(session, tool, path, guard.digest_of(path))
            return 0

        if tool in guard.READ_TOOLS or args.observe:
            # Observe-only: record what this session saw, never block.
            guard.record(session, tool, path, guard.digest_of(path))
            return 0

        allowed, reason = guard.check(session, path)
        if not allowed:
            sys.stderr.write(reason + "\n")
            return 2
        guard.record(session, tool, path, guard.digest_of(path))
        return 0
    except Exception:
        return 0  # fail open, always


def _settings_path():
    return os.path.join(os.path.expanduser("~"), ".claude", "settings.json")


HOOK_SNIPPET = {
    "matcher": "Edit|Write|MultiEdit|NotebookEdit",
    "hooks": [{"type": "command", "command": "edit-guard hook"}],
}
POST_SNIPPET = {
    "matcher": "Edit|Write|MultiEdit|NotebookEdit",
    "hooks": [{"type": "command", "command": "edit-guard hook --post-write"}],
}
READ_SNIPPET = {
    "matcher": "Read",
    "hooks": [{"type": "command", "command": "edit-guard hook --observe"}],
}
ALL_SNIPPETS = (
    ("PreToolUse", HOOK_SNIPPET),
    ("PostToolUse", POST_SNIPPET),
    ("PreToolUse", READ_SNIPPET),
)


INJECT_SNIPPET = {
    "hooks": [{"type": "command", "command": "edit-guard inject --session-start"}],
}


def cmd_install(args):
    """Merge hooks into settings, preserving invalid files and backups."""
    sp = _settings_path()
    exists = os.path.exists(sp)
    settings = {}
    if exists:
        try:
            with open(sp, "r", encoding="utf-8-sig") as fh:
                settings = json.load(fh)
        except Exception as e:
            print("Could not parse %s: %s" % (sp, e), file=sys.stderr)
            return 1
    if not isinstance(settings, dict):
        print("Invalid settings: root must be an object", file=sys.stderr)
        return 1
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        print("Invalid settings: hooks must be an object", file=sys.stderr)
        return 1
    snippets = list(ALL_SNIPPETS)
    if getattr(args, "with_inject", False):
        snippets.append(("SessionStart", INJECT_SNIPPET))
    for hook_type in ("PreToolUse", "PostToolUse", "SessionStart"):
        if hook_type in hooks and not isinstance(hooks[hook_type], list):
            print("Invalid settings: %s must be a list" % hook_type, file=sys.stderr)
            return 1

    def present(entries, snippet):
        target = snippet["hooks"][0]["command"]
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("matcher", "") != snippet.get("matcher", ""):
                continue
            commands = entry.get("hooks")
            if not isinstance(commands, list):
                continue
            for hook in commands:
                if isinstance(hook, dict) and hook.get("command") == target:
                    return True
        return False

    settings["hooks"] = hooks
    added = 0
    for hook_type, snippet in snippets:
        entries = hooks.setdefault(hook_type, [])
        if not present(entries, snippet):
            entries.append(snippet)
            added += 1
    temp = None
    try:
        os.makedirs(os.path.dirname(sp), exist_ok=True)
        if exists:
            bak = sp + ".bak"
            suffix = 0
            while True:
                candidate = bak if suffix == 0 else bak + ".%d" % suffix
                try:
                    fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    os.close(fd)
                    break
                except FileExistsError:
                    suffix += 1
            shutil.copy2(sp, candidate)
            print("Backed up %s -> %s" % (sp, candidate))
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=os.path.dirname(sp), delete=False) as fh:
            temp = fh.name
            json.dump(settings, fh, indent=2)
            fh.write("\n")
        if exists:
            os.chmod(temp, os.stat(sp).st_mode & 0o7777)
        os.replace(temp, sp)
    except OSError as e:
        print("Install failed: %s" % e, file=sys.stderr)
        return 1
    finally:
        if temp and os.path.exists(temp):
            os.unlink(temp)
    print("Installed edit-guard hooks into %s (%d added, %d already present)."
          % (sp, added, len(snippets) - added))
    print("Restart Claude Code for the hooks to take effect.")
    return 0


def cmd_inject(args):
    """Emit recorded decisions for a SessionStart hook (stdout).

    Never fails: empty output and exit 0 when there is nothing to inject.
    """
    try:
        out = inject.render(adr_dir=args.adr_dir,
                            decisions_file=args.decisions_file,
                            max_chars=args.max_chars)
    except Exception:
        out = ""
    if out:
        sys.stdout.write(out + "\n")
    return 0


def cmd_log(args):
    if args.limit <= 0:
        return 0
    import datetime

    def timestamp(entry):
        try:
            value = float(entry.get("ts", 0))
            if not math.isfinite(value):
                return 0.0
            datetime.datetime.fromtimestamp(value)
            return value
        except (TypeError, ValueError, OverflowError, OSError):
            return 0.0

    entries = guard._read_log()
    entries.sort(key=timestamp)
    for e in entries[-args.limit:]:
        ts = datetime.datetime.fromtimestamp(timestamp(e)).strftime("%m-%d %H:%M:%S")
        print("%s  %-12s %-10s %s" % (
            ts, str(e.get("session", ""))[:12],
            str(e.get("tool", "")), str(e.get("path", ""))))
    return 0


def positive_int(value):
    try:
        number = int(value)
        if number > 0:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("must be a positive integer")


def cmd_status(args):
    print("state dir: %s" % guard.state_dir())
    print("log:       %s (%d entries)" % (guard.log_path(), len(guard._read_log())))
    print("settings:  %s" % _settings_path())
    return 0


def build_parser():
    p = argparse.ArgumentParser(
        prog="edit-guard",
        description="Block stale concurrent edits across agent sessions.")
    p.add_argument("--version", action="version", version="%(prog)s " + __version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    ph = sub.add_parser("hook", help="Run as a Claude Code PreToolUse hook.")
    ph.add_argument("--observe", action="store_true",
                    help="Record only, never block (for Read).")
    ph.add_argument("--post-write", action="store_true",
                    help="PostToolUse mode: record the post-write digest, "
                         "never block.")
    ph.set_defaults(func=cmd_hook)

    pi = sub.add_parser("install", help="Install into ~/.claude/settings.json.")
    pi.add_argument("--with-inject", action="store_true", help="Also install the SessionStart inject hook.")
    pi.set_defaults(func=cmd_install)

    pl = sub.add_parser("log", help="Show recent guarded file events.")
    pl.add_argument("--limit", type=positive_int, default=20)
    pl.set_defaults(func=cmd_log)

    ps = sub.add_parser("status", help="Show state and config paths.")
    ps.set_defaults(func=cmd_status)

    pinj = sub.add_parser("inject",
                          help="Inject recorded decisions into session context.")
    pinj.add_argument("--session-start", action="store_true",
                      help="Emit the decision summary for a SessionStart hook "
                           "(this is the default behavior).")
    pinj.add_argument("--adr-dir", default=None, metavar="DIR",
                      help="Directory of ADR *.md files "
                           "(default: docs/adr, then adr).")
    pinj.add_argument("--decisions-file", default=None, metavar="FILE",
                      help="DECISIONS.md path (default: ./DECISIONS.md; "
                           "pass '' to disable).")
    pinj.add_argument("--max-chars", type=positive_int, default=inject.DEFAULT_MAX_CHARS,
                      help="Maximum output size (default: %(default)s).")
    pinj.set_defaults(func=cmd_inject)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
