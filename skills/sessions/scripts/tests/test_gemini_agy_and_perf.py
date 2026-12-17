import argparse
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sessions
from session_table import tool_label


@pytest.fixture(autouse=True)
def isolated_homes(tmp_path_factory, monkeypatch):
    """Isolate every test from the developer's real ~/.claude, ~/.codex, and ~/.gemini."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path_factory.mktemp("claude")))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path_factory.mktemp("codex")))
    monkeypatch.setenv("GEMINI_HOME", str(tmp_path_factory.mktemp("gemini")))
    monkeypatch.setenv("AGY_HOME", str(tmp_path_factory.mktemp("agy")))
    monkeypatch.setattr(sessions, "ps_text", lambda: "")


def _iso(days_ago=0.0):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")


def _write_agy(base_dir, conv_id, records, *, age_days=0.0, nested=True):
    root = base_dir / "antigravity" / "brain" if nested else base_dir / "brain"
    path = root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    t = time.time() - age_days * 86400
    os.utime(path, (t, t))
    return path


def _write_gemini_chat(gemini_home, project_dir_name, filename, payload, *, age_days=0.0):
    chats = gemini_home / "tmp" / project_dir_name / "chats"
    chats.mkdir(parents=True, exist_ok=True)
    path = chats / filename
    path.write_text(json.dumps(payload))
    t = time.time() - age_days * 86400
    os.utime(path, (t, t))
    return path


def test_agy_discovery_parsing_and_secret_safety(tmp_path, monkeypatch, capsys):
    gemini_home = tmp_path / "gem"
    agy_home = tmp_path / "agy"
    monkeypatch.setenv("GEMINI_HOME", str(gemini_home))
    monkeypatch.setenv("AGY_HOME", str(agy_home))

    main_id = "aaaaaaaa-1111-4222-8333-444444444444"
    sub_id = "bbbbbbbb-1111-4222-8333-555555555555"
    _write_agy(agy_home, main_id, [
        {"step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
         "created_at": _iso(), "content": "System prompt instructions"},
        {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
         "created_at": _iso(),
         "content": "<USER_REQUEST>\nAudit the recovery flow\n</USER_REQUEST>\n<ADDITIONAL_METADATA>noise</ADDITIONAL_METADATA>"},
        {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": _iso(), "model": "gemini-4-neon-xhigh",
         "tool_calls": [
             {"name": "run_command", "args": {"CommandLine": "echo SECRET_CMD"}},
             {"name": "write_file", "args": {"Path": "notes.md", "Content": "SECRET_BODY"}},
         ]},
        {"step_index": 3, "source": "MODEL", "type": "GENERIC", "status": "DONE",
         "created_at": _iso(), "exit_code": 0, "content": "ok"},
    ], nested=False)
    # Subagent conversation has SYSTEM_MESSAGE only (no USER_INPUT), hidden unless --all.
    _write_agy(agy_home, sub_id, [
        {"step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
         "created_at": _iso(), "content": "Subagent task"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": _iso(), "content": "Subagent finished"},
    ], nested=False)

    assert sessions.main(["list", "--source", "agy", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == main_id
    assert row["tool"] == "agy"
    assert row["model"] == "gemini-4-neon-xhigh"
    assert row["title"] == "Audit the recovery flow"

    assert sessions.main(["list", "--source", "agy", "--all", "--json"]) == 0
    all_ids = {r["id"] for r in json.loads(capsys.readouterr().out)}
    assert all_ids == {main_id, sub_id}

    assert sessions.main(["inspect", main_id[:8]]) == 0
    inspected = capsys.readouterr().out
    assert "tool: agy" in inspected
    assert "model: gemini-4-neon-xhigh" in inspected
    assert "Unfinished tool call: write_file 'notes.md'" in inspected
    assert "SECRET_BODY" not in inspected and "SECRET_CMD" not in inspected


def test_agy_env_fallback_to_gemini_home(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("AGY_HOME", raising=False)
    gem = tmp_path / "gem-home"
    monkeypatch.setenv("GEMINI_HOME", str(gem))
    cid = "cccccccc-1111-4222-8333-666666666666"
    _write_agy(gem, cid, [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
         "created_at": _iso(), "content": "Plain agy prompt"},
        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "created_at": _iso(), "content": "Done"},
    ], nested=True)
    assert sessions.main(["list", "--source", "agy", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in rows] == [cid]


def test_gemini_chat_json_discovery_parsing_and_cwd_resolution(tmp_path, monkeypatch, capsys):
    gem = tmp_path / "gem"
    monkeypatch.setenv("GEMINI_HOME", str(gem))
    proj_path = "/work/alpha-app"
    proj_hash = hashlib.sha256(proj_path.encode()).hexdigest()
    (gem / "projects.json").parent.mkdir(parents=True, exist_ok=True)
    (gem / "projects.json").write_text(json.dumps({"projects": {proj_path: "alpha-app"}}))

    sid = "9c943483-1111-4222-8333-777777777777"
    _write_gemini_chat(gem, proj_hash, "session-2026-02-19T08-09-9c943483.json", {
        "sessionId": sid,
        "projectHash": proj_hash,
        "startTime": _iso(),
        "lastUpdated": _iso(),
        "summary": "Refactor parser",
        "messages": [
            {"id": "m1", "timestamp": _iso(), "type": "user", "content": "Please refactor the parser"},
            {"id": "m2", "timestamp": _iso(), "type": "gemini", "model": "gemini-2.5-flash",
             "content": "Updated the file.",
             "toolCalls": [
                 {"id": "tc1", "name": "replace", "status": "success",
                  "args": {"file_path": "parser.py", "old_string": "SECRET_OLD", "new_string": "SECRET_NEW"}},
                 {"id": "tc2", "name": "write_file", "status": "error",
                  "args": {"file_path": "out.py", "content": "SECRET_WRITE"}},
             ]},
        ],
    })

    assert sessions.main(["list", "--source", "gemini", "--json"]) == 0
    row, = json.loads(capsys.readouterr().out)
    assert row["id"] == sid
    assert row["tool"] == "gemini"
    assert row["model"] == "gemini-2.5-flash"
    assert row["title"] == "Refactor parser"
    assert row["cwd"] == proj_path
    assert row["folder"] == "alpha-app"

    assert sessions.main(["inspect", "9c943483"]) == 0
    out = capsys.readouterr().out
    assert f"id: {sid}" in out
    assert "error recorded" in out
    assert "out.py" in out
    assert "SECRET_OLD" not in out and "SECRET_NEW" not in out and "SECRET_WRITE" not in out
    assert f"gemini --resume {sid}" in out


def test_gemini_jsonl_agy_format_fallback(tmp_path, monkeypatch, capsys):
    """Verify fallback when a Gemini chat file uses agy-style JSONL records."""
    gem = tmp_path / "gem"
    monkeypatch.setenv("GEMINI_HOME", str(gem))
    (gem / "tmp" / "demo-proj").mkdir(parents=True)
    (gem / "tmp" / "demo-proj" / ".project_root").write_text("/work/demo-proj\n")
    chats = gem / "tmp" / "demo-proj" / "chats"
    chats.mkdir(parents=True)
    sid = "dddddddd-1111-4222-8333-888888888888"
    path = chats / f"session-2026-03-01T10-00-{sid}.jsonl"
    path.write_text("\n".join([
        json.dumps({"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT",
                    "created_at": _iso(), "content": "Check fallback format"}),
        json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL",
                    "created_at": _iso(), "model": "gemini-3-pro", "content": "Checked"}),
    ]) + "\n")

    assert sessions.main(["list", "--source", "gemini", "--json"]) == 0
    row, = json.loads(capsys.readouterr().out)
    assert row["id"] == sid
    assert row["cwd"] == "/work/demo-proj"
    assert row["title"] == "Check fallback format"
    assert row["model"] == "gemini-3-pro"


def test_claude_message_model_provenance_and_tool_column(tmp_path, monkeypatch, capsys):
    claude = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    proj = claude / "projects" / "-work-alpha"
    proj.mkdir(parents=True)

    proxied_id = "11111111-1111-4111-8111-111111111111"
    native_id = "22222222-2222-4222-8222-222222222222"
    (proj / f"{proxied_id}.jsonl").write_text("\n".join([
        json.dumps({"type": "user", "cwd": "/work/alpha", "timestamp": _iso(),
                    "message": {"content": "Proxied run"}}),
        json.dumps({"type": "assistant", "timestamp": _iso(),
                    "message": {"model": "deepseek-v4.1-flash", "content": [{"type": "text", "text": "Hi"}]}}),
        json.dumps({"type": "assistant", "timestamp": _iso(),
                    "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "Note"}]}}),
    ]) + "\n")
    (proj / f"{native_id}.jsonl").write_text("\n".join([
        json.dumps({"type": "user", "cwd": "/work/alpha", "timestamp": _iso(),
                    "message": {"content": "Native run"}}),
        json.dumps({"type": "assistant", "timestamp": _iso(),
                    "message": {"model": "claude-sonnet-5-5", "content": [{"type": "text", "text": "Hi"}]}}),
    ]) + "\n")

    assert sessions.main(["list", "--json"]) == 0
    rows = {r["id"]: r for r in json.loads(capsys.readouterr().out)}
    assert rows[proxied_id]["tool"] == "claude"
    assert rows[proxied_id]["model"] == "deepseek-v4.1-flash"
    assert tool_label(rows[proxied_id]) == "claude/deepseek-v4.1-flash"
    assert rows[native_id]["model"] == "claude-sonnet-5-5"
    assert tool_label(rows[native_id]) == "claude"

    assert sessions.main(["list"]) == 0
    table = capsys.readouterr().out
    assert "| claude/deepseek-v4.1-flash |" in table
    assert "| claude |" in table
    assert "claude/claude-sonnet-5-5" not in table

    assert sessions.main(["inspect", proxied_id]) == 0
    assert "model: deepseek-v4.1-flash" in capsys.readouterr().out


def test_mtime_prefilter_skips_scan_for_old_files(tmp_path, monkeypatch):
    claude = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    proj = claude / "projects" / "-work-alpha"
    proj.mkdir(parents=True)

    fresh = proj / "11111111-1111-4111-8111-111111111111.jsonl"
    stale = proj / "22222222-2222-4222-8222-222222222222.jsonl"
    fresh.write_text(json.dumps({"type": "user", "cwd": "/work/alpha", "timestamp": _iso(0),
                                 "message": {"content": "Fresh session"}}) + "\n")
    stale.write_text(json.dumps({"type": "user", "cwd": "/work/alpha", "timestamp": _iso(0),
                                 "message": {"content": "Stale mtime session"}}) + "\n")
    old_epoch = time.time() - 10 * 86400
    os.utime(stale, (old_epoch, old_epoch))

    scanned = []
    orig_scan = sessions.scan

    def spy_scan(path, agent, **kwargs):
        scanned.append(path)
        return orig_scan(path, agent, **kwargs)

    monkeypatch.setattr(sessions, "scan", spy_scan)
    args = argparse.Namespace(days=7, all=False, source="claude", here=False, folder="")
    rows = sessions.recent_rows(args, sessions.sources("claude"))
    assert [r["id"] for r in rows] == ["11111111-1111-4111-8111-111111111111"]
    assert scanned == [fresh]

    scanned.clear()
    args_all = argparse.Namespace(days=7, all=True, source="claude", here=False, folder="")
    rows_all = sessions.recent_rows(args_all, sessions.sources("claude"))
    assert len(rows_all) == 2
    assert set(scanned) == {fresh, stale}


def test_mtime_prefilter_500_stale_files_under_150ms(tmp_path, monkeypatch):
    claude = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    proj = claude / "projects" / "-work-bench"
    proj.mkdir(parents=True)
    stale_epoch = time.time() - 30 * 86400
    payload = '{"type":"user","cwd":"/work/bench","message":{"content":"old"}}\n'
    for i in range(500):
        f = proj / f"00000000-0000-4000-8000-{i:012d}.jsonl"
        f.write_text(payload)
        os.utime(f, (stale_epoch, stale_epoch))

    args = argparse.Namespace(days=7, all=False, source="all", here=False, folder="")
    t0 = time.perf_counter()
    rows = sessions.recent_rows(args, sessions.sources("all"))
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert rows == []
    assert elapsed_ms < 150, f"500 stale files took {elapsed_ms:.1f}ms"
