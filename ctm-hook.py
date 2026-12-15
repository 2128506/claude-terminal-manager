#!/usr/bin/env python3
"""Claude Code hook for ctm (Claude Terminal Manager).

Registered for several Claude Code hook events. When Claude Code runs inside a
ctm pane (CTM_PANE is set), it records the pane's conversation id, working
directory and activity state in $XDG_STATE_HOME/ctm/panes/<pane>.json.
ctm watches that folder for status dots and reads it to resume conversations
after a restart.

The script never prints anything and always exits 0, so it can never block
or alter Claude Code's behaviour.
"""
import json
import os
import sys
import tempfile
import time

BLOCKING_NOTIFICATIONS = {
    "permission_prompt",
    "elicitation_dialog",
    "elicitation_url_dialog",
    "agent_needs_input",
}


def state_dir():
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "ctm", "panes")


def new_state(event, data, previous):
    """Return the pane state after this event, or None to keep the previous one."""
    if event == "SessionStart":
        # After a compaction the conversation goes on: an automatic one happens
        # mid-turn, and PostCompact ends a manual one.
        return None if data.get("source") == "compact" else "idle"
    if event in ("UserPromptSubmit", "PreToolUse", "PostToolUse"):
        return "working"
    # A manual /compact is work of its own, from PreCompact to PostCompact. An
    # automatic one leaves the state alone: mid-turn it is already working, and
    # an idle compaction (before the prompt cache expires) is followed by no
    # turn that would end it.
    if event in ("PreCompact", "PostCompact"):
        if data.get("trigger") != "manual":
            return None
        return "working" if event == "PreCompact" else "idle"
    if event == "PermissionRequest":
        return "blocked"
    if event == "Notification":
        ntype = data.get("notification_type") or ""
        if ntype in BLOCKING_NOTIFICATIONS:
            return "blocked"
        if ntype == "idle_prompt" and previous in ("working", "blocked"):
            return "idle"
        return None
    if event == "Stop":
        return "done"
    if event in ("Interrupt", "StopFailure"):
        return "idle"
    if event == "SessionEnd":
        return "ended"
    return None


def main():
    pane = os.environ.get("CTM_PANE")
    if not pane or "/" in pane or pane.startswith("."):
        return
    try:
        data = json.load(sys.stdin)
    except Exception:
        return
    if not isinstance(data, dict):
        return
    # Subagent / teammate events describe a different agent, not this pane.
    if data.get("agent_id"):
        return
    event = data.get("hook_event_name") or ""

    directory = state_dir()
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, pane + ".json")
    try:
        with open(path, encoding="utf-8") as f:
            record = json.load(f)
        if not isinstance(record, dict):
            record = {}
    except Exception:
        record = {}

    session_id = data.get("session_id")
    if session_id:
        if event == "SessionStart" or not record.get("session_id"):
            record["session_id"] = session_id
            record["transcript_path"] = data.get("transcript_path") or ""
            record["cwd"] = data.get("cwd") or record.get("cwd") or ""
        elif session_id != record.get("session_id") and event != "SessionEnd":
            # A new conversation in this pane without SessionStart reaching us.
            record["session_id"] = session_id
            record["transcript_path"] = data.get("transcript_path") or ""
            record["cwd"] = data.get("cwd") or record.get("cwd") or ""

    # "cwd" above is where the conversation started, and where ctm resumes it.
    # Claude Code's own folder can move later (EnterWorktree / ExitWorktree), so
    # the latest one is kept apart for display.
    if isinstance(data.get("cwd"), str) and data["cwd"] and \
            (not session_id or session_id == record.get("session_id")):
        record["current_cwd"] = data["cwd"]

    state = new_state(event, data, record.get("state"))
    if state:
        record["state"] = state
    record["event"] = event
    if event == "SessionStart" and data.get("source") != "compact":
        record["source"] = data.get("source") or ""
        record.pop("end_reason", None)
        # Optional in SessionStart (left out e.g. after /clear or a restore);
        # effort comes with the first tool use or Stop.
        if isinstance(data.get("model"), str) and data["model"]:
            record["model"] = data["model"]
            record["model_ts"] = time.time()
        else:
            record.pop("model", None)
            record.pop("model_ts", None)
        record.pop("effort", None)
    if event == "PostModelSwitch" and isinstance(data.get("to_model"), str) and data["to_model"]:
        record["model"] = data["to_model"]
        record["model_ts"] = time.time()
    effort = data.get("effort")
    if isinstance(effort, dict) and isinstance(effort.get("level"), str) and effort["level"]:
        record["effort"] = effort["level"]
    if event == "SessionEnd":
        record["end_reason"] = data.get("reason") or ""
    if state == "blocked":
        message = data.get("message")
        if not message and event == "PermissionRequest":
            message = "Permission needed for " + str(data.get("tool_name") or "a tool")
        record["message"] = str(message or "Waiting for your input")[:300]
    elif state:
        record.pop("message", None)
    record["ts"] = time.time()

    fd, tmp = tempfile.mkstemp(prefix="." + pane + ".", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(record, f)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
