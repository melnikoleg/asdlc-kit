import pytest

from runtime.specifications import preflight
from runtime.tests.test_specifications import setup_contract


COMMAND = ("npx playwright test --config=docs/demo/specs/playwright.config.mjs "
           "--project=mobile")


def playwright_contract(tmp_path, command=COMMAND):
    docs, _ = setup_contract(tmp_path, command=command)
    (docs / "specs" / "playwright.config.mjs").write_text("export default {};\n")
    return docs


def test_playwright_config_is_valid(tmp_path):
    assert preflight(playwright_contract(tmp_path))[1] is None


@pytest.mark.parametrize("old,new", [
    ("docs/demo/specs", "docs/other/specs"),
    ("docs/demo/specs", "docs/demo/specs/../specs"),
    ("playwright.config.mjs", "missing.config.mjs"),
    ("--project=mobile", "--project=mobile$(whoami)"),
    ("--project=mobile", "--project=mobile --reporter=html"),
    ("--project=mobile", "--project=mobile; true"),
    ("--config=", "--config=/"),
    ("npx playwright test", "npx playwright install"),
])
def test_playwright_config_rejects_invalid_commands(tmp_path, old, new):
    assert preflight(playwright_contract(tmp_path, COMMAND.replace(old, new)))[1]


def test_playwright_config_rejects_symlink(tmp_path):
    docs = playwright_contract(tmp_path)
    config = docs / "specs" / "playwright.config.mjs"
    config.unlink()
    config.symlink_to(docs / "specs" / "check.py")
    assert preflight(docs)[1]
