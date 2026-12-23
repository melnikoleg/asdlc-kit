# Agentic SDLC Kit

Run a full SDLC cycle on request from Codex or Claude Code. One LangGraph runtime plans the work, pauses for human approval, validates the implementation and runs independent acceptance checks.

## Install

From your project root, run `bash /path/to/asdlc-kit/install.sh`. You need Python 3.10+ and the authenticated CLI for the client you use (`codex` or `claude`) on PATH. The installer places the runtime in `.asdlc-venv` and installs the project commands.

## Start in chat

- **Codex** — `$asdlc Add CSV export for orders`
- **Claude Code** — `/factory Add CSV export for orders`

The chat shows one line per acceptance criterion and links to the plan. Specs marked `⚠` pass before any code exists, so check those first. Answer yes to start implementation. At the end the chat gives the branch and the commands to merge it. Commit files the feature needs before starting, because each issue runs in a worktree created from `HEAD`. Ask for the saved status by issue name. If the run stopped, fix the cause and ask to retry the same issue. If Codex requests permission to launch the runtime, approve the specific command in chat.

The plan includes validation and the test strategy. An independent agent prepares held-out acceptance checks before approval. The runtime keeps those checks out of the developer prompt and runs them after review. Executable public specifications are on by default and frozen at approval. Use `--no-specs` for small changes.

## Automation

Run the same runtime from the project root:

```bash
.asdlc-venv/bin/asdlc-runtime order-export "Add CSV export for orders" --provider codex
.asdlc-venv/bin/asdlc-runtime order-export --status
.asdlc-venv/bin/asdlc-runtime order-export --approve
.asdlc-venv/bin/asdlc-runtime order-export --resume  # after a crash
.asdlc-venv/bin/asdlc-runtime order-export --retry   # after fixing what stopped the run
```

Use `--provider claude` on a new issue to select Claude. A saved issue retains its provider. See [runtime reference](runtime/README.md) and [provider routing](docs/providers.md).

## Optional

- [Executable specifications](docs/specifications-mode.md)
- [Experimental Code Mode setup](docs/setup/codex-code-mode.md)
- [Experimental SkillCache](docs/skill-cache.md)
- [Apache 2.0 license](LICENSE)
