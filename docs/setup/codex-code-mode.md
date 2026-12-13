# Codex Code Mode (experimental)

Opt in with `ASDLC_CODE_MODE=1` when starting an ASDLC run. The runtime passes the Code Mode flags to its headless sessions.

## Prerequisites

1. Install a Codex CLI build supporting the `code_mode` and
   `code_mode_only` flags. Authenticate using the standard `codex` login.
2. The standalone `codex-code-mode-host` must be installed and functional;
   this is an experimental capability and not all public builds include it.
3. Python 3.10+ and this kit's Python runtime dependencies.

Check the local build:

```bash
codex --version
codex features list
command -v codex-code-mode-host
python -m pytest runtime/tests
```

Start an experimental run:

```bash
ASDLC_CODE_MODE=1 asdlc-runtime auth-api "Build an authentication API"
ASDLC_CODE_MODE=1 asdlc-runtime auth-api --approve
```

For interactive experimentation, enable both flags when launching Codex:

```bash
codex -c features.code_mode=true -c features.code_mode_only=true
```

Codex uses its default model unless a model override is explicitly set through
`ASDLC_CODEX_MODEL_<NODE>`, `ASDLC_CODEX_MODEL_SMART`, or
`ASDLC_CODEX_MODEL_WORKER` (or `ASDLC_CODEX_MODEL`). The
Claude models in agent Markdown frontmatter are intentionally not passed to
Codex.

## Safety and correctness

- Code Mode batches tool calls; it does not remove model reasoning or make all
  operations concurrent. Parallelize independent reads, not dependent writes.
- The runtime still enforces approval interrupts, test/validation commands,
  held-out acceptance checks and a finite fix loop.
- `codex exec` uses `read-only` or `workspace-write` sandboxing based
  on the agent's tool allowlist, with a non-interactive approval policy. No dangerous full-access flags are used.
- `.claude/hooks/` are Claude-specific. They do **not** enforce shell or file
  restrictions on Codex. Deploy a compatible Codex sandbox/host policy and
  check changes before approval.
- Codex JSONL reports input/output tokens, but generally does not supply an
  authoritative monetary cost. Cost is not reported as a verified Codex spend.
- Experimental features may not run on the currently installed Codex build.
  The runtime reports failure instead of silently switching agents.

Reference: https://github.com/openai/codex
