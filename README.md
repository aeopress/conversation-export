# conversation-export

![conversation-export incremental archive pipeline](./assets/readme-hero.png)

`conversation-export` is a skill and standalone Python script for Google Antigravity, Claude Code, and OpenAI Codex CLI. It reads local JSONL session logs directly from disk and writes or updates a Markdown archive under `./docs.local/transcripts/` without loading the conversation into the model context.

## What it exports

Long coding sessions often hit automatic context compaction, which turns earlier dialogue into a lossy summary. This script streams the raw local transcript file instead and preserves the complete record across compaction boundaries:

- Verbatim user prompts and visible assistant replies with local timestamps (default `+08:00`).
- A session summary of every file created or edited, with turn numbers.
- Per-turn actions and evidence: modified files, shell commands with exit codes and short output tails, subagent and swarm results (including Antigravity `BROWSER_HOST_FACTS`), web searches, artifact paths, and compaction markers.
- A turn index at the top of each session block so a reader or a new agent session can jump to a specific turn instead of reading the full archive.

Because the script parses JSONL line by line and skips large internal snapshots, it processes multi-megabyte Claude Code and Codex session files in a fraction of a second and uses zero LLM tokens.

## Supported platforms

| Platform | Source transcript location | End-of-turn auto-sync hook |
| --- | --- | --- |
| Antigravity | `~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript_full.jsonl` | `.agents/hooks.json` (`Stop`) |
| Claude Code | `~/.claude/projects/<encoded-cwd>/<session-id>.jsonl` | `.claude/settings.json` (`hooks.Stop`) |
| Codex CLI | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` | `.codex/config.toml` (`[[hooks.Stop]]` or `notify`) |

When the Antigravity `Stop` hook passes `transcript.jsonl`, the script automatically reads the sibling `transcript_full.jsonl` file if it exists. On Claude Code and Codex `Stop` hooks, the script also checks `last_assistant_message` in the hook payload so a final reply is captured even if the JSONL file has not finished flushing.

## Installation

Clone the repository into a local skills folder and symlink it into the global skill roots you use:

```bash
git clone https://github.com/aeopress/conversation-export.git ~/zoo/skills/conversation-export

mkdir -p ~/.agents/skills ~/.gemini/config/skills ~/.claude/skills
ln -sfn ~/zoo/skills/conversation-export ~/.agents/skills/conversation-export
ln -sfn ~/zoo/skills/conversation-export ~/.gemini/config/skills/conversation-export
ln -sfn ~/zoo/skills/conversation-export ~/.claude/skills/conversation-export
```

## Usage

You can ask an agent to run `conversation-export` in chat, or run the script directly from a terminal:

```bash
# Export the current Antigravity conversation by ID
python3 ~/zoo/skills/conversation-export/scripts/export_transcript.py \
  --platform antigravity \
  --conversation-id "<conversation-id>" \
  --cwd .

# Export the newest Claude Code or Codex session for the current repo
python3 ~/zoo/skills/conversation-export/scripts/export_transcript.py --platform claude --cwd .
python3 ~/zoo/skills/conversation-export/scripts/export_transcript.py --platform codex --cwd .

# Accumulate multiple sessions into one topic file
python3 ~/zoo/skills/conversation-export/scripts/export_transcript.py \
  --platform antigravity \
  --conversation-id "<conversation-id>" \
  --output ./docs.local/transcripts/project-log.md

# Export verbatim User and Assistant dialogue only (omit Actions and evidence)
python3 ~/zoo/skills/conversation-export/scripts/export_transcript.py --input /path/to/session.jsonl --clean-only

# Run built-in self-test
python3 ~/zoo/skills/conversation-export/scripts/export_transcript.py --selftest
```

### In-place updates and multi-session append

Each session is wrapped in HTML comment markers storing its `session_id`, `platform`, and cursor. Running the script again for the same session against the same Markdown file updates that session block in place atomically, or skips writing when nothing changed. Pointing a new session at the same `--output` path appends a new session block at the end of the file without touching earlier sessions.

### Safety checks

- Secret redaction: common credentials in shell commands and tool output tails (`Bearer` tokens, `sk-`, `AIza`, `ghp_`, `github_pat_`, `xoxb-`, and `API_KEY=` / `TOKEN=` / `SECRET=` / `PASSWORD=` assignments) are replaced with `[REDACTED]`.
- Git ignore check: before writing under `./docs.local/`, the script checks whether `docs.local/` is ignored by Git and warns if it is not. Pass `--ensure-gitignore` to append `docs.local/` to `.gitignore` automatically.

### Automatic sync at the end of each turn

See [references/hook-setup.md](./references/hook-setup.md) for copy-pasteable `Stop` hook configurations for Antigravity, Claude Code, and Codex CLI. For global hooks, pass `--only-if-docs-local` so auto-sync runs only inside repositories that already contain a `docs.local/` directory.

## Repository layout

```text
conversation-export/
├── README.md
├── SKILL.md
├── references/
│   └── hook-setup.md
└── scripts/
    └── export_transcript.py
```

## Requirements

Python 3.11 or later using the standard library only. No third-party packages are required.
