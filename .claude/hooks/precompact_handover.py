#!/usr/bin/env python3
"""PreCompact hook: save a handover note before /compact, once per session.

Claude Code sends a JSON object on stdin with session_id, transcript_path,
cwd and trigger ("manual" or "auto"). If no handover note exists yet for this
session, write one to .claude/handover/ so the next context window can pick up
where this one left off. If a note for this session already exists, do nothing.

Uses only the Python standard library. Never prints secrets: email addresses
are masked before anything is written.
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

MAX_MESSAGES = 30          # most recent user/assistant text messages kept
MAX_CHARS_EACH = 600       # characters kept per message
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def project_dir(payload):
    return Path(os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or os.getcwd())


def already_saved(handover_dir, session_id):
    """True if any handover note already names this session."""
    if not handover_dir.is_dir():
        return False
    marker = f"session_id: {session_id}"
    for note in handover_dir.glob("HANDOVER_*.md"):
        try:
            if marker in note.read_text(encoding="utf-8", errors="replace"):
                return True
        except OSError:
            continue
    return False


def message_text(entry):
    """Pull plain text out of one transcript line, skipping tool calls and results."""
    msg = entry.get("message") or {}
    role = msg.get("role") or entry.get("type")
    if role not in ("user", "assistant"):
        return None, None
    content = msg.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        text = "\n".join(p for p in parts if p)
    else:
        text = ""
    text = " ".join(text.split())
    if not text:
        return None, None
    return role, text


def recent_messages(transcript_path):
    """Return the last MAX_MESSAGES user/assistant text messages from the transcript."""
    if not transcript_path or not Path(transcript_path).is_file():
        return []
    found = []
    with open(transcript_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            role, text = message_text(entry)
            if role:
                found.append((role, text))
    return found[-MAX_MESSAGES:]


def git_summary(cwd):
    def run(args):
        try:
            out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=15)
            return out.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    status = run(["status", "--short"]) or "(clean or not a git repo)"
    log = run(["log", "--oneline", "-5"]) or "(no commits found)"
    branch = run(["rev-parse", "--abbrev-ref", "HEAD"]) or "(unknown)"
    return branch, status, log


def mask(text):
    return EMAIL_RE.sub("[email removed]", text)


def build_note(payload, cwd):
    session_id = payload.get("session_id", "unknown")
    now = datetime.now()
    branch, status, log = git_summary(cwd)
    msgs = recent_messages(payload.get("transcript_path"))

    lines = [
        "# Handover (saved automatically before /compact)",
        "",
        f"session_id: {session_id}",
        f"saved_at: {now.strftime('%Y-%m-%d %H:%M:%S')}",
        f"trigger: {payload.get('trigger', 'unknown')}",
        f"transcript: {payload.get('transcript_path', 'unknown')}",
        "",
        "## Where things stand (from git)",
        f"- Branch: {branch}",
        "- Changed files:",
        "```",
        mask(status),
        "```",
        "- Last 5 commits:",
        "```",
        mask(log),
        "```",
        "",
        "## Recent conversation (last messages, shortened)",
        "",
    ]
    if not msgs:
        lines.append("(no transcript found)")
    for role, text in msgs:
        short = text if len(text) <= MAX_CHARS_EACH else text[:MAX_CHARS_EACH] + "..."
        label = "User" if role == "user" else "Claude"
        lines.append(f"- **{label}:** {mask(short)}")
    lines += [
        "",
        "## Rules to keep",
        "- Read CLAUDE.md and the memory index first.",
        "- Plain, simple English for the user.",
        "",
    ]
    return session_id, now, "\n".join(lines)


def main():
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0  # nothing usable on stdin; never block compaction

    root = project_dir(payload)
    handover_dir = root / ".claude" / "handover"
    session_id = payload.get("session_id")
    if not session_id:
        return 0
    if already_saved(handover_dir, session_id):
        return 0

    session_id, now, note = build_note(payload, root)
    handover_dir.mkdir(parents=True, exist_ok=True)
    name = f"HANDOVER_{now.strftime('%Y%m%d_%H%M%S')}_{session_id[:8]}.md"
    (handover_dir / name).write_text(note, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
