import fcntl
from contextlib import contextmanager

import pytest

from runtime import validation


def test_app_lock_covers_start_and_cleanup(tmp_path, monkeypatch):
    path = tmp_path / "app.lock"
    monkeypatch.setenv("ASDLC_APP_LOCK", str(path))
    events = []

    def check_locked(event):
        with path.open("a") as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        events.append(event)

    @contextmanager
    def app(*args):
        check_locked("start")
        try:
            yield
        finally:
            check_locked("stop")

    @contextmanager
    def test_env(start_app):
        yield {}

    monkeypatch.setattr(validation, "_test_env", test_env)
    monkeypatch.setattr(validation, "_running_app", app)
    with pytest.raises(RuntimeError):
        with validation.running_app({"Start": ["app"]}, tmp_path):
            check_locked("check")
            raise RuntimeError()

    assert events == ["start", "check", "stop"]
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_no_app_does_not_acquire_lock(tmp_path, monkeypatch):
    path = tmp_path / "app.lock"
    monkeypatch.setenv("ASDLC_APP_LOCK", str(path))
    with validation.running_app({}, tmp_path):
        assert not path.exists()
