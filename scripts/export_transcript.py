#!/usr/bin/env python3
"""Zero-dependency streaming conversation exporter for Antigravity, Claude Code & Codex CLI.

Reads local JSONL transcripts directly on disk (0 LLM tokens), extracts full
verbatim user/assistant messages plus file edits, key commands & results,
subagent/swarm outcomes, web searches, artifacts, and compaction markers, and
writes or incrementally updates a Markdown archive under `./docs.local/`.

Supports:
- Direct CLI execution (manual or invoked by a skill)
- End-of-turn Stop hook mode (`--hook`) for Antigravity, Claude Code, and Codex
- In-place updates for the same session ID and chronological append across
  multiple sessions in one topic Markdown file
- Automatic secret redaction and `.gitignore` checks
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

# Patterns redacted from shell commands and tool output snippets
REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]{12,}", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"\b(sk-[A-Za-z0-9_\-]{16,})\b"), "[REDACTED]"),
    (re.compile(r"\b(AIza[0-9A-Za-z_\-]{20,})\b"), "[REDACTED]"),
    (re.compile(r"\b(gh[pou]_[A-Za-z0-9_]{20,})\b"), "[REDACTED]"),
    (re.compile(r"\b(github_pat_[A-Za-z0-9_]{20,})\b"), "[REDACTED]"),
    (re.compile(r"\b(xox[baprs]-[A-Za-z0-9\-]{16,})\b"), "[REDACTED]"),
    (
        re.compile(
            r"(\b[A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD)\s*=\s*)([^\s'\"`;&]+)"
        ),
        r"\1[REDACTED]",
    ),
)

ANTIGRAVITY_FILE_TOOLS = {"write_file", "edit_file"}
CLAUDE_FILE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
CODEX_FILE_TOOLS = {"apply_patch", "write_file", "edit_file"}

SESSION_MARKER_RE = re.compile(
    r"<!-- conversation-export:session-start id=\"([^\"]+)\" "
    r"platform=\"([^\"]+)\" cursor=\"([^\"]+)\" -->\n"
    r"(.*?)"
    r"<!-- conversation-export:session-end id=\"\1\" -->",
    re.DOTALL,
)


@dataclass
class ActionFile:
    action: str
    path: str
    detail: str = ""


@dataclass
class ActionCommand:
    label: str
    command: str
    exit_code: str = ""
    tail: str = ""


@dataclass
class Turn:
    index: int
    cursor: int
    timestamp: str
    user_text: str
    assistant_messages: list[tuple[str, str]] = field(default_factory=list)
    files_touched: list[ActionFile] = field(default_factory=list)
    commands_run: list[ActionCommand] = field(default_factory=list)
    subagent_events: list[str] = field(default_factory=list)
    web_searches: list[str] = field(default_factory=list)
    artifacts: list[str] = field(default_factory=list)
    compactions: list[str] = field(default_factory=list)


@dataclass
class SessionRecord:
    platform: str
    session_id: str
    source_path: str
    cwd: str = ""
    started_at: str = ""
    updated_at: str = ""
    last_cursor: int = 0
    turns: list[Turn] = field(default_factory=list)
    compaction_count: int = 0


def redact(text: str) -> str:
    out = text
    for pat, repl in REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


def fmt_ts(ts: str | None, tz_offset_hours: float = 8.0) -> str:
    if not ts:
        return ""
    tz = datetime.timezone(datetime.timedelta(hours=tz_offset_hours))
    sign = "+" if tz_offset_hours >= 0 else "-"
    abs_h = abs(tz_offset_hours)
    hh = int(abs_h)
    mm = round((abs_h - hh) * 60)
    tz_label = f"{sign}{hh:02d}:{mm:02d}"
    try:
        dt = datetime.datetime.fromisoformat(str(ts)).astimezone(tz)
        return dt.strftime(f"%Y-%m-%d %H:%M:%S {tz_label}")
    except ValueError:
        return str(ts)


def compact_text(text: str, max_chars: int = 260) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 3] + "..."


def extract_output_tail(text: str, max_lines: int = 4, max_chars: int = 320) -> str:
    if not text:
        return ""
    # Strip Antigravity header lines like "Created At: ..." / "Completed At: ..."
    lines = [
        ln.rstrip()
        for ln in text.splitlines()
        if ln.strip()
        and not ln.startswith(
            (
                "Created At:",
                "Completed At:",
                "Command output:",
                "No output from the command.",
            )
        )
    ]
    if not lines:
        return ""
    tail = "\n".join(lines[-max_lines:])
    tail = redact(tail)
    if len(tail) > max_chars:
        tail = "..." + tail[-(max_chars - 3) :]
    return tail


def extract_exit_code(text: str) -> str:
    m = re.search(r"Command exited with code (\d+)", text)
    if m:
        return f"exit {m.group(1)}"
    m2 = re.search(r"Exit code:\s*(\d+)", text, re.IGNORECASE)
    if m2:
        return f"exit {m2.group(1)}"
    return ""


def clean_antigravity_user_text(raw: str) -> str:
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", raw, re.DOTALL)
    if m:
        return m.group(1).strip()
    return raw.strip()


def clean_codex_user_text(text: str) -> str:
    """Filter out Codex system boilerplate blocks while keeping real user text."""
    stripped = text.strip()
    if not stripped:
        return ""
    boilerplate_prefixes = (
        "# AGENTS.md instructions",
        "<environment_context>",
        "<INSTRUCTIONS>",
        "<permissions instructions>",
        "<collaboration_mode>",
    )
    if stripped.startswith(boilerplate_prefixes):
        return ""
    return stripped


def clean_claude_user_text(text: str) -> str:
    stripped = text.strip()
    if not stripped:
        return ""
    if stripped.startswith(("<system-reminder>", "<command-name>", "<local-command-stdout>")):
        return ""
    return stripped


def detect_platform_from_jsonl(path: Path) -> str:
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh):
            if i >= 40:
                break
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            t = obj.get("type")
            if t in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC", "CHECKPOINT"):
                return "antigravity"
            if t in ("session_meta", "response_item", "event_msg", "turn_context"):
                return "codex"
            if t in ("user", "assistant", "permission-mode", "file-history-snapshot", "ai-title"):
                return "claude"
    return "antigravity"


def parse_antigravity(
    path: Path, *, session_id: str | None = None, tz_offset: float = 8.0
) -> SessionRecord:
    # Prefer sibling transcript_full.jsonl when pointed at compact transcript.jsonl
    if path.name == "transcript.jsonl":
        full_sibling = path.with_name("transcript_full.jsonl")
        if full_sibling.exists():
            path = full_sibling

    inferred_id = session_id
    if not inferred_id:
        # .../<conv-id>/.system_generated/logs/transcript_full.jsonl
        parts = path.resolve().parts
        if ".system_generated" in parts:
            idx = parts.index(".system_generated")
            if idx >= 1:
                inferred_id = parts[idx - 1]
        if not inferred_id:
            inferred_id = path.stem

    rec = SessionRecord(
        platform="antigravity",
        session_id=inferred_id,
        source_path=str(path.resolve()),
    )

    current_turn: Turn | None = None
    pending_tools: list[dict[str, Any]] = []
    turn_num = 0

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line_no, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue

            step_idx = int(obj.get("step_index", line_no))
            rec.last_cursor = max(rec.last_cursor, step_idx)
            ts = fmt_ts(obj.get("created_at"), tz_offset)
            if ts:
                if not rec.started_at:
                    rec.started_at = ts
                rec.updated_at = ts

            t = obj.get("type")

            if t == "USER_INPUT":
                user_text = clean_antigravity_user_text(str(obj.get("content", "")))
                if not user_text:
                    continue
                turn_num += 1
                current_turn = Turn(
                    index=turn_num,
                    cursor=step_idx,
                    timestamp=ts,
                    user_text=user_text,
                )
                rec.turns.append(current_turn)
                pending_tools.clear()

            elif t == "PLANNER_RESPONSE":
                if current_turn is None:
                    turn_num += 1
                    current_turn = Turn(
                        index=turn_num, cursor=step_idx, timestamp=ts, user_text="(session start)"
                    )
                    rec.turns.append(current_turn)

                content = str(obj.get("content") or "").strip()
                if content:
                    current_turn.assistant_messages.append((ts, content))

                pending_tools.clear()
                for tc in obj.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or "")
                    targs = tc.get("args") or tc.get("arguments") or {}
                    if not isinstance(targs, dict):
                        targs = {}
                    pending_tools.append({"name": tname, "args": targs})

                    if tname in ANTIGRAVITY_FILE_TOOLS:
                        fpath = str(targs.get("Path") or "")
                        if fpath:
                            action = "write" if tname == "write_file" else "edit"
                            if targs.get("ArtifactMetadata"):
                                current_turn.artifacts.append(fpath)
                            current_turn.files_touched.append(
                                ActionFile(action=action, path=fpath)
                            )
                    elif tname == "search_web":
                        q = str(targs.get("query") or "").strip()
                        if q:
                            current_turn.web_searches.append(q)
                    elif tname == "invoke_subagent":
                        role = str(targs.get("Role") or targs.get("TypeName") or "subagent")
                        tp = str(targs.get("TypeName") or "")
                        current_turn.subagent_events.append(
                            f"Invoked subagent `{tp}` ({role})"
                        )
                    elif tname == "swarm":
                        act = str(targs.get("action") or "")
                        nm = str(targs.get("name") or targs.get("title") or "")
                        if act in ("add", "title", "kill", "model"):
                            current_turn.subagent_events.append(
                                f"Swarm `{act}` {nm}".strip()
                            )

            elif t == "GENERIC":
                if current_turn is None:
                    continue
                content = str(obj.get("content") or "")
                tc = pending_tools.pop(0) if pending_tools else None
                if tc is None:
                    continue
                tname = tc["name"]
                targs = tc["args"]
                if tname == "run_command":
                    cmd = redact(str(targs.get("CommandLine") or "").strip())
                    label = str(targs.get("toolSummary") or "Command")
                    code = extract_exit_code(content)
                    tail = extract_output_tail(content)
                    current_turn.commands_run.append(
                        ActionCommand(
                            label=label,
                            command=compact_text(cmd, 200),
                            exit_code=code,
                            tail=tail,
                        )
                    )
                elif tname in ANTIGRAVITY_FILE_TOOLS and current_turn.files_touched:
                    # Attach concise edit summary like "Made 1 replacement..."
                    tail = extract_output_tail(content, max_lines=1, max_chars=120)
                    if tail and not current_turn.files_touched[-1].detail:
                        current_turn.files_touched[-1].detail = tail

            elif t == "SYSTEM_MESSAGE":
                if current_turn is None:
                    continue
                content = str(obj.get("content") or "")
                if "BROWSER_HOST_FACTS" in content:
                    m_orig = re.search(r"visited_origins[^\n]*", content)
                    m_shot = re.search(r"screenshot[^\n]*", content, re.IGNORECASE)
                    note = "BROWSER_HOST_FACTS"
                    if m_orig:
                        note += f": {compact_text(m_orig.group(0), 160)}"
                    if m_shot:
                        note += f" | {compact_text(m_shot.group(0), 120)}"
                    current_turn.subagent_events.append(note)
                elif "[Message]" in content or "[board]" in content:
                    # Extract concise sender + preview from subagent/swarm notifications
                    body = re.sub(
                        r"^.*?<SYSTEM_MESSAGE>\s*", "", content, flags=re.DOTALL
                    )
                    body = re.sub(r"</SYSTEM_MESSAGE>.*$", "", body, flags=re.DOTALL).strip()
                    if body:
                        current_turn.subagent_events.append(compact_text(redact(body), 240))

            elif t == "CHECKPOINT":
                rec.compaction_count += 1
                note = f"Auto-compaction checkpoint at {ts}"
                if current_turn is not None:
                    current_turn.compactions.append(note)

    return rec


def parse_claude(
    path: Path,
    *,
    session_id: str | None = None,
    tz_offset: float = 8.0,
    extra_last_reply: str = "",
) -> SessionRecord:
    rec = SessionRecord(
        platform="claude",
        session_id=session_id or path.stem,
        source_path=str(path.resolve()),
    )

    current_turn: Turn | None = None
    turn_num = 0
    tool_calls_by_id: dict[str, dict[str, Any]] = {}
    cmd_by_id: dict[str, ActionCommand] = {}

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line_no, line in enumerate(fh, 1):
            rec.last_cursor = line_no
            line = line.strip()
            if not line:
                continue
            # Fast-path skip huge internal API blobs without full JSON decode when possible
            if '"type":"api-request' in line or '"type":"file-history-snapshot"' in line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue

            if obj.get("isSidechain"):
                continue

            sid = obj.get("sessionId") or obj.get("session_id")
            if sid and rec.session_id == path.stem:
                rec.session_id = str(sid)
            if obj.get("cwd") and not rec.cwd:
                rec.cwd = str(obj["cwd"])

            ts = fmt_ts(obj.get("timestamp"), tz_offset)
            if ts:
                if not rec.started_at:
                    rec.started_at = ts
                rec.updated_at = ts

            t = obj.get("type")

            if t == "system" and obj.get("subtype") == "compact_boundary":
                rec.compaction_count += 1
                if current_turn is not None:
                    current_turn.compactions.append(f"Compaction boundary at {ts}")
                continue

            if t == "user":
                msg = obj.get("message") or {}
                content = msg.get("content")
                if isinstance(content, str):
                    cleaned = clean_claude_user_text(content)
                    if cleaned:
                        turn_num += 1
                        current_turn = Turn(
                            index=turn_num, cursor=line_no, timestamp=ts, user_text=cleaned
                        )
                        rec.turns.append(current_turn)
                elif isinstance(content, list):
                    text_parts: list[str] = []
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = block.get("type")
                        if btype == "text":
                            cleaned = clean_claude_user_text(str(block.get("text") or ""))
                            if cleaned:
                                text_parts.append(cleaned)
                        elif btype == "tool_result":
                            tid = str(block.get("tool_use_id") or "")
                            res_content = block.get("content")
                            if isinstance(res_content, list):
                                res_str = "\n".join(
                                    str(x.get("text") or "")
                                    for x in res_content
                                    if isinstance(x, dict)
                                )
                            else:
                                res_str = str(res_content or "")
                            if tid in cmd_by_id:
                                cmd_obj = cmd_by_id[tid]
                                if block.get("is_error"):
                                    cmd_obj.exit_code = cmd_obj.exit_code or "error"
                                cmd_obj.tail = extract_output_tail(res_str)
                            elif tid in tool_calls_by_id and current_turn is not None:
                                tc_info = tool_calls_by_id[tid]
                                if tc_info.get("name") in ("Task", "Agent") and res_str.strip():
                                    current_turn.subagent_events.append(
                                        f"Subagent result: {compact_text(redact(res_str), 220)}"
                                    )
                    if text_parts:
                        turn_num += 1
                        current_turn = Turn(
                            index=turn_num,
                            cursor=line_no,
                            timestamp=ts,
                            user_text="\n\n".join(text_parts),
                        )
                        rec.turns.append(current_turn)

            elif t == "assistant":
                if current_turn is None:
                    turn_num += 1
                    current_turn = Turn(
                        index=turn_num, cursor=line_no, timestamp=ts, user_text="(session start)"
                    )
                    rec.turns.append(current_turn)
                msg = obj.get("message") or {}
                blocks = msg.get("content")
                if not isinstance(blocks, list):
                    continue
                reply_parts: list[str] = []
                for block in blocks:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "text":
                        txt = str(block.get("text") or "").strip()
                        if txt:
                            reply_parts.append(txt)
                    elif btype == "tool_use":
                        tid = str(block.get("id") or "")
                        tname = str(block.get("name") or "")
                        inp = block.get("input") or {}
                        if not isinstance(inp, dict):
                            inp = {}
                        tool_calls_by_id[tid] = {"name": tname, "input": inp}

                        if tname in CLAUDE_FILE_TOOLS:
                            fp = str(inp.get("file_path") or inp.get("notebook_path") or "")
                            if fp:
                                current_turn.files_touched.append(
                                    ActionFile(action=tname.lower(), path=fp)
                                )
                        elif tname == "Bash":
                            cmd_str = redact(str(inp.get("command") or "").strip())
                            desc = str(inp.get("description") or "Bash")
                            cmd_obj = ActionCommand(
                                label=desc, command=compact_text(cmd_str, 200)
                            )
                            current_turn.commands_run.append(cmd_obj)
                            if tid:
                                cmd_by_id[tid] = cmd_obj
                        elif tname in ("Task", "Agent"):
                            desc = str(inp.get("description") or inp.get("subagent_type") or "subagent")
                            current_turn.subagent_events.append(f"Spawned `{tname}` ({desc})")
                        elif tname == "WebSearch":
                            q = str(inp.get("query") or "").strip()
                            if q:
                                current_turn.web_searches.append(q)
                if reply_parts:
                    joined = "\n\n".join(reply_parts)
                    # Avoid duplicate chunks if streamed
                    if not current_turn.assistant_messages or current_turn.assistant_messages[-1][1] != joined:
                        current_turn.assistant_messages.append((ts, joined))

    if extra_last_reply.strip():
        _attach_extra_reply(rec, extra_last_reply.strip())

    return rec


def parse_codex(
    path: Path,
    *,
    session_id: str | None = None,
    tz_offset: float = 8.0,
    extra_last_reply: str = "",
) -> SessionRecord:
    rec = SessionRecord(
        platform="codex",
        session_id=session_id or path.stem,
        source_path=str(path.resolve()),
    )

    current_turn: Turn | None = None
    turn_num = 0
    cmd_by_call_id: dict[str, ActionCommand] = {}

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line_no, line in enumerate(fh, 1):
            rec.last_cursor = line_no
            line = line.strip()
            if not line:
                continue
            # Skip huge world_state snapshots without full parse
            if '"type":"world_state"' in line or '"type":"token_usage_record"' in line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue

            ts = fmt_ts(obj.get("timestamp"), tz_offset)
            if ts:
                if not rec.started_at:
                    rec.started_at = ts
                rec.updated_at = ts

            t = obj.get("type")
            pl = obj.get("payload")
            if not isinstance(pl, dict):
                continue

            if t == "session_meta":
                sid = pl.get("session_id") or pl.get("id")
                if sid and rec.session_id == path.stem:
                    rec.session_id = str(sid)
                if pl.get("cwd") and not rec.cwd:
                    rec.cwd = str(pl["cwd"])
                continue

            if t == "turn_context":
                if pl.get("cwd") and not rec.cwd:
                    rec.cwd = str(pl["cwd"])
                continue

            if t == "event_msg":
                pt = str(pl.get("type") or "")
                if "compact" in pt.lower():
                    rec.compaction_count += 1
                    if current_turn is not None:
                        current_turn.compactions.append(f"Compaction event ({pt}) at {ts}")
                continue

            if t != "response_item":
                continue

            ptype = str(pl.get("type") or "")

            if ptype == "message":
                role = str(pl.get("role") or "")
                content_blocks = pl.get("content") or []
                texts: list[str] = []
                if isinstance(content_blocks, list):
                    for blk in content_blocks:
                        if isinstance(blk, dict) and blk.get("text"):
                            texts.append(str(blk["text"]))
                elif isinstance(content_blocks, str):
                    texts.append(content_blocks)

                if role == "user":
                    real_parts = [
                        clean_codex_user_text(x) for x in texts if clean_codex_user_text(x)
                    ]
                    if real_parts:
                        turn_num += 1
                        current_turn = Turn(
                            index=turn_num,
                            cursor=line_no,
                            timestamp=ts,
                            user_text="\n\n".join(real_parts),
                        )
                        rec.turns.append(current_turn)
                elif role == "assistant":
                    reply = "\n\n".join(x.strip() for x in texts if x.strip())
                    if reply:
                        if current_turn is None:
                            turn_num += 1
                            current_turn = Turn(
                                index=turn_num,
                                cursor=line_no,
                                timestamp=ts,
                                user_text="(session start)",
                            )
                            rec.turns.append(current_turn)
                        current_turn.assistant_messages.append((ts, reply))

            elif ptype in ("custom_tool_call", "function_call"):
                if current_turn is None:
                    turn_num += 1
                    current_turn = Turn(
                        index=turn_num, cursor=line_no, timestamp=ts, user_text="(session start)"
                    )
                    rec.turns.append(current_turn)
                fname = str(pl.get("name") or "")
                call_id = str(pl.get("call_id") or pl.get("id") or "")
                raw_in = pl.get("input") if ptype == "custom_tool_call" else pl.get("arguments")
                raw_str = str(raw_in or "")

                if fname in CODEX_FILE_TOOLS:
                    # Extract file paths from apply_patch diffs if present
                    patch_files = re.findall(
                        r"^\*\*\* (?:Add|Update|Delete) File:\s*(.+)$",
                        raw_str,
                        re.MULTILINE,
                    )
                    if patch_files:
                        for pf in patch_files:
                            current_turn.files_touched.append(
                                ActionFile(action="patch", path=pf.strip())
                            )
                    else:
                        current_turn.files_touched.append(
                            ActionFile(action=fname, path=compact_text(raw_str, 120))
                        )
                elif fname in ("exec", "shell", "shell_command", "exec_command"):
                    cmd_text = raw_str
                    try:
                        parsed = json.loads(raw_str)
                        if isinstance(parsed, dict):
                            cmd_val = parsed.get("cmd") or parsed.get("command") or parsed.get("script")
                            if isinstance(cmd_val, list):
                                cmd_text = " ".join(str(x) for x in cmd_val)
                            elif cmd_val:
                                cmd_text = str(cmd_val)
                    except ValueError:
                        pass
                    cmd_obj = ActionCommand(
                        label=fname, command=compact_text(redact(cmd_text), 200)
                    )
                    current_turn.commands_run.append(cmd_obj)
                    if call_id:
                        cmd_by_call_id[call_id] = cmd_obj
                elif "agent" in fname.lower() or "subagent" in fname.lower():
                    current_turn.subagent_events.append(
                        f"Codex `{fname}`: {compact_text(redact(raw_str), 180)}"
                    )

            elif ptype in ("custom_tool_call_output", "function_call_output"):
                call_id = str(pl.get("call_id") or "")
                out_val = pl.get("output")
                if isinstance(out_val, list):
                    out_str = "\n".join(
                        str(x.get("text") or "") for x in out_val if isinstance(x, dict)
                    )
                else:
                    out_str = str(out_val or "")
                if call_id in cmd_by_call_id:
                    cmd_by_call_id[call_id].exit_code = extract_exit_code(out_str)
                    cmd_by_call_id[call_id].tail = extract_output_tail(out_str)

    if extra_last_reply.strip():
        _attach_extra_reply(rec, extra_last_reply.strip())

    return rec


def _attach_extra_reply(rec: SessionRecord, reply: str) -> None:
    if not rec.turns:
        rec.turns.append(
            Turn(
                index=1,
                cursor=rec.last_cursor,
                timestamp=rec.updated_at,
                user_text="(last turn)",
                assistant_messages=[(rec.updated_at, reply)],
            )
        )
        return
    last_turn = rec.turns[-1]
    if last_turn.assistant_messages and last_turn.assistant_messages[-1][1].strip() == reply:
        return
    last_turn.assistant_messages.append((rec.updated_at, reply))


def render_session_block(rec: SessionRecord, *, include_actions: bool = True) -> str:
    short_id = rec.session_id[:8]
    start_marker = (
        f'<!-- conversation-export:session-start id="{rec.session_id}" '
        f'platform="{rec.platform}" cursor="{rec.last_cursor}" -->'
    )
    lines: list[str] = [
        start_marker,
        f"## Session `{short_id}` ({rec.platform})",
        "",
        f"- Session ID: `{rec.session_id}`",
        f"- Source: `{rec.source_path}`",
    ]
    if rec.cwd:
        lines.append(f"- Workspace: `{rec.cwd}`")
    if rec.started_at or rec.updated_at:
        lines.append(f"- Span: `{rec.started_at}` -> `{rec.updated_at}`")
    lines.append(
        f"- Stats: {len(rec.turns)} turn(s), {rec.compaction_count} compaction checkpoint(s)"
    )
    lines.append("")

    # Aggregate files touched across the entire session
    file_turns: dict[str, list[int]] = {}
    file_actions: dict[str, set[str]] = {}
    for turn in rec.turns:
        for af in turn.files_touched:
            file_turns.setdefault(af.path, [])
            if turn.index not in file_turns[af.path]:
                file_turns[af.path].append(turn.index)
            file_actions.setdefault(af.path, set()).add(af.action)

    if file_turns:
        lines.append("### Files modified in this session")
        lines.append("")
        for fp, tnums in file_turns.items():
            acts = "/".join(sorted(file_actions[fp]))
            tlist = ", ".join(f"#{n}" for n in tnums)
            lines.append(f"- `{fp}` ({acts}; turns {tlist})")
        lines.append("")

    # Turn table of contents for fast lookup without loading whole file
    if rec.turns:
        lines.append("### Turn index")
        lines.append("")
        for turn in rec.turns:
            first_line = turn.user_text.splitlines()[0] if turn.user_text else ""
            preview = compact_text(first_line, 90)
            ts_part = f" ({turn.timestamp})" if turn.timestamp else ""
            lines.append(f"- Turn #{turn.index}{ts_part}: {preview}")
        lines.append("")

    # Full verbatim turns
    for turn in rec.turns:
        ts_part = f" ({turn.timestamp})" if turn.timestamp else ""
        lines.append(f"### Turn #{turn.index}{ts_part}")
        lines.append("")
        lines.append("#### User")
        lines.append("")
        lines.append(turn.user_text)
        lines.append("")

        if include_actions and (
            turn.files_touched
            or turn.commands_run
            or turn.subagent_events
            or turn.web_searches
            or turn.artifacts
        ):
            lines.append("#### Actions & evidence")
            lines.append("")
            seen_files: set[tuple[str, str]] = set()
            for af in turn.files_touched:
                key = (af.action, af.path)
                if key in seen_files:
                    continue
                seen_files.add(key)
                extra = f" — {af.detail}" if af.detail else ""
                lines.append(f"- File `{af.action}`: `{af.path}`{extra}")
            for art in dict.fromkeys(turn.artifacts):
                lines.append(f"- Artifact: `{art}`")
            for cmd in turn.commands_run:
                status = f" [{cmd.exit_code}]" if cmd.exit_code else ""
                lines.append(f"- Command ({cmd.label}){status}: `{cmd.command}`")
                if cmd.tail:
                    indented = "\n".join(f"  > {ln}" for ln in cmd.tail.splitlines())
                    lines.append(indented)
            for ev in turn.subagent_events:
                lines.append(f"- Subagent/Swarm: {ev}")
            for q in dict.fromkeys(turn.web_searches):
                lines.append(f"- Web search: `{q}`")
            lines.append("")

        for msg_ts, reply in turn.assistant_messages:
            mts = f" ({msg_ts})" if msg_ts else ""
            lines.append(f"#### Assistant{mts}")
            lines.append("")
            lines.append(reply)
            lines.append("")

        for comp in turn.compactions:
            lines.append(f"> **[{comp}]** (full verbatim transcript preserved above and below)")
            lines.append("")

    lines.append(f'<!-- conversation-export:session-end id="{rec.session_id}" -->')
    return "\n".join(lines)


@contextlib.contextmanager
def _file_lock(target_path: Path) -> Iterator[None]:
    """Acquire an advisory exclusive lock for `target_path` using a stable lock file.

    Stores the lock file in the system temp directory keyed by the resolved target
    path hash so atomic `replace()` on `target_path` never invalidates the lock
    inode and no `.lock` files clutter `./docs.local/transcripts/`.
    """
    if fcntl is None:
        yield
        return

    resolved = str(target_path.resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
    lock_path = Path(tempfile.gettempdir()) / f"conversation-export-{digest}.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def upsert_markdown(output_path: Path, rec: SessionRecord, *, include_actions: bool = True) -> str:
    """Create, update in-place, or append a session block atomically.

    Uses an advisory file lock so concurrent agents writing to the same shared
    `--output` file cannot overwrite each other's updates.

    Returns status string: 'created' | 'updated' | 'appended' | 'unchanged'.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    block = render_session_block(rec, include_actions=include_actions)

    with _file_lock(output_path):
        if not output_path.exists():
            doc = "# Conversation Archive\n\n" + block + "\n"
            _atomic_write(output_path, doc)
            return "created"

        existing = output_path.read_text(encoding="utf-8", errors="replace")
        for m in SESSION_MARKER_RE.finditer(existing):
            if m.group(1) == rec.session_id:
                old_block = m.group(0)
                if old_block == block:
                    return "unchanged"
                updated = existing[: m.start()] + block + existing[m.end() :]
                _atomic_write(output_path, updated)
                return "updated"

        _atomic_write(output_path, existing.rstrip() + "\n\n" + block + "\n")
        return "appended"


def _atomic_write(path: Path, content: str) -> None:
    tmp_path = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        tmp_path.write_text(content, encoding="utf-8")
        tmp_path.replace(path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def check_gitignore(repo_dir: Path, target_rel: str = "docs.local/", *, ensure: bool = False) -> tuple[bool, str]:
    """Check whether `docs.local/` is ignored in a git repository."""
    if not (repo_dir / ".git").exists():
        return True, "not a git repo"
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "check-ignore", "-q", target_rel.rstrip("/")],
            check=False,
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            return True, "ignored by git"
    except OSError:
        pass

    gitignore = repo_dir / ".gitignore"
    if gitignore.exists():
        lines = {ln.strip() for ln in gitignore.read_text(encoding="utf-8", errors="replace").splitlines()}
        if "docs.local" in lines or "docs.local/" in lines or "/docs.local/" in lines:
            return True, "listed in .gitignore"

    if ensure:
        existing = gitignore.read_text(encoding="utf-8", errors="replace") if gitignore.exists() else ""
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        gitignore.write_text(existing + prefix + "docs.local/\n", encoding="utf-8")
        return True, "added docs.local/ to .gitignore"

    return False, "docs.local/ is NOT in .gitignore (pass --ensure-gitignore or add it manually)"


def discover_transcript(
    *,
    platform: str,
    conversation_id: str | None = None,
    cwd: Path | None = None,
) -> tuple[str, Path]:
    home = Path.home()

    if platform in ("antigravity", "auto"):
        roots = [
            home / ".gemini" / "antigravity" / "brain",
            home / ".gemini" / "antigravity-cli" / "brain",
            home / ".gemini" / "antigravity-ide" / "brain",
        ]
        if conversation_id:
            for root in roots:
                for fname in ("transcript_full.jsonl", "transcript.jsonl"):
                    cand = root / conversation_id / ".system_generated" / "logs" / fname
                    if cand.exists():
                        return "antigravity", cand
        if platform == "antigravity":
            cands: list[Path] = []
            for root in roots:
                if root.is_dir():
                    cands.extend(root.glob("*/.system_generated/logs/transcript_full.jsonl"))
            if cands:
                cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                return "antigravity", cands[0]

    if platform in ("claude", "auto"):
        cc_root = home / ".claude" / "projects"
        if cc_root.is_dir():
            if conversation_id:
                matches = list(cc_root.rglob(f"{conversation_id}.jsonl"))
                if matches:
                    return "claude", matches[0]
            search_root = cc_root
            if cwd is not None:
                encoded = str(cwd.resolve()).replace("/", "-")
                proj_dir = cc_root / encoded
                if proj_dir.is_dir():
                    search_root = proj_dir
            cands = list(search_root.rglob("*.jsonl"))
            if cands:
                cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                return "claude", cands[0]

    if platform in ("codex", "auto"):
        cx_root = home / ".codex" / "sessions"
        if cx_root.is_dir():
            cands = sorted(
                cx_root.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True
            )
            if conversation_id:
                for c in cands:
                    if conversation_id in c.name:
                        return "codex", c
            if cwd is not None:
                cwd_str = str(cwd.resolve())
                for c in cands[:30]:
                    try:
                        with c.open("r", encoding="utf-8", errors="replace") as fh:
                            first = json.loads(fh.readline())
                        if (first.get("payload") or {}).get("cwd") == cwd_str:
                            return "codex", c
                    except (OSError, ValueError):
                        continue
            if cands:
                return "codex", cands[0]

    raise FileNotFoundError(
        f"Could not find transcript for platform={platform!r}, id={conversation_id!r}"
    )


def default_output_path(base_dir: Path, rec: SessionRecord) -> Path:
    date_part = (
        rec.started_at[:10]
        if len(rec.started_at) >= 10
        else datetime.datetime.now(tz=datetime.UTC).date().isoformat()
    )
    short_id = re.sub(r"[^A-Za-z0-9_-]", "", rec.session_id)[:8] or "session"
    return base_dir / "docs.local" / "transcripts" / f"{date_part}-{rec.platform}-{short_id}.md"


def parse_transcript_file(
    path: Path,
    *,
    platform: str = "auto",
    session_id: str | None = None,
    tz_offset: float = 8.0,
    extra_last_reply: str = "",
) -> SessionRecord:
    plat = detect_platform_from_jsonl(path) if platform == "auto" else platform
    if plat == "antigravity":
        return parse_antigravity(path, session_id=session_id, tz_offset=tz_offset)
    if plat == "claude":
        return parse_claude(
            path,
            session_id=session_id,
            tz_offset=tz_offset,
            extra_last_reply=extra_last_reply,
        )
    if plat == "codex":
        return parse_codex(
            path,
            session_id=session_id,
            tz_offset=tz_offset,
            extra_last_reply=extra_last_reply,
        )
    raise ValueError(f"Unsupported platform: {plat}")


def handle_hook(args: argparse.Namespace) -> int:
    """Handle Stop hook JSON payload from Antigravity, Claude Code, or Codex CLI."""
    raw = ""
    if args.hook_payload_arg:
        raw = args.hook_payload_arg
    elif not sys.stdin.isatty():
        raw = sys.stdin.read()

    payload: dict[str, Any] = {}
    if raw.strip():
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {}

    # Detect platform from payload keys
    is_agy = "conversationId" in payload or "transcriptPath" in payload or "hookEventName" in payload
    is_claude = "session_id" in payload and "transcript_path" in payload
    plat = args.platform
    if plat == "auto":
        if is_agy:
            plat = "antigravity"
        elif is_claude:
            plat = "claude"
        else:
            plat = "codex"

    # Guard against recursive Stop hook loops
    if payload.get("stop_hook_active") or payload.get("continuationActive"):
        if plat == "antigravity":
            print("{}")
        return 0

    cwd_raw = (
        payload.get("cwd")
        or (payload.get("workspacePaths") or [None])[0]
        or os.getcwd()
    )
    cwd = Path(str(cwd_raw)).resolve()

    if args.only_if_docs_local and not (cwd / "docs.local").is_dir():
        if plat == "antigravity":
            print("{}")
        return 0

    tpath_raw = payload.get("transcriptPath") or payload.get("transcript_path")
    sid = (
        payload.get("conversationId")
        or payload.get("session_id")
        or payload.get("thread-id")
    )
    last_reply = str(
        payload.get("last_assistant_message")
        or payload.get("last-assistant-message")
        or ""
    )

    try:
        if tpath_raw and Path(str(tpath_raw)).exists():
            tpath = Path(str(tpath_raw))
        else:
            plat, tpath = discover_transcript(
                platform=plat,
                conversation_id=str(sid) if sid else None,
                cwd=cwd,
            )

        rec = parse_transcript_file(
            tpath,
            platform=plat,
            session_id=str(sid) if sid else None,
            tz_offset=args.tz_offset,
            extra_last_reply=last_reply,
        )
        if not rec.cwd:
            rec.cwd = str(cwd)

        if args.output:
            out_p = Path(args.output)
            out_path = out_p if out_p.is_absolute() else (cwd / out_p).resolve()
        else:
            out_path = default_output_path(cwd, rec)
        ok_gi, gi_msg = check_gitignore(cwd, ensure=args.ensure_gitignore)
        if not ok_gi:
            print(f"[conversation-export WARN] {gi_msg}", file=sys.stderr)
        upsert_markdown(out_path, rec, include_actions=not args.clean_only)
    except Exception as exc:  # noqa: BLE001 — hooks must never crash the agent loop
        print(f"[conversation-export hook error] {exc}", file=sys.stderr)

    # Always return clean empty JSON on Antigravity Stop hook so the turn stops cleanly
    if plat == "antigravity":
        print("{}")
    return 0


def run_selftest() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo = root / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / ".gitignore").write_text("docs.local/\n", encoding="utf-8")

        # 1. Antigravity synthetic transcript + incremental update + redaction
        ag_log = root / "ag_full.jsonl"
        ag_entries = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-11-30T05:00:00Z",
                "content": "<USER_REQUEST>\nFix bug and test\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-11-30T05:00:05Z",
                "content": "Editing file now.",
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": "src/app.py"}},
                    {
                        "name": "run_command",
                        "args": {
                            "CommandLine": "API_KEY=supersecret123 pytest -q",
                            "toolSummary": "Run tests",
                        },
                    },
                    {"name": "search_web", "args": {"query": "python tomllib docs"}},
                ],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "content": "Made 1 replacement in src/app.py",
            },
            {
                "step_index": 3,
                "type": "GENERIC",
                "content": "Command exited with code 0.\nCommand output:\n2 passed in 0.1s",
            },
            {
                "step_index": 4,
                "type": "CHECKPOINT",
                "created_at": "2026-11-30T05:01:00Z",
                "content": "Compacted",
            },
        ]
        ag_log.write_text("\n".join(json.dumps(x) for x in ag_entries) + "\n", encoding="utf-8")

        rec_ag = parse_transcript_file(ag_log, session_id="ag-session-1111")
        assert rec_ag.platform == "antigravity"
        assert len(rec_ag.turns) == 1
        assert rec_ag.compaction_count == 1
        assert rec_ag.turns[0].files_touched[0].path == "src/app.py"
        assert "[REDACTED]" in rec_ag.turns[0].commands_run[0].command
        assert "supersecret123" not in rec_ag.turns[0].commands_run[0].command

        topic_md = repo / "docs.local" / "transcripts" / "topic.md"
        assert upsert_markdown(topic_md, rec_ag) == "created"
        assert upsert_markdown(topic_md, rec_ag) == "unchanged"

        # Add a second turn and verify in-place update
        ag_entries.append(
            {
                "step_index": 5,
                "type": "USER_INPUT",
                "created_at": "2026-11-30T05:02:00Z",
                "content": "<USER_REQUEST>\nSecond turn check\n</USER_REQUEST>",
            }
        )
        ag_log.write_text("\n".join(json.dumps(x) for x in ag_entries) + "\n", encoding="utf-8")
        rec_ag2 = parse_transcript_file(ag_log, session_id="ag-session-1111")
        assert upsert_markdown(topic_md, rec_ag2) == "updated"

        # 2. Claude Code synthetic transcript + Stop hook last_assistant_message fallback
        cc_log = root / "cc-session-2222.jsonl"
        cc_entries = [
            {
                "type": "user",
                "sessionId": "cc-session-2222",
                "cwd": str(repo),
                "timestamp": "2026-11-30T06:00:00Z",
                "message": {"role": "user", "content": "Refactor utils.py"},
            },
            {
                "type": "assistant",
                "sessionId": "cc-session-2222",
                "timestamp": "2026-11-30T06:00:10Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_1",
                            "name": "Edit",
                            "input": {"file_path": "src/utils.py"},
                        },
                        {
                            "type": "tool_use",
                            "id": "tu_2",
                            "name": "Bash",
                            "input": {"command": "Bearer tok_abcdefghijkl12345 pytest", "description": "Test"},
                        },
                    ],
                },
            },
            {
                "type": "user",
                "sessionId": "cc-session-2222",
                "timestamp": "2026-11-30T06:00:15Z",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tu_2", "content": "1 passed"}
                    ],
                },
            },
        ]
        cc_log.write_text("\n".join(json.dumps(x) for x in cc_entries) + "\n", encoding="utf-8")
        rec_cc = parse_transcript_file(
            cc_log, extra_last_reply="Done refactoring utils.py (from Stop hook)."
        )
        assert rec_cc.platform == "claude"
        assert rec_cc.turns[0].assistant_messages[-1][1].startswith("Done refactoring")
        assert "tok_abcdefghijkl12345" not in rec_cc.turns[0].commands_run[0].command
        # Appending a DIFFERENT session into the same topic file preserves both sessions
        assert upsert_markdown(topic_md, rec_cc) == "appended"

        # 3. Codex CLI synthetic transcript
        cx_log = root / "rollout-2026-11-30-cx3333.jsonl"
        cx_entries = [
            {
                "type": "session_meta",
                "timestamp": "2026-11-30T07:00:00Z",
                "payload": {"session_id": "cx-session-3333", "cwd": str(repo)},
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-30T07:00:01Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "<environment_context>skip me</environment_context>"},
                        {"type": "input_text", "text": "Run cargo test"},
                    ],
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-30T07:00:05Z",
                "payload": {
                    "type": "custom_tool_call",
                    "call_id": "c1",
                    "name": "exec",
                    "input": '{"cmd":"cargo test"}',
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-30T07:00:08Z",
                "payload": {
                    "type": "custom_tool_call_output",
                    "call_id": "c1",
                    "output": [{"type": "input_text", "text": "test result: ok. 4 passed"}],
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-11-30T07:00:10Z",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "All 4 tests passed."}],
                },
            },
        ]
        cx_log.write_text("\n".join(json.dumps(x) for x in cx_entries) + "\n", encoding="utf-8")
        rec_cx = parse_transcript_file(cx_log)
        assert rec_cx.platform == "codex"
        assert rec_cx.turns[0].user_text == "Run cargo test"
        assert rec_cx.turns[0].commands_run[0].command == "cargo test"
        assert upsert_markdown(topic_md, rec_cx) == "appended"

        # Verify all 3 sessions coexist cleanly inside topic.md
        merged = topic_md.read_text(encoding="utf-8")
        assert "ag-session-1111" in merged
        assert "cc-session-2222" in merged
        assert "cx-session-3333" in merged
        assert "Second turn check" in merged
        assert "skip me" not in merged

        ok_gi, _ = check_gitignore(repo)
        assert ok_gi is True

        # 4. Concurrent writes from multiple agents into the same shared topic file
        shared_md = repo / "docs.local" / "transcripts" / "concurrent.md"
        concurrent_recs = [
            SessionRecord(
                platform=("antigravity", "claude", "codex")[i % 3],
                session_id=f"concurrent-session-{i:02d}",
                source_path=root / f"concurrent-{i:02d}.jsonl",
                started_at=f"2026-12-03T01:0{i}:00+08:00",
                updated_at=f"2026-12-03T01:0{i}:30+08:00",
                turns=[
                    Turn(
                        index=1,
                        cursor=f"turn:{i}",
                        timestamp=f"2026-12-03T01:0{i}:00+08:00",
                        user_text=f"Concurrent task {i}",
                        assistant_messages=[(f"2026-12-03T01:0{i}:30+08:00", f"Result {i}")],
                    )
                ],
                last_cursor=f"turn:{i}",
            )
            for i in range(8)
        ]
        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(lambda r: upsert_markdown(shared_md, r), concurrent_recs))
        assert all(s in ("created", "appended") for s in statuses)
        shared_text = shared_md.read_text(encoding="utf-8")
        for i in range(8):
            assert f"concurrent-session-{i:02d}" in shared_text
            assert f"Concurrent task {i}" in shared_text

    print("export_transcript.py selftest: OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Zero-token streaming conversation exporter for Antigravity, Claude Code & Codex."
    )
    parser.add_argument("--input", help="Path to source .jsonl transcript file")
    parser.add_argument(
        "--platform",
        choices=("auto", "antigravity", "claude", "codex"),
        default="auto",
        help="Transcript platform (default: auto)",
    )
    parser.add_argument("--conversation-id", help="Specific conversation/session ID to locate")
    parser.add_argument("--cwd", default=".", help="Project working directory (default: .)")
    parser.add_argument("--output", help="Target Markdown path (default: ./docs.local/transcripts/...)")
    parser.add_argument(
        "--tz-offset", type=float, default=8.0, help="Timezone offset in hours (default: 8.0 for +08:00)"
    )
    parser.add_argument(
        "--clean-only",
        action="store_true",
        help="Omit Actions & evidence blocks and export only verbatim User/Assistant text",
    )
    parser.add_argument(
        "--ensure-gitignore",
        action="store_true",
        help="Add docs.local/ to .gitignore automatically if missing",
    )
    parser.add_argument(
        "--hook",
        action="store_true",
        help="Run as an end-of-turn Stop hook reading JSON from stdin",
    )
    parser.add_argument(
        "--only-if-docs-local",
        action="store_true",
        help="In --hook mode, sync only when <cwd>/docs.local/ already exists",
    )
    parser.add_argument(
        "--hook-payload-arg",
        default="",
        help="Optional JSON payload passed as CLI argument (legacy Codex notify hook)",
    )
    parser.add_argument("--selftest", action="store_true", help="Run built-in self-test")
    args = parser.parse_args()

    if args.selftest:
        return run_selftest()
    if args.hook:
        return handle_hook(args)

    cwd = Path(args.cwd).resolve()
    if args.input:
        tpath = Path(args.input).resolve()
        plat = args.platform
    else:
        plat, tpath = discover_transcript(
            platform=args.platform,
            conversation_id=args.conversation_id,
            cwd=cwd,
        )

    rec = parse_transcript_file(
        tpath,
        platform=plat,
        session_id=args.conversation_id,
        tz_offset=args.tz_offset,
    )
    if not rec.cwd:
        rec.cwd = str(cwd)

    if args.output:
        out_p = Path(args.output)
        out_path = out_p if out_p.is_absolute() else (cwd / out_p).resolve()
    else:
        out_path = default_output_path(cwd, rec)
    ok_gi, gi_msg = check_gitignore(cwd, ensure=args.ensure_gitignore)
    if not ok_gi:
        print(f"[WARN] {gi_msg}")

    status = upsert_markdown(out_path, rec, include_actions=not args.clean_only)
    size = out_path.stat().st_size
    print(
        f"[{status}] {out_path} ({size} bytes, platform={rec.platform}, "
        f"session={rec.session_id[:8]}, turns={len(rec.turns)}, compactions={rec.compaction_count})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
