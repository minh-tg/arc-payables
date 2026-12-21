"""The docs-site link hook. Needs the docs dependency group: uv run --group docs pytest."""

import importlib.util
from pathlib import Path

import pytest

markdown = pytest.importorskip("markdown")

ROOT = Path(__file__).resolve().parents[1]
REPO = "https://github.com/minh-tg/arc-payables"

_spec = importlib.util.spec_from_file_location(
    "mkdocs_hooks", ROOT / "script" / "mkdocs_hooks.py"
)
hooks = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hooks)


def render(text, page="how-it-works.md", exists=lambda p: True):
    ext = hooks.RepoLinksExtension()
    ext.page.update(src=page, repo_url=REPO, exists=exists)
    return markdown.Markdown(extensions=[ext, "pymdownx.superfences"]).convert(text)


def warnings(caplog, text, **kwargs):
    with caplog.at_level("WARNING", logger="mkdocs"):
        render(text, **kwargs)
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and r.name.startswith("mkdocs.")
    ]


def test_link_to_a_repository_file_becomes_a_github_url():
    html = render("See [the guard](../src/PaymentGuard.sol).")
    assert f'href="{REPO}/blob/main/src/PaymentGuard.sol"' in html


def test_fragment_query_and_title_are_kept():
    html = render('[w](../deploy/erpnext/README.md?plain=1#writeback "Writeback")')
    assert f'href="{REPO}/blob/main/deploy/erpnext/README.md?plain=1#writeback"' in html
    assert 'title="Writeback"' in html


def test_every_commonmark_link_form_is_rewritten():
    for text in ("[h](<../HISTORY.md>)", "[h](../HISTORY.md 'History')"):
        assert f'href="{REPO}/blob/main/HISTORY.md"' in render(text), text


def test_a_title_python_markdown_does_not_parse_fails_the_build(caplog):
    # Python-Markdown reads "(History)" as part of the path, so the file check fails loudly.
    text = "[h](../HISTORY.md (History))"
    assert len(warnings(caplog, text, exists=lambda p: p == "HISTORY.md")) == 1


def test_percent_encoded_path_is_checked_decoded_and_linked_encoded():
    seen = []
    html = render("[f](../My%20File.md)", exists=lambda p: seen.append(p) or True)
    assert seen == ["My File.md"]
    assert f'href="{REPO}/blob/main/My%20File.md"' in html


def test_links_inside_docs_root_relative_and_absolute_are_left_alone():
    text = "[a](testnet.md) [b](evidence/x.json) [c](#top) [d](/console/) [e](https://arc.io)"
    assert REPO not in render(text, page="index.md")


def test_nested_page_resolves_against_its_own_folder():
    assert REPO not in render("[a](../mainnet.md)", page="evidence/notes.md")
    assert f"{REPO}/blob/main/HISTORY.md" in render(
        "[b](../../HISTORY.md)", page="evidence/notes.md"
    )


def test_directory_link_uses_the_tree_view():
    assert f'href="{REPO}/tree/main/deploy"' in render(
        "[deploy](../deploy/)", page="index.md"
    )


def test_image_outside_docs_uses_the_raw_file():
    assert f'src="{REPO}/raw/main/assets/arch.png"' in render(
        "![Arch](../assets/arch.png)"
    )


def test_code_is_not_rewritten_or_checked(caplog):
    text = 'Write `[a](../nope.md)` like this:\n\n```html\n<img src="../assets/logo.png">\n[b](../nope.md)\n```\n'
    assert warnings(caplog, text, exists=lambda p: False) == []
    assert REPO not in render(text)


def test_missing_repository_file_warns(caplog):
    text = "[a](../src/PaymentGaurd.sol) [b](../HISTORY.md)"
    messages = warnings(caplog, text, exists=lambda p: p == "HISTORY.md")
    assert len(messages) == 1 and "../src/PaymentGaurd.sol" in messages[0]


def test_svg_image_outside_docs_warns(caplog):
    assert (
        len(
            warnings(
                caplog, "![a](../assets/arch.svg) ![b](images/ok.svg) ![c](../a.png)"
            )
        )
        == 1
    )


def test_raw_html_link_outside_docs_warns(caplog):
    text = (
        '<img src="../assets/arch.png" width="600">\n\n'
        'Inline <a href="../HISTORY.md">x</a> and <a href="testnet.md">y</a>.'
    )
    messages = warnings(caplog, text)
    assert len(messages) == 2
    assert "../assets/arch.png" in messages[0] and "../HISTORY.md" in messages[1]


def test_backslash_escape_in_the_target_is_decoded():
    seen = []
    html = render(r"[a](../foo\_bar.md)", exists=lambda p: seen.append(p) or True)
    assert seen == ["foo_bar.md"]
    assert f'href="{REPO}/blob/main/foo_bar.md"' in html
