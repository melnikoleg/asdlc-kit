import asyncio
import multiprocessing
from pathlib import Path
from types import SimpleNamespace
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from runtime.checkpoint import open_checkpointer


class State(TypedDict):
    count: int


def graph_for(saver):
    async def step(state):
        await asyncio.sleep(0.005)
        return {"count": state["count"] + 1}

    graph = StateGraph(State)
    graph.add_node("first", step)
    graph.add_node("second", step)
    graph.add_edge(START, "first")
    graph.add_edge("first", "second")
    graph.add_edge("second", END)
    return graph.compile(checkpointer=saver)


def worker(path, issue, ready):
    async def run():
        config = SimpleNamespace(checkpoint_backend="sqlite", sqlite_path=Path(path))
        async with open_checkpointer(config) as saver:
            graph = graph_for(saver)
            result = await graph.ainvoke({"count": 0}, {"configurable": {"thread_id": issue}})
            assert result["count"] == 2

    ready.wait(20)
    asyncio.run(run())


def test_parallel_processes_initialize_and_commit(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    path = tmp_path / "checkpoints.sqlite"
    processes = [ctx.Process(target=worker, args=(str(path), f"issue-{i}", ready))
                 for i in range(4)]
    for process in processes:
        process.start()
    ready.set()
    for process in processes:
        process.join(30)
        if process.is_alive():
            process.terminate()
            process.join()
        assert process.exitcode == 0

    async def verify():
        config = SimpleNamespace(checkpoint_backend="sqlite", sqlite_path=path)
        async with open_checkpointer(config) as saver:
            graph = graph_for(saver)
            for i in range(4):
                snapshot = await graph.aget_state({"configurable": {"thread_id": f"issue-{i}"}})
                assert snapshot.values["count"] == 2
                assert not snapshot.next
                history = [s async for s in graph.aget_state_history(
                    {"configurable": {"thread_id": f"issue-{i}"}})]
                assert len(history) >= 3

    asyncio.run(verify())


def test_existing_shared_checkpoint_remains_readable(tmp_path):
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    async def run():
        path = tmp_path / "existing.sqlite"
        thread = {"configurable": {"thread_id": "legacy"}}
        async with AsyncSqliteSaver.from_conn_string(str(path)) as saver:
            await graph_for(saver).ainvoke({"count": 0}, thread)
        config = SimpleNamespace(checkpoint_backend="sqlite", sqlite_path=path)
        async with open_checkpointer(config) as saver:
            snapshot = await graph_for(saver).aget_state(thread)
            assert snapshot.values["count"] == 2

    asyncio.run(run())
