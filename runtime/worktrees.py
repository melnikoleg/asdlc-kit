"""Git checkout ownership for CLI and HTTP pipeline entry points."""

from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import fcntl
import os
from pathlib import Path
import shlex
import subprocess

from .state import validate_issue


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, check=False,
    )


def checkout_root(root):
    result = _git(root, "rev-parse", "--show-toplevel")
    return Path(result.stdout.strip()).resolve() if not result.returncode else None


def primary_checkout(root):
    listing = _git(root, "worktree", "list", "--porcelain", "-z")
    first = listing.stdout.split("\0", 1)[0]
    return Path(first.removeprefix("worktree ")).resolve() if first.startswith("worktree ") else root


def _location(root, issue):
    primary = primary_checkout(root)
    repo_id = sha256(os.fsencode(primary)).hexdigest()[:12]
    name = f"asdlc-{repo_id}-{validate_issue(issue)}"
    base = Path(os.environ.get("ASDLC_WORKTREE_ROOT") or Path.home() / ".codex" / "worktrees")
    return (base / name / primary.name).resolve(), f"codex/{name}"


@contextmanager
def issue_lock(config, issue):
    """Serialize mutations of one local issue across CLI and HTTP processes."""
    primary = primary_checkout(config.repo_root)
    common = _git(primary, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common.returncode:
        yield
        return
    lock_dir = Path(common.stdout.strip()) / "asdlc-locks"
    lock_dir.mkdir(exist_ok=True)
    with (lock_dir / validate_issue(issue)).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"pipeline {issue!r} is already running") from None
        yield


def start_checkout(config, issue, requested=None):
    root = config.repo_root
    primary = primary_checkout(root)
    owned, branch = _location(root, issue)
    if requested or (root != primary and root != owned):
        borrowed = Path(requested).resolve() if requested else root
        listing = _git(primary, "worktree", "list", "--porcelain", "-z")
        if borrowed == primary or f"worktree {borrowed}" not in listing.stdout.split("\0"):
            raise ValueError("the task checkout must be a linked worktree of this repository")
        branch_ref = _git(borrowed, "symbolic-ref", "--short", "HEAD").stdout.strip()
        if branch_ref.startswith("codex/asdlc-"):
            raise ValueError("use a Codex task worktree, not another runtime issue worktree")
        return replace(config, repo_root=borrowed), False
    if _git(primary, "rev-parse", "--is-inside-work-tree").returncode:
        return config, False
    if not owned.exists():
        owned.parent.mkdir(parents=True, exist_ok=True)
        has_branch = _git(primary, "show-ref", "--verify", f"refs/heads/{branch}").returncode == 0
        args = [str(owned), branch] if has_branch else ["-b", branch, str(owned), "HEAD"]
        result = _git(primary, "worktree", "add", *args)
        if result.returncode:
            raise RuntimeError(result.stderr.strip())
    registered = _git(primary, "worktree", "list", "--porcelain", "-z").stdout.split("\0")
    actual_branch = _git(owned, "symbolic-ref", "--short", "HEAD").stdout.strip()
    if f"worktree {owned}" not in registered or actual_branch != branch:
        raise RuntimeError(f"issue checkout is not the registered {branch} worktree: {owned}")
    return replace(config, repo_root=owned), True


def saved_checkout(config, state, *, require=True):
    path = state.get("worktree")
    if not path:
        return config
    root = Path(path)
    if require:
        listing = _git(primary_checkout(config.repo_root), "worktree", "list", "--porcelain", "-z")
        if not root.is_dir() or f"worktree {root}" not in listing.stdout.split("\0"):
            raise RuntimeError(f"saved issue worktree is unavailable: {root}")
    return replace(config, repo_root=root)


def cleanup_checkout(config, state, *, pending=False):
    """Remove a completed, merged, clean checkout owned by this runtime."""
    if pending or state.get("phase") != "done" or not state.get("owns_worktree"):
        return
    path = Path(state["worktree"])
    primary = primary_checkout(config.repo_root)
    if not path.is_dir() or path == primary:
        return
    _, branch = _location(primary, state["issue"])
    if _git(path, "symbolic-ref", "--short", "HEAD").stdout.strip() != branch:
        return
    head = _git(path, "rev-parse", "HEAD")
    if head.returncode:
        return
    # Check the repository's default branch, regardless of the current primary checkout branch.
    upstream = _git(primary, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD").stdout.strip()
    if upstream:
        refs = (upstream, f"refs/heads/{upstream.removeprefix('refs/remotes/origin/')}")
    else:
        refs = ("refs/remotes/origin/main", "refs/remotes/origin/master",
                "refs/heads/main", "refs/heads/master")
    if all(_git(primary, "merge-base", "--is-ancestor", head.stdout.strip(), ref).returncode
           for ref in refs):
        return
    dirty = _git(path, "status", "--porcelain", "--untracked-files=all")
    if not dirty.returncode and not dirty.stdout:
        _git(primary, "worktree", "remove", str(path))


def uncommitted_files(root):
    """Changed and untracked paths; a new issue worktree starts from HEAD without them."""
    return [line[3:] for line in _git(root, "status", "--porcelain").stdout.splitlines()]


def merge_steps(state):
    """Commands that take a finished issue into the primary checkout."""
    path = Path(state["worktree"]) if state.get("worktree") else None
    if not path or not path.is_dir():
        return []
    branch = _git(path, "symbolic-ref", "--short", "HEAD").stdout.strip()
    tree = shlex.quote(str(path))
    steps = [f"Worktree: {path}", f"Branch: {branch or 'detached HEAD'}"]
    if uncommitted_files(path):
        steps.append(f"Commit: git -C {tree} add -A && git -C {tree} commit -m {shlex.quote(state['issue'])}")
    if branch:
        primary = shlex.quote(str(primary_checkout(path)))
        steps.append(f"Merge: git -C {primary} merge {shlex.quote(branch)}")
    return steps
