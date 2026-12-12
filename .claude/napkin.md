# Napkin
- Chained `a && b; c` in Bash: if `a` fails, `c` still runs in the wrong cwd. Use `set -e` or separate calls (frontend files once landed in repo root).
- BSD sed on macOS: avoid `sed -i` with `\n`; use python for edits.
- uvicorn re-raises SIGTERM after shutdown: cleanup belongs in the FastAPI lifespan, not in `finally` after `uvicorn.run`.
- The Bash safety hook pattern-matches destructive command text, even inside heredoc content. Do not write recursive-delete command strings into files; reword them.
