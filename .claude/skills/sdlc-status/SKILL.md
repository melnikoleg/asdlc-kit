---
name: sdlc-status
description: Show a saved ASDLC issue's status, or list saved issue names in Claude Code.
---

For an issue, run `asdlc-runtime <issue> --status` from the project root. Prefer `.asdlc-venv/bin/asdlc-runtime` if installed. Report the saved stage, last checkpoint and next action.

Without an issue, list the issue names from the existing `docs/*/STATE.json` mirrors. Use the runtime status command for current details.
