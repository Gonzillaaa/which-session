"""Read native transcripts once, keeping only the evidence needed for this request."""
from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

from transcript_gemini import agy_events, gemini_cwd, gemini_events, load_gemini_chat

TITLES = {"custom-title": ("customTitle", 3), "ai-title": ("aiTitle", 2), "summary": ("summary", 1)}
WRAPPER = re.compile(
    r"^<(system-reminder|command-(name|message|args)|local-command-[a-z]+|"
    r"user-prompt-submit-hook|task-notification|bash-(input|stdout|stderr)|environment_context|"
    r"INSTRUCTIONS|external_codex_apps|user_instructions|turn_aborted|permissions instructions|skill)\b"
    r"|^Base directory for this skill:|^# AGENTS\.md instructions"
)
CALLS = {"function_call", "custom_tool_call", "local_shell_call"}
RESULTS = {"function_call_output", "custom_tool_call_output", "local_shell_call_output"}


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return when.timestamp() if when.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def visible_text(value, kinds):
    if isinstance(value, str):
        return value.strip()
    if not isinstance(value, list):
        return ""
    return " ".join(block["text"] for block in value if isinstance(block, dict)
                    and block.get("type") in kinds and isinstance(block.get("text"), str)).strip()


def excerpt(text, pattern, context):
    line = " ".join(text.split())
    match = pattern.search(line)
    if match is None:
        return None
    start = max(0, match.start() - context)
    end = min(len(line), match.end() + context)
    return ("…" if start else "") + line[start:end] + ("…" if end < len(line) else "")


@dataclass(frozen=True)
class Outcome:
    failed: bool | None
    exit_code: int | None = None

    def describe(self):
        if self.failed is None:
            return "result recorded (outcome unknown)"
        result = "error recorded" if self.failed else "successful result recorded"
        if self.exit_code is not None:
            return f"{result} (exit code {self.exit_code})"
        return result


@dataclass
class Action:
    name: str
    targets: tuple
    outcome: Outcome | None = None


def action(name, args):
    # Only expose structured file targets. Bodies, shell commands and arbitrary
    # tool arguments can contain credentials or content unrelated to recovery.
    targets = []
    tool = name.rsplit(".", 1)[-1].lower()
    if isinstance(args, str) and tool != "apply_patch":
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    if tool == "apply_patch":
        patch = args.get("patch", args.get("input", "")) if isinstance(args, dict) else args
        if isinstance(patch, str):
            targets = re.findall(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): ([^\r\n]+)", patch, re.MULTILINE)
    elif isinstance(args, dict) and tool in {
        "write", "edit", "multiedit", "notebookedit", "read",
        "write_file", "edit_file", "read_file", "replace",
    }:
        path = args.get("file_path") or args.get("notebook_path") or args.get("Path") or args.get("path")
        if isinstance(path, str):
            targets = [path]
    return Action(name, tuple(dict.fromkeys(targets)))


@dataclass
class Transcript:
    cwd: str = ""
    branch: str = ""
    title: str = ""
    title_rank: int = 0
    background: bool = False
    parent_id: str = ""
    model: str = ""
    session_id: str = ""
    first_user: str = ""
    last_user: str = ""
    active: float | None = None
    match_time: float | None = None
    match: str = ""
    match_role: str = ""
    malformed: int = 0
    turns: deque = field(default_factory=deque)
    pending: dict = field(default_factory=dict)
    last_action: Action | None = None
    _pending_calls: deque = field(default_factory=deque, repr=False)


def codex_outcome(data):
    code = data.get("exit_code")
    if type(code) is int:  # A JSON boolean is not an exit code.
        return Outcome(code != 0, code)
    success = data.get("success")
    if isinstance(success, bool):
        return Outcome(not success)
    status = data.get("status")
    if status in ("failed", "declined"):
        return Outcome(True)
    if status == "completed":
        return Outcome(False)
    return Outcome(None)


def events(rec, agent, log):
    """Yield (event kind, text/tool name, call id, input/result) in transcript order."""
    kind = rec.get("type")
    if agent == "agy":
        yield from agy_events(rec, log, outcome_cls=Outcome, wrapper_re=WRAPPER, visible_text_fn=visible_text)
        return
    if agent == "gemini":
        yield from gemini_events(rec, log, outcome_cls=Outcome, wrapper_re=WRAPPER, visible_text_fn=visible_text)
        return
    if agent == "claude":
        if rec.get("isSidechain"):
            return
        log.cwd = log.cwd or rec.get("cwd") or ""
        log.branch = rec.get("gitBranch") or log.branch
        key, rank = TITLES.get(kind, (None, 0))
        if key and rec.get(key) and rank >= log.title_rank:
            log.title = rec[key]
            log.title_rank = rank
        if kind not in {"user", "assistant"} or rec.get("isMeta"):
            return
        msg = rec.get("message")
        if not isinstance(msg, dict):
            return
        model = msg.get("model")
        if isinstance(model, str) and model.strip() and model.strip() != "<synthetic>":
            log.model = model.strip()
        content = msg.get("content")
        text = visible_text(content, {"text"})
        if text and (kind != "user" or not WRAPPER.match(text)):
            yield kind, text, None, None
        for block in content if isinstance(content, list) else ():
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                yield "call", block.get("name") or "tool", block.get("id"), block.get("input")
            elif block.get("type") == "tool_result":
                yield "result", "", block.get("tool_use_id"), Outcome(block.get("is_error") is True)
        return
    data = rec.get("payload")
    if not isinstance(data, dict):
        return
    if kind == "event_msg" and data.get("type") in ("exec_command_end", "patch_apply_end"):
        yield "result", "", data.get("call_id"), codex_outcome(data)
    if kind != "response_item":
        return
    item, role = data.get("type"), data.get("role")
    if item == "message" and role in {"user", "assistant"}:
        text = visible_text(data.get("content"), {"input_text", "output_text", "text"})
        if text and (role != "user" or not WRAPPER.match(text)):
            yield role, text, None, None
    elif item in CALLS:
        yield "call", data.get("name") or item, data.get("call_id") or data.get("id"), data.get("arguments", data.get("input"))
    elif item in RESULTS:
        yield "result", "", data.get("call_id") or data.get("id"), Outcome(None)


def codex_session_id(path):
    """Codex rollout filenames end with the UUID of the thread that owns the file."""
    return path.stem[-36:]


def apply_codex_header(log, header):
    log.cwd = header.get("cwd") or log.cwd
    log.title = header.get("thread_name") or log.title
    git = header.get("git")
    if isinstance(git, dict):
        log.branch = git.get("branch") or log.branch
    source = header.get("source")
    worker_source = source.get("subagent") if isinstance(source, dict) else None
    log.background = log.background or header.get("thread_source") not in (None, "user") or worker_source is not None
    parent = header.get("parent_thread_id") or header.get("forked_from_id")
    if not parent and isinstance(worker_source, dict):
        spawn = worker_source.get("thread_spawn")
        if isinstance(spawn, dict):
            parent = spawn.get("parent_thread_id")
    if isinstance(parent, str):
        log.parent_id = parent


def _apply_event(log, state, stamp, kind, text, key, args, *, pattern, cutoff, context, inspect, undated):
    when = timestamp(stamp)
    if when is not None and (log.active is None or when > log.active):
        log.active = when
    if kind in {"user", "assistant"}:
        if kind == "user":
            log.first_user = log.first_user or text
            log.last_user = text
        if inspect:
            log.turns.append((kind, text))
        eligible = (undated and when is None) or (when is not None and cutoff is not None and when >= cutoff)
        if pattern is not None and eligible and (
                log.match_time is None or (when is not None and when >= log.match_time)):
            hit = excerpt(text, pattern, context)
            if hit:
                log.match_time, log.match_role, log.match = when, kind, hit
    elif inspect and kind == "call":
        log.last_action = action(text, args)
        last_call_id = key if isinstance(key, str) else None
        state["last_call_id"] = last_call_id
        if last_call_id and last_call_id not in state["outcomes"]:
            log.pending[last_call_id] = log.last_action
    elif inspect and kind == "result" and isinstance(key, str):
        # Codex can record output and a separate structured completion
        # in either order. A generic output never erases a known outcome.
        previous = state["outcomes"].get(key)
        if (previous is None or previous.failed is None
                or (previous.exit_code is None and args.exit_code is not None)):
            state["outcomes"][key] = args
        log.pending.pop(key, None)


def scan(path, agent, *, pattern=None, cutoff=None, context=0, turns=0, undated=False, project_map=None):
    log = Transcript(turns=deque(maxlen=turns))
    inspect = turns > 0
    state = {"outcomes": {}, "last_call_id": None}
    if agent == "gemini":
        loaded = load_gemini_chat(path, log, project_map=project_map, outcome_cls=Outcome,
                                  wrapper_re=WRAPPER, visible_text_fn=visible_text)
        if loaded is not None:
            for stamp, kind, text, key, args in loaded:
                _apply_event(log, state, stamp, kind, text, key, args,
                             pattern=pattern, cutoff=cutoff, context=context, inspect=inspect, undated=undated)
            if log.last_action:
                log.last_action.outcome = state["outcomes"].get(state["last_call_id"])
            log.title = log.title or log.first_user or "(no text yet)"
            return log
        log.cwd = gemini_cwd(path, {}, project_map or {})
    owner_id = codex_session_id(path) if agent == "codex" else None
    found_owner = False
    unnamed_header = None
    with path.open("rb") as stream:
        for raw in stream:
            try:
                rec = json.loads(raw)
            except (ValueError, UnicodeError):
                log.malformed += 1
                continue
            if not isinstance(rec, dict):
                log.malformed += 1
                continue
            if owner_id and rec.get("type") == "session_meta":
                header = rec.get("payload")
                if isinstance(header, dict):
                    record_id = header.get("id") or header.get("session_id")
                    # Forks can include an entire copy of the parent's header.
                    if record_id == owner_id:
                        apply_codex_header(log, header)
                        found_owner = True
                        unnamed_header = None
                    elif not record_id and not found_owner and unnamed_header is None:
                        unnamed_header = header
                continue
            stamp = rec.get("timestamp") or rec.get("created_at")
            for kind, text, key, args in events(rec, agent, log):
                _apply_event(log, state, stamp, kind, text, key, args,
                             pattern=pattern, cutoff=cutoff, context=context, inspect=inspect, undated=undated)
    if unnamed_header is not None:
        apply_codex_header(log, unnamed_header)
    if log.last_action:
        log.last_action.outcome = state["outcomes"].get(state["last_call_id"])
    log.title = log.title or log.first_user or "(no text yet)"
    return log
