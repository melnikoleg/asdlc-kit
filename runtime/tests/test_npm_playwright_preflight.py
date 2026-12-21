import pytest

from runtime.specifications import preflight
from runtime.tests.test_specifications import setup_contract


COMMAND = ("npm exec -- playwright test --config=docs/demo/specs/playwright.config.mjs "
           "wizard.spec.mjs --grep 'AC-1 '")


def contract(tmp_path, command=COMMAND, directory="."):
    docs, _ = setup_contract(tmp_path, command=command)
    specs = docs / "specs"
    (specs / "playwright.config.mjs").write_text(f'export default {{\n  testDir: "{directory}",\n}};\n')
    target = specs / directory
    target.mkdir(exist_ok=True, parents=True)
    (target / "wizard.spec.mjs").write_text("export {};\n")
    return docs


def test_npm_playwright_config_and_test_are_hashed(tmp_path):
    docs = contract(tmp_path, directory="nested")
    assert preflight(docs)[1] is None
    (docs / "specs" / "nested" / "wizard.spec.mjs").unlink()
    assert preflight(docs)[1]


@pytest.mark.parametrize("old,new", [
    ("docs/demo/specs", "docs/other/specs"),
    ("playwright.config.mjs", "../playwright.config.mjs"),
    ("wizard.spec.mjs", "../wizard.spec.mjs"),
    ("wizard.spec.mjs", "missing.spec.mjs"),
    ("--grep 'AC-1 '", "--reporter=html"),
    ("--grep 'AC-1 '", "--grep 'AC-1 ' --update-snapshots"),
    ("--grep 'AC-1 '", "--grep 'AC-1 '; true"),
    ("--grep 'AC-1 '", "--grep \"$(whoami)\""),
])
def test_npm_playwright_rejects_unsafe_commands(tmp_path, old, new):
    assert preflight(contract(tmp_path, COMMAND.replace(old, new)))[1]


def test_npm_playwright_rejects_unsafe_test_dir(tmp_path):
    docs = contract(tmp_path)
    config = docs / "specs" / "playwright.config.mjs"
    config.write_text('export default {\n  testDir: "../outside",\n};\n')
    assert preflight(docs)[1]
    config.write_text('export default {\n  testDir: ".",\n  testDir: process.env.OTHER,\n};\n')
    assert preflight(docs)[1]
