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


# Background tasks that are done, as Claude Code reports them in background_tasks.
FINISHED_TASKS = {"completed", "failed", "killed", "stopped", "cancelled", "canceled", "error"}


def background_agents(data, exclude=None):
    """Background agents still running, from the background_tasks that Stop and
    SubagentStop carry: a list of {"id", "description", "agent_type"}, or None when
    the event has no such list. Background shells are left out: one can run for
    good (a dev server, tail -f), and Claude wakes up for them only when they end."""
    tasks = data.get("background_tasks")
    if not isinstance(tasks, list):
        return None
    agents = []
    for task in tasks:
        if not isinstance(task, dict) or task.get("id") == exclude:
            continue
        kind = str(task.get("type") or "")
        if kind == "shell" or not ("agent" in kind or task.get("agent_type")):
            continue
        if str(task.get("status") or "running") in FINISHED_TASKS:
            continue
        agents.append({"id": str(task.get("id") or ""),
                       "description": str(task.get("description") or "")[:200],
                       "agent_type": str(task.get("agent_type") or "")})
    return agents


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


def subagent_stopped(path, data):
    """A subagent's SubagentStop. While the pane waits for background agents, drop
    it from their list; when none is left, the pane is idle until Claude takes up
    their results (a UserPromptSubmit carrying the task notification)."""
    try:
        with open(path, encoding="utf-8") as f:
            record = json.load(f)
    except Exception:
        return None
    if not isinstance(record, dict) or record.get("state") != "waiting":
        return None
    agents = background_agents(data, exclude=data.get("agent_id"))
    if agents is None:
        agents = [a for a in record.get("background") or []
                  if isinstance(a, dict) and a.get("id") != data.get("agent_id")]
    if agents:
        record["background"] = agents
    else:
        record["state"] = "idle"
        record.pop("background", None)
    record["event"] = "SubagentStop"
    record["ts"] = time.time()
    return record


def write_record(directory, pane, path, record):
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
    event = data.get("hook_event_name") or ""
    directory = state_dir()
    path = os.path.join(directory, pane + ".json")
    # Subagent / teammate events describe a different agent, not this pane, except
    # that the end of one may end the pane's wait for background agents.
    if data.get("agent_id"):
        if event == "SubagentStop":
            record = subagent_stopped(path, data)
            if record:
                write_record(directory, pane, path, record)
        return

    os.makedirs(directory, exist_ok=True)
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
    # A turn that ends with background agents still running is not finished:
    # Claude takes it up again when they report back.
    if state in ("done", "idle"):
        agents = background_agents(data)
        if agents:
            state = "waiting"
            record["background"] = agents
    if state:
        record["state"] = state
        if state != "waiting":
            record.pop("background", None)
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
    write_record(directory, pane, path, record)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
