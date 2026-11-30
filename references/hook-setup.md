# End-of-Turn Auto-Sync Hook Setup (Antigravity, Claude Code & Codex CLI)

All three tools support an end-of-turn `Stop` hook that passes session metadata
on `stdin` as JSON. Running `export_transcript.py --hook` in a `Stop` hook:

- Captures the final assistant reply of every turn automatically (including
  Claude Code and Codex `last_assistant_message` payloads when JSONL flushing
  lags slightly).
- Uses **0 LLM tokens** (pure local Python streaming I/O).
- Updates the same session's Markdown block in place (atomic write; no-op when
  unchanged).
- Guards against recursive hook loops (`stop_hook_active` / `continuationActive`)
  and exits cleanly so a hook error never interrupts your session.

Replace `~/zoo/skills/conversation-export` below if you installed the skill at
a different path.

## Opt-In Tip for Global Hooks (`--only-if-docs-local`)

- For **project-scoped hooks** (inside `.agents/hooks.json`,
  `.claude/settings.json`, or `.codex/config.toml`), omit `--only-if-docs-local`
  if you always want that repo to sync into `./docs.local/transcripts/`.
- For **global hooks** (under `~/.gemini/config/`, `~/.claude/`, or
  `~/.codex/`), include `--only-if-docs-local` so auto-sync runs ONLY inside
  projects where you already created a `docs.local/` directory.
- To accumulate all sessions of a project into one shared file instead of one
  file per session, add `--output ./docs.local/transcripts/project-log.md`.

## 1. Antigravity (`.agents/hooks.json` or `~/.gemini/config/hooks.json`)

Antigravity passes `conversationId`, `transcriptPath`, `workspacePaths`, and
`cwd` on `stdin`, and expects `{}` on `stdout` to let the turn stop normally.
`export_transcript.py --hook` automatically upgrades `transcript.jsonl` to its
sibling `transcript_full.jsonl` when present.

```json
{
  "conversation-export-sync": {
    "enabled": true,
    "Stop": [
      {
        "type": "command",
        "command": "python3 ~/zoo/skills/conversation-export/scripts/export_transcript.py --hook --platform antigravity --only-if-docs-local",
        "timeout": 15
      }
    ]
  }
}
```

## 2. Claude Code (`.claude/settings.json` or `~/.claude/settings.json`)

Claude Code passes `session_id`, `transcript_path`, `cwd`, `stop_hook_active`,
and `last_assistant_message` on `stdin`.

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "python3 ~/zoo/skills/conversation-export/scripts/export_transcript.py --hook --platform claude --only-if-docs-local"
          }
        ]
      }
    ]
  }
}
```

## 3. Codex CLI (`.codex/config.toml` or `~/.codex/config.toml`)

Modern Codex lifecycle hooks use `[features] hooks = true` and `[[hooks.Stop]]`
(passing JSON on `stdin` with `cwd` and `last_assistant_message`).

```toml
[features]
hooks = true

[[hooks.Stop]]
[[hooks.Stop.hooks]]
type = "command"
command = "python3 ~/zoo/skills/conversation-export/scripts/export_transcript.py --hook --platform codex --only-if-docs-local"
```

If using an older Codex CLI build that relies on legacy top-level `notify`:

```toml
notify = [
  "python3",
  "~/zoo/skills/conversation-export/scripts/export_transcript.py",
  "--hook",
  "--platform",
  "codex",
  "--only-if-docs-local",
  "--hook-payload-arg"
]
```

## 4. Platform Log Locations (For Manual / Terminal Runs)

- **Antigravity**:
  `~/.gemini/antigravity/brain/<conversation-id>/.system_generated/logs/transcript_full.jsonl`
  (CLI uses `antigravity-cli/`, IDE uses `antigravity-ide/`).
- **Claude Code**:
  `~/.claude/projects/<encoded-cwd>/<session-id>.jsonl`
- **Codex CLI**:
  `~/.codex/sessions/YYYY/MM/DD/rollout-<timestamp>-<session-id>.jsonl`
