"""Explicit recovery of stopped pipelines; ``retry`` picks the path from saved state."""

from .specifications import SPEC_INVALID, contract_sha256


async def retry(graph, snapshot, docs, max_iterations):
    """Continue a stopped run from the stage that failed. Each path checks its own guards."""
    state = snapshot.values
    if snapshot.next:
        return await refresh_spec_preflight(graph, snapshot, docs)
    if state.get("planning_error"):
        return await retry_planning(graph, snapshot)
    if state.get("spec_error"):
        if state.get("spec_status") in ("NEEDS_FIX", "FAILED"):
            return await retry_spec_author(graph, snapshot)
        frozen = state.get("spec_retry_hash")
        revised = bool(frozen) and contract_sha256(docs) != frozen
        return await retry_spec_preflight(graph, snapshot, docs, revise=revised)
    if state.get("phase") != "escalated" or not state.get("approved") or state.get("acceptance"):
        raise ValueError("nothing to retry; start a new issue")
    failed = [r for r in state.get("validation", {}).values() if not r.get("passed")]
    if failed and all(_infrastructure_failure(r) for r in failed):
        return await retry_validation(graph, snapshot, docs)
    return await retry_review(graph, snapshot, docs, max_iterations)


async def retry_planning(graph, snapshot):
    """Rerun the planning agent that stopped the run, then continue to approval."""
    state = snapshot.values
    if snapshot.next or state.get("phase") != "escalated" or state.get("approved"):
        raise ValueError("pipeline is not eligible for planning retry")
    verdicts = state.get("verdicts", {})
    # Resume after the stage before the failed one, so its normal edge leads there.
    if verdicts.get("product") != "APPROVED":
        previous = "__start__"
    elif verdicts.get("planner") != "APPROVED":
        previous = "product"
    else:
        previous = "spec_preflight"  # the acceptance author records no verdict
    updated = await graph.aupdate_state(snapshot.config, {"planning_error": None}, as_node=previous)
    return await graph.ainvoke(None, updated)


async def retry_spec_author(graph, snapshot):
    state = snapshot.values
    if (snapshot.next or state.get("phase") != "escalated" or not state.get("specs")
            or not state.get("spec_error") or snapshot.metadata.get("source") != "loop"):
        raise ValueError("pipeline is not eligible for specification author retry")

    author_failed = False
    saw_preflight = False
    thread = {"configurable": {"thread_id": snapshot.config["configurable"]["thread_id"]}}
    async for past in graph.aget_state_history(thread):
        if (set(past.next) & {"acceptance", "approval", "developer", "validate", "reviewer",
                              "qa", "devops", "aggregate", "acceptance_gate", "readiness"}
                or past.values.get("approved") or past.values.get("iteration", 0)
                or past.values.get("base_sha") or past.values.get("validation")
                or past.values.get("acceptance") or past.values.get("phase") == "done"):
            raise ValueError("pipeline has already reached approval or implementation")
        if not saw_preflight and past.next == ("spec_preflight",):
            saw_preflight = True
            values = past.values
            author_failed = (
                past.metadata.get("source") == "loop" and values.get("phase") == "specification"
                and values.get("spec_error") in ("specification-agent returned NEEDS_FIX",
                                                 "specification-agent returned FAILED")
            )
    if not author_failed:
        raise ValueError("checkpoint history does not show a failed specification author")

    # Route through the existing planner edge so a crash resumes at the author.
    updated = await graph.aupdate_state(
        snapshot.config, {"spec_error": None, "spec_hash": None, "spec_retry_hash": None},
        as_node="planner",
    )
    return await graph.ainvoke(None, updated)


async def retry_spec_preflight(graph, snapshot, docs, *, revise=False):
    state = snapshot.values
    if (snapshot.next or state.get("phase") != "escalated" or not state.get("specs")
            or not state.get("spec_error") or state.get("spec_hash")
            or state.get("approved") or state.get("iteration", 0) or state.get("base_sha")):
        raise ValueError("pipeline is not eligible for specification preflight retry")

    preflight_failed = False
    author_completed = False
    thread = {"configurable": {"thread_id": snapshot.config["configurable"]["thread_id"]}}
    async for past in graph.aget_state_history(thread):
        if (set(past.next) & {"acceptance", "approval", "developer", "validate", "reviewer",
                              "qa", "devops", "aggregate", "acceptance_gate", "readiness"}
                or past.values.get("approved")):
            raise ValueError("pipeline has already reached approval or implementation")
        if "spec_preflight" in past.next and past.values.get("spec_error"):
            raise ValueError("specification author failed; preflight retry is unavailable")
        if (past.next == ("spec_preflight",) and past.values.get("phase") == "specification"
                and not past.values.get("spec_error")):
            author_completed = True
        if (past.next == ("escalate",) and past.values.get("phase") == "spec_preflight"
                and past.values.get("spec_error") and past.values.get("spec_hash") is None):
            preflight_failed = True

    if not preflight_failed or not author_completed:
        raise ValueError("checkpoint history does not show a failed specification preflight")
    digest = contract_sha256(docs)
    if revise:
        from .specifications import preflight

        if not state.get("spec_retry_hash") or digest == state["spec_retry_hash"]:
            raise ValueError("a changed, fingerprinted specification contract is required")
        checked, error = preflight(docs)
        if error or checked != digest:
            raise ValueError(f"specification preflight failed: {error or 'contract changed'}")
    elif state.get("spec_retry_hash") and digest != state["spec_retry_hash"]:
        raise ValueError("specification contract changed since failed preflight")

    # Route along the existing edge without rerunning the specification author.
    updated = await graph.aupdate_state(snapshot.config, {"spec_error": None, "spec_retry_hash": digest},
                                        as_node="specification")
    return await graph.ainvoke(None, updated)


def _infrastructure_failure(result):
    output = result.get("output", "")
    if result.get("exit_code") == 127:
        return any(line.strip() in (
            "/bin/sh: python: command not found", "/bin/sh: python: not found",
            "/bin/sh: python3: command not found", "/bin/sh: python3: not found",
        ) for line in output.splitlines())
    return (result.get("command") == SPEC_INVALID and "app exited early" in output
            and "ghcr.io/" in output and "DeadlineExceeded" in output)


async def retry_validation(graph, snapshot, docs):
    state = snapshot.values
    if (snapshot.next or state.get("phase") != "escalated" or not state.get("approved")
            or not state.get("base_sha") or not state.get("specs") or state.get("acceptance")):
        raise ValueError("pipeline is not eligible for validation retry")
    failed = [r for r in state.get("validation", {}).values() if not r.get("passed")]
    if not failed or not all(_infrastructure_failure(r) for r in failed):
        raise ValueError("validation failure is not a recognized infrastructure failure")
    if not state.get("spec_hash") or contract_sha256(docs) != state["spec_hash"]:
        raise ValueError("approved specification contract changed")

    from .state import review_agents

    # Revalidate and require fresh reviews of the current implementation.
    updated = await graph.aupdate_state(
        snapshot.config, {"failing_agents": list(review_agents(state))}, as_node="developer",
    )
    return await graph.ainvoke(None, updated)


async def retry_review(graph, snapshot, docs, max_iterations):
    from .nodes.validate import NON_RETRYABLE_CHECKS
    from .state import review_agents
    from .validation import all_passed

    state = snapshot.values
    reviewers = review_agents(state)
    failing = state.get("failing_agents", [])
    verdicts = state.get("verdicts", {})
    validation = state.get("validation", {})
    review_failure = (all_passed(validation) and bool(failing)
                      and set(failing).issubset(reviewers)
                      and all(verdicts.get(agent) in ("NEEDS_FIX", "FAILED") for agent in failing))
    developer_failure = False
    if failing == ["developer"] and validation and not NON_RETRYABLE_CHECKS.intersection(validation):
        failed = [r for r in validation.values() if not r.get("passed")]
        developer_failure = bool(failed) and all(
            r.get("exit_code") == 1 and r.get("command") and r.get("output")
            and r.get("stage") in ("validation", "specification", "e2e")
            and not _infrastructure_failure(r) for r in failed
        )
    if (snapshot.next or state.get("phase") != "escalated" or not state.get("approved")
            or not state.get("base_sha") or not state.get("specs") or state.get("acceptance")
            or state.get("review_retry_used") or state.get("iteration", 0) <= max_iterations
            or not (review_failure or developer_failure)):
        raise ValueError("pipeline is not eligible for review retry")
    if not state.get("spec_hash") or contract_sha256(docs) != state["spec_hash"]:
        raise ValueError("approved specification contract changed")

    if developer_failure:
        thread = {"configurable": {"thread_id": snapshot.config["configurable"]["thread_id"]}}
        async for past in graph.aget_state_history(thread):
            if (past.next == ("aggregate",)
                    and all(past.values.get("verdicts", {}).get(agent) in ("APPROVED", "NEEDS_FIX", "FAILED")
                            for agent in reviewers)):
                break
        else:
            raise ValueError("checkpoint history does not show prior review and QA")

    # The exhausted iteration count permits one pass through the normal gates.
    update = {"review_retry_used": True,
              "failing_agents": (["developer"] if developer_failure else []) + list(reviewers),
              "verdicts": {agent: "NEEDS_FIX" for agent in reviewers}}
    updated = await graph.aupdate_state(snapshot.config, update, as_node="approval")
    return await graph.ainvoke(None, updated)


async def refresh_spec_preflight(graph, snapshot, docs):
    from .specifications import preflight

    state = snapshot.values
    if state.get("phase") == "escalated" and state.get("spec_error") and not state.get("spec_hash"):
        return await retry_spec_preflight(graph, snapshot, docs, revise=True)
    if (snapshot.next != ("approval",) or not any(task.interrupts for task in snapshot.tasks)
            or not state.get("specs") or not state.get("spec_hash")
            or state.get("approved") or state.get("base_sha") or state.get("iteration", 0)
            or state.get("validation") or state.get("acceptance")):
        raise ValueError("pipeline is not paused for specification approval")

    thread = {"configurable": {"thread_id": snapshot.config["configurable"]["thread_id"]}}
    async for past in graph.aget_state_history(thread):
        if (past.values.get("approved") or past.values.get("base_sha")
                or past.values.get("iteration", 0) or past.values.get("validation")
                or past.values.get("acceptance")
                or set(past.next) & {"developer", "validate", "reviewer", "qa", "devops",
                                     "aggregate", "acceptance_gate", "readiness"}):
            raise ValueError("pipeline has already reached implementation")

    digest, error = preflight(docs)
    if error:
        raise ValueError(f"specification preflight failed: {error}")
    if digest == state["spec_hash"]:
        raise ValueError("specification contract has not changed")

    updated = await graph.aupdate_state(
        snapshot.config, {"spec_hash": None, "spec_error": None, "spec_retry_hash": digest},
        as_node="specification",
    )
    return await graph.ainvoke(None, updated)
