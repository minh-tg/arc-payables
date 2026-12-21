import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = "https://github.com/minh-tg/arc-payables"

_spec = importlib.util.spec_from_file_location(
    "mkdocs_hooks", ROOT / "script" / "mkdocs_hooks.py"
)
hooks = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hooks)


def test_link_to_a_repository_file_becomes_a_github_url():
    out = hooks.rewrite_links(
        "See [the guard](../src/PaymentGuard.sol).", "how-it-works.md", REPO
    )
    assert out == f"See [the guard]({REPO}/blob/main/src/PaymentGuard.sol)."


def test_fragment_and_title_are_kept():
    md = '[w](../deploy/erpnext/README.md#writeback "Writeback")'
    out = hooks.rewrite_links(md, "erpnext.md", REPO)
    assert (
        out == f'[w]({REPO}/blob/main/deploy/erpnext/README.md#writeback "Writeback")'
    )


def test_links_inside_docs_are_left_to_mkdocs():
    md = "[a](testnet.md) [b](evidence/circle-settlement.json) ![c](images/x.png) [d](#top)"
    assert hooks.rewrite_links(md, "index.md", REPO) == md


def test_nested_page_resolves_against_its_own_folder():
    assert (
        hooks.rewrite_links("[a](../mainnet.md)", "evidence/notes.md", REPO)
        == "[a](../mainnet.md)"
    )
    out = hooks.rewrite_links("[b](../../HISTORY.md)", "evidence/notes.md", REPO)
    assert out == f"[b]({REPO}/blob/main/HISTORY.md)"


def test_absolute_urls_and_mail_links_are_left_alone():
    md = "[a](https://arc.io) [b](mailto:x@example.com) [c](/console/)"
    assert hooks.rewrite_links(md, "index.md", REPO) == md


def test_directory_link_uses_the_tree_view():
    out = hooks.rewrite_links("[deploy](../deploy/)", "index.md", REPO)
    assert out == f"[deploy]({REPO}/tree/main/deploy)"


def test_image_outside_docs_uses_the_raw_file():
    out = hooks.rewrite_links("![Arch](../assets/arch.png)", "index.md", REPO)
    assert out == f"![Arch]({REPO}/raw/main/assets/arch.png)"


def test_missing_repository_file_logs_a_warning_that_strict_counts(caplog):
    md = "[a](../src/PaymentGaurd.sol) [b](../HISTORY.md)"
    with caplog.at_level("WARNING", logger="mkdocs"):
        hooks.rewrite_links(
            md, "how-it-works.md", REPO, exists=lambda p: p == "HISTORY.md"
        )
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert warnings[0].name.startswith("mkdocs.")
    assert "../src/PaymentGaurd.sol" in warnings[0].getMessage()


def _warnings(caplog, markdown, page="index.md"):
    with caplog.at_level("WARNING", logger="mkdocs"):
        hooks.rewrite_links(markdown, page, REPO, exists=lambda p: True)
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]


def test_svg_image_outside_docs_warns(caplog):
    md = "![a](../assets/arch.svg) ![b](images/ok.svg) ![c](../a.png)"
    assert len(_warnings(caplog, md)) == 1


def test_raw_html_link_outside_docs_warns(caplog):
    md = '<img src="../assets/arch.png" width="600"> <a href="testnet.md">ok</a> <a href="https://x.io">ok</a>'
    messages = _warnings(caplog, md)
    assert len(messages) == 1 and "../assets/arch.png" in messages[0]
