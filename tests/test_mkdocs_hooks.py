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
