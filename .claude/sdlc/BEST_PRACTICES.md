# Agentic SDLC Best Practices

## Three Pillars That Prevent Collapse
1. Spec-First: no implementation without approved PRD + PLAN + executable specs
2. Evidence Required: IMPLEMENTATION.md must contain REAL command output
3. Adversarial Review: reviewer and held-out acceptance are independent of the developer

## Anti-Patterns This Kit Prevents
- Vague untestable ACs (product-agent rules enforce binary criteria)
- Fabricated evidence (validate-artifact-schema hook requires real output blocks)
- Infinite fix loops (max 3 fix rounds, then escalate)
- Sensitive file exposure (block-secret-writes hook)
- Destructive shell commands (block-destructive hook)

## Model Strategy
- Opus 4.8: product, planner, specification, reviewer (high-stakes decisions)
- Sonnet 4.6: acceptance, developer, qa, devops (high-volume execution)

## Extending
Add agent: create .claude/agents/{name}-agent.md, wire it into the relevant skill,
add its artifact to the CLAUDE.md table, add a schema check to validate-artifact-schema.sh.

## Deliberately Kept Simple
- State lives in the runtime (LangGraph checkpoint); docs/{issue}/STATE.json is a read-only mirror.
- DevOps (Docker/CI) is opt-in via /sdlc-deploy, not run on every feature.
- One source of truth per guardrail (hooks), not duplicated in permissions.
