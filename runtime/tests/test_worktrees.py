from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shlex
import socket
import subprocess
import sys
from threading import Barrier, Event

import pytest

from runtime.config import load_config
from runtime.validation import run_command, running_app
from runtime.worktrees import cleanup_checkout, issue_lock, merge_steps, saved_checkout, start_checkout, uncommitted_files


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test")
    git(root, "commit", "--allow-empty", "-m", "base")
    monkeypatch.setenv("ASDLC_REPO_ROOT", str(root))
    monkeypatch.setenv("ASDLC_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    return root


def test_parallel_issue_worktrees_and_safe_cleanup(repo, monkeypatch):
    config = load_config()
    with ThreadPoolExecutor(2) as pool:
        a, b = list(pool.map(lambda issue: start_checkout(config, issue), ["issue-a", "issue-b"]))
    alpha, beta = a[0], b[0]
    assert a[1] and b[1] and alpha.repo_root != beta.repo_root
    assert start_checkout(config, "issue-a") == a
    assert alpha.sqlite_path == config.sqlite_path == beta.sqlite_path
    monkeypatch.setenv("ASDLC_REPO_ROOT", str(alpha.repo_root))
    assert load_config().sqlite_path == config.sqlite_path

    state = {"issue": "issue-a", "worktree": str(alpha.repo_root),
             "owns_worktree": True, "phase": "done"}
    assert saved_checkout(config, state) == alpha
    git(alpha.repo_root, "commit", "--allow-empty", "-m", "feature")
    cleanup_checkout(config, state)
    assert alpha.repo_root.exists()
    git(repo, "merge", "--ff-only", git(alpha.repo_root, "branch", "--show-current"))
    dirty = alpha.repo_root / "local"
    dirty.touch()
    cleanup_checkout(config, state)
    assert dirty.exists()
    dirty.unlink()
    cleanup_checkout(config, state, pending=True)
    assert alpha.repo_root.exists()
    cleanup_checkout(config, state)
    assert not alpha.repo_root.exists()
    assert beta.repo_root.exists()


def test_borrow_task_checkout_and_serialize_issue(repo, tmp_path, monkeypatch):
    config = load_config()
    checkout = tmp_path / "codex"
    git(repo, "worktree", "add", "--detach", str(checkout))
    monkeypatch.setenv("ASDLC_REPO_ROOT", str(checkout))
    borrowed, owns = start_checkout(load_config(), "task")
    assert borrowed.repo_root == checkout and not owns
    assert start_checkout(config, "task", str(checkout)) == (borrowed, owns)
    with pytest.raises(ValueError, match="linked worktree"):
        start_checkout(config, "task", str(tmp_path))
    with issue_lock(config, "task"):
        with pytest.raises(RuntimeError, match="already running"):
            with issue_lock(borrowed, "task"):
                pytest.fail("the same issue ran concurrently")
        with issue_lock(borrowed, "other"):
            pass


def test_parallel_apps_keep_ports_and_writable_data_separate(tmp_path):
    start = (
        f'exec {shlex.quote(sys.executable)} -m http.server "$ASDLC_TEST_PORT" '
        '--bind 127.0.0.1 --directory "$ASDLC_TEST_DATA_DIR"'
    )
    strategy = {"Start": [start], "Healthcheck": ["http://127.0.0.1:$ASDLC_TEST_PORT/"]}
    ready, failed_closed = Barrier(2, timeout=15), Event()

    def exercise(label):
        with running_app(strategy, tmp_path, start_timeout=10) as env:
            directory = Path(env["ASDLC_TEST_DATA_DIR"])
            port = int(env["ASDLC_TEST_PORT"])
            (directory / "identity").write_text(label)
            ready.wait()
            if label == "fail":
                assert run_command("exit 7", tmp_path, env=env)["exit_code"] == 7
            else:
                assert failed_closed.wait(10)
                result = run_command('curl -fsS "http://127.0.0.1:$ASDLC_TEST_PORT/identity"',
                                     tmp_path, env=env)
                assert result["output"] == label
        assert not directory.exists()
        with pytest.raises(OSError):
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                pass
        if label == "fail":
            failed_closed.set()
        return port

    with ThreadPoolExecutor(2) as pool:
        assert len(set(pool.map(exercise, ["fail", "pass"]))) == 2

    with running_app({}, tmp_path) as env:
        assert "ASDLC_TEST_PORT" not in env
        assert Path(env["ASDLC_TEST_DATA_DIR"]).is_dir()


def test_uncommitted_files_and_merge_steps(repo):
    config = load_config()
    (repo / "draft.txt").touch()
    assert uncommitted_files(repo) == ["draft.txt"]
    checkout, _ = start_checkout(config, "steps")
    assert not (checkout.repo_root / "draft.txt").exists()

    state = {"issue": "steps", "worktree": str(checkout.repo_root)}
    (checkout.repo_root / "feature.txt").touch()
    commands = [step.split(": ", 1)[1] for step in merge_steps(state) if step.startswith(("Commit", "Merge"))]
    assert len(commands) == 2
    for command in commands:
        subprocess.run(command, shell=True, check=True, capture_output=True)
    assert (repo / "feature.txt").is_file()
    assert [step for step in merge_steps(state) if step.startswith("Commit")] == []
    assert merge_steps({"issue": "none"}) == []
