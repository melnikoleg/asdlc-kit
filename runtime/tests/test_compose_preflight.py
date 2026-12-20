import pytest

from runtime.specifications import preflight
from runtime.tests.test_specifications import setup_contract


COMMAND = ('bash scripts/asdlc-test-app.sh compose run --build --rm -v '
           '"$PWD/docs/demo/specs:/specs:ro" integration python -m pytest '
           '-c /app/src/pyproject.toml /specs/test_storage_failure.py -q')


def compose_contract(tmp_path, command=COMMAND):
    docs, _ = setup_contract(tmp_path, command=command)
    (docs / "specs" / "test_storage_failure.py").write_text("assert True\n")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "asdlc-test-app.sh").write_text("exit 0\n")
    return docs


def test_readonly_compose_mount_is_valid(tmp_path):
    assert preflight(compose_contract(tmp_path))[1] is None


@pytest.mark.parametrize("old,new", [
    ("docs/demo/specs", "docs/other/specs"),
    ("docs/demo/specs", "docs/demo/specs/../specs"),
    ("/specs:ro", "/specs:rw"),
    ("/specs:ro", "/other:ro"),
    ("test_storage_failure.py", "missing.py"),
    ("integration python", "other python"),
    ("python -m pytest", "python -c evil"),
    ("scripts/asdlc-test-app.sh", "scripts/other.sh"),
    ('"$PWD/', "'$PWD/"),
    (" -q", " -q && true"),
])
def test_invalid_compose_mount_is_rejected(tmp_path, old, new):
    assert preflight(compose_contract(tmp_path, COMMAND.replace(old, new)))[1]


def test_compose_requires_real_script_and_target(tmp_path):
    docs = compose_contract(tmp_path)
    script = tmp_path / "scripts" / "asdlc-test-app.sh"
    script.unlink()
    assert preflight(docs)[1]
    script.symlink_to(docs / "specs" / "check.py")
    assert preflight(docs)[1]
    script.unlink()
    script.write_text("exit 0\n")
    (docs / "specs" / "test_storage_failure.py").unlink()
    assert preflight(docs)[1]
