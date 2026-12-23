"""Workspace fingerprints and role inputs shared by the SkillCache engine."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
from pathlib import Path


MAX_FILES = 5000
MAX_BYTES = 64 * 1024 * 1024
MAX_FILE_BYTES = 4 * 1024 * 1024
EXCLUDED_DIRS = frozenset({
    ".git", ".asdlc", ".asdlc-venv", ".venv", "venv",
    "node_modules", "dist", "build", "coverage", ".next",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
    ".idea", ".vscode",
})
# Skip only per-issue files produced by the SDLC. Source documentation such as
# docs/architecture.md and docs/design/*.md still invalidates the capsule.
GENERATED_DOC_MARKERS = frozenset({
    "STATE.json", "CODEBASE_CONTEXT.md", "PRD.md", "PLAN.md",
    "TEST_STRATEGY.md", "SPECIFICATIONS.md", "ACCEPTANCE.md",
    "IMPLEMENTATION.md", "REVIEW.md", "QA.md", "METRICS.json",
    "PRODUCTION_READINESS.md", "ESCALATION.md",
})


ROLE_INPUTS = {
    "planner": ("PRD.md",),
    "specification": ("PRD.md", "PLAN.md", "TEST_STRATEGY.md", "ADR.md"),
    "developer": ("PRD.md", "PLAN.md", "ADR.md", "TEST_STRATEGY.md",
                  "SPECIFICATIONS.md", "specs", "REVIEW.md", "QA.md"),
    "devops": ("PRD.md", "IMPLEMENTATION.md"),
}


# Cacheable roles never consume held-out checks or runtime state mirrors.
_excluded_names = shutil.ignore_patterns(
    *EXCLUDED_DIRS, ".env", ".env.*", "*.pem", "*.key", "secrets.*",
    ".aws", ".ssh", ".kube", ".docker", ".netrc", ".npmrc", ".pypirc",
    "id_rsa*", "id_ed25519*", "credentials", "kubeconfig", ".git-credentials",
    ".cp.sqlite*", "ACCEPTANCE.md", "STATE.json", "METRICS.json",
    "PRODUCTION_READINESS.md", "ESCALATION.md", ".sdlc-audit.log",
)


def _hash_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def workspace_fingerprint(root: Path, *, snapshot: Path | None = None,
                          role: str | None = None, session: Path | None = None) -> str | None:
    """Hash the actual source bytes and skill instructions, not just git HEAD.

    Refuse overly large or symlinked workspaces rather than cache a partial
    snapshot. When requested, copy the bytes hashed plus role-visible issue inputs.
    """
    if not root.is_dir() or root.is_symlink():
        return None
    root = root.resolve()
    h = hashlib.sha256(b"asdlc-source-v1\0")
    total = 0
    count = 0
    try:
        issue_dirs: set[str] = set()

        def raise_walk_error(error: OSError) -> None:
            raise error

        for current, dirs, files in os.walk(root, onerror=raise_walk_error):
            relative = Path(current).relative_to(root)
            ignored = _excluded_names(current, dirs + files)
            if session is not None and Path(current) == session.parent:
                # Python callers can store the executor checkpoint inside the source tree.
                ignored.update(session.name + suffix for suffix in ("", ".lock", ".lock-journal", ".outputs"))
                ignored.update(d for d in dirs if re.fullmatch(
                    re.escape(session.name) + r"\.outputs\.[0-9a-f]{32}", d
                ))
            dirs[:] = sorted(set(dirs) - ignored)
            if any((Path(current) / d).is_symlink() for d in dirs):
                return None
            if relative.parts == ("docs",):
                issue_dirs = {d for d in dirs if any(
                    (Path(current) / d / marker).exists() for marker in GENERATED_DOC_MARKERS
                )}
                if snapshot is None:
                    dirs[:] = [d for d in dirs if d not in issue_dirs]
            issue_doc = (len(relative.parts) >= 2 and relative.parts[0] == "docs"
                         and relative.parts[1] in issue_dirs)
            if issue_doc and len(relative.parts) == 2 and role is not None:
                inputs = ROLE_INPUTS.get(role, ())
                dirs[:] = [d for d in dirs if d in inputs]
                files = [f for f in files if f in inputs]
            if snapshot is not None:
                (snapshot / relative).mkdir(parents=True, exist_ok=True)
            for name in sorted(set(files) - ignored):
                path = Path(current) / name
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode):
                    return None
                count += 1
                total += info.st_size
                if info.st_size > MAX_FILE_BYTES or total > MAX_BYTES or count > MAX_FILES:
                    return None
                with path.open("rb") as stream:
                    if not os.path.samestat(info, os.fstat(stream.fileno())):
                        return None
                    data = stream.read(info.st_size + 1)
                if len(data) != info.st_size:
                    return None
                if snapshot is not None:
                    dest = snapshot / relative / name
                    dest.write_bytes(data)
                    dest.chmod(0o755 if info.st_mode & 0o111 else 0o644)
                if not issue_doc:
                    rel = (relative / name).as_posix().encode("utf-8")
                    h.update(len(rel).to_bytes(4, "big"))
                    h.update(rel)
                    h.update(hashlib.sha256(data).digest())
    except (OSError, UnicodeError, ValueError):
        return None
    return h.hexdigest()
