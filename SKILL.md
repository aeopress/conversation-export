---
name: conversation-export
description: >-
  Zero-token streaming conversation archiver and incremental updater for
  Antigravity, Claude Code, and Codex CLI. Exports verbatim user/assistant
  messages across compactions plus modified files, key commands/results,
  subagent/swarm outcomes, web searches, artifacts, and a turn index into
  ./docs.local/transcripts/ without loading the transcript into LLM context.
  Supports in-place updates for the same session, multi-session append to one
  topic file, secret redaction, .gitignore checks, and end-of-turn Stop hooks
  (匯出對話、更新對話紀錄、完整備份本輪對話、跨會話累加脈絡、自動存檔 Hook).
---

# Conversation Export

Archive or incrementally update full conversation transcripts directly on disk
using Python (`scripts/export_transcript.py`), so verbatim history never needs
to enter the model's context window.

Resolve `<SKILL_DIR>` to the directory containing this `SKILL.md` file before
running commands.

## Core Rules

1. **Zero-token export**: Run `export_transcript.py` and report its one-line
   status summary plus a clickable link to the output file. Never `read_file`
   the entire exported Markdown back into the conversation unless the user asks
   to inspect a specific turn range.
2. **Default location & Git safety**: Write to
   `./docs.local/transcripts/<YYYY-MM-DD>-<platform>-<id8>.md` unless the user
   specifies `--output <path>` (use a shared topic path such as
   `./docs.local/transcripts/<topic>.md` to accumulate multiple sessions in one
   file). Always check the `.gitignore` warning; pass `--ensure-gitignore` only
   if the user agrees to update `.gitignore`.
3. **Resuming in a new session**: When asked to continue from an exported
   transcript, read only the `Files modified` table and `Turn index` first,
   then read specific turn line ranges on demand rather than loading the entire
   file.

## Usage

### 1. Export or Update the Current Session

- **Antigravity** (pass the current `<conversation-id>` from system context):
  ```bash
  python3 "<SKILL_DIR>/scripts/export_transcript.py" \
    --platform antigravity \
    --conversation-id "<conversation-id>" \
    --cwd .
  ```
- **Claude Code** (auto-detects the newest session for the current repo):
  ```bash
  python3 "<SKILL_DIR>/scripts/export_transcript.py" \
    --platform claude \
    --cwd .
  ```
- **Codex CLI** (auto-detects the newest rollout matching the current repo):
  ```bash
  python3 "<SKILL_DIR>/scripts/export_transcript.py" \
    --platform codex \
    --cwd .
  ```
- **Explicit file** (auto-detects platform from JSONL headers):
  ```bash
  python3 "<SKILL_DIR>/scripts/export_transcript.py" \
    --input "/abs/path/to/session.jsonl" \
    --cwd .
  ```

### 2. Multi-Session Topic Accumulation & Options

- **Accumulate multiple sessions into one topic file**: pass the same
  `--output ./docs.local/transcripts/<topic>.md` across sessions. Re-running on
  the same session updates its block in place (no duplicate entries); running
  from a new session appends a new session block at the end.
- **Plain dialogue only**: add `--clean-only` to omit the `Actions & evidence`
  subsections.
- **Timezone**: defaults to `+08:00` (`--tz-offset 8`).
- **Auto-add `docs.local/` to `.gitignore`**: pass `--ensure-gitignore`.

Note: Running the export inside an active turn captures everything already
flushed to disk; the final reply of that exact turn is written to the JSONL log
once the turn ends. To capture every final reply automatically with zero tokens,
configure an end-of-turn `Stop` hook.

### 3. End-of-Turn Auto-Sync Hooks

When the user wants automatic incremental updates at the end of every turn in
Antigravity, Claude Code, or Codex CLI, read
[references/hook-setup.md](./references/hook-setup.md) and show the exact
config snippet for their platform before editing any settings file.
