"""Discovery and parsing helpers for Gemini CLI and Antigravity (agy) transcripts."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

_GEMINI_CHAT_ID = re.compile(r"^session-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-([0-9a-fA-F-]+)$")
_AGY_TYPES = {"USER_INPUT", "PLANNER_RESPONSE", "GENERIC", "SYSTEM_MESSAGE"}


def gemini_session_id(path: Path) -> str:
    """Extract the session ID token from a Gemini chat filename without reading the file."""
    match = _GEMINI_CHAT_ID.match(path.stem)
    return match.group(1) if match else path.stem


def gemini_projects(gemini_base: Path) -> dict[str, str]:
    """Load optional ~/.gemini/projects.json mapping slugs and project hashes to cwds."""
    mapping: dict[str, str] = {}
    try:
        data = json.loads((gemini_base / "projects.json").read_text())
    except (OSError, ValueError):
        return mapping
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, dict):
        return mapping
    for cwd, slug in projects.items():
        if isinstance(cwd, str) and cwd:
            if isinstance(slug, str) and slug:
                mapping[slug] = cwd
            mapping[hashlib.sha256(cwd.encode()).hexdigest()] = cwd
    return mapping


def gemini_cwd(path: Path, data: dict, project_map: dict[str, str]) -> str:
    """Resolve the working directory for a Gemini CLI chat file."""
    cwd = data.get("cwd")
    if isinstance(cwd, str) and cwd:
        return cwd
    project_dir = path.parents[1] if len(path.parents) > 1 else None
    if project_dir is not None:
        try:
            root = (project_dir / ".project_root").read_text().strip()
            if root:
                return root
        except OSError:
            pass
    project_hash = data.get("projectHash")
    if isinstance(project_hash, str) and project_hash in project_map:
        return project_map[project_hash]
    if project_dir is not None and project_dir.name in project_map:
        return project_map[project_dir.name]
    return ""


def unwrap_agy_user(text: str) -> str:
    """Extract the user request body when Antigravity wraps it in <USER_REQUEST> tags."""
    start_tag, end_tag = "<USER_REQUEST>", "</USER_REQUEST>"
    if start_tag in text and end_tag in text:
        body = text.split(start_tag, 1)[1].split(end_tag, 1)[0]
        return body.strip()
    return text.strip()


def agy_outcome(rec: dict, outcome_cls):
    code = rec.get("exit_code")
    if type(code) is int:  # A JSON boolean is not an exit code.
        return outcome_cls(code != 0, code)
    status = rec.get("status")
    if "error" in rec or status in ("ERROR", "INVALID"):
        return outcome_cls(True)
    if status == "DONE":
        return outcome_cls(False)
    return outcome_cls(None)


def agy_events(rec: dict, log, *, outcome_cls, wrapper_re, visible_text_fn):
    """Yield (event kind, text/tool name, call id, input/result) for Antigravity JSONL records."""
    cwd = rec.get("cwd")
    if isinstance(cwd, str) and cwd and not log.cwd:
        log.cwd = cwd
    kind = rec.get("type")
    if kind == "USER_INPUT":
        content = rec.get("content")
        text = unwrap_agy_user(content) if isinstance(content, str) else visible_text_fn(content, {"text"})
        if text and not wrapper_re.match(text):
            yield "user", text, None, None
        return
    if kind == "PLANNER_RESPONSE":
        model = rec.get("model")
        if isinstance(model, str) and model.strip():
            log.model = model.strip()
        content = rec.get("content")
        text = content.strip() if isinstance(content, str) else visible_text_fn(content, {"text"})
        if text:
            yield "assistant", text, None, None
        step = rec.get("step_index")
        for idx, tc in enumerate(rec.get("tool_calls") or ()):
            if not isinstance(tc, dict):
                continue
            call_id = tc.get("id") if isinstance(tc.get("id"), str) else f"agy:{step}:{idx}:{len(log._pending_calls)}"
            log._pending_calls.append(call_id)
            yield "call", tc.get("name") or "tool", call_id, tc.get("args")
        return
    if kind == "GENERIC" and rec.get("source") == "MODEL" and log._pending_calls:
        # Antigravity records tool outputs as sequential GENERIC/MODEL steps without call IDs.
        yield "result", "", log._pending_calls.popleft(), agy_outcome(rec, outcome_cls)


def gemini_events(rec: dict, log, *, outcome_cls, wrapper_re, visible_text_fn):
    """Yield events for a Gemini CLI chat message or agy-formatted fallback record."""
    kind = rec.get("type")
    if kind in _AGY_TYPES:
        yield from agy_events(rec, log, outcome_cls=outcome_cls, wrapper_re=wrapper_re,
                              visible_text_fn=visible_text_fn)
        return
    if kind == "user":
        text = visible_text_fn(rec.get("content"), {"text", "input_text"})
        if text and not wrapper_re.match(text):
            yield "user", text, None, None
        return
    if kind == "gemini":
        model = rec.get("model")
        if isinstance(model, str) and model.strip():
            log.model = model.strip()
        text = visible_text_fn(rec.get("content"), {"text", "output_text"})
        if text:
            yield "assistant", text, None, None
        for idx, tc in enumerate(rec.get("toolCalls") or ()):
            if not isinstance(tc, dict):
                continue
            call_id = tc.get("id") if isinstance(tc.get("id"), str) else f"gemini:{idx}"
            yield "call", tc.get("name") or "tool", call_id, tc.get("args")
            status = tc.get("status")
            if status == "success":
                yield "result", "", call_id, outcome_cls(False)
            elif status in ("error", "cancelled", "failed"):
                yield "result", "", call_id, outcome_cls(True)
            elif tc.get("result") is not None:
                yield "result", "", call_id, outcome_cls(None)


def load_gemini_chat(path: Path, log, *, project_map=None, outcome_cls, wrapper_re, visible_text_fn):
    """Parse a Gemini CLI session-*.json object, or return None if the file is JSONL."""
    try:
        data = json.loads(path.read_bytes())
    except (ValueError, UnicodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        return None
    sid = data.get("sessionId")
    if isinstance(sid, str) and sid:
        log.session_id = sid
    summary = data.get("summary")
    if isinstance(summary, str) and summary.strip():
        log.title = summary.strip()
        log.title_rank = 2
    log.cwd = gemini_cwd(path, data, project_map or {})
    fallback_stamp = data.get("lastUpdated") or data.get("startTime")
    events_out = []
    for msg in data["messages"]:
        if not isinstance(msg, dict):
            log.malformed += 1
            continue
        stamp = msg.get("timestamp") or fallback_stamp
        for event in gemini_events(msg, log, outcome_cls=outcome_cls, wrapper_re=wrapper_re,
                                   visible_text_fn=visible_text_fn):
            events_out.append((stamp, *event))
    return events_out
