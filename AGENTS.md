# AGENTS.md

## All agents

These rules apply to every agent working in this repository, including Droid, Claude Code, Codex, and Cursor.

- Never read, open, search, quote, summarize, or use the contents of `NOTES.md`. It holds the user's private notes. Don't run commands such as `cat`, `grep`, `rg`, `head`, `tail`, `less`, or `sed` on it, and don't include it in searches or context. If a search or listing turns it up, skip it.
- Don't create copies of `NOTES.md`, move it, or remove it from `.gitignore`.
- When asked to review code, follow `REVIEW.md`. Never review a change you authored in the same session.
- Never use the owner's real channels (their Telegram chat, email) for testing without asking first. Use the fake Telegram client (`FakeTelegram` in `tests/aoa_helpers.py`) by default.

## Droid (Factory) only

This section is for Factory Droid only. Claude Code, Codex, and other agents must ignore it.

- At session start, run `rex skill show` and follow it.
- Droid manages `NOTES.md` for the user. When the user asks to add a note, append it from the shell (for example `cat >> NOTES.md <<'NOTE'`) without reading the file. Create the file if it's missing, and keep it gitignored. Read it only when the user explicitly asks.
