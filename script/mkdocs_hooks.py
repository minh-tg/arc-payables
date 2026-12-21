"""MkDocs hooks for the documentation site.

Pages under docs/ link to files elsewhere in the repository, such as ../deploy/arc-payables/README.md
or ../src/PaymentGuard.sol. Those links work on GitHub but point outside the site, so the build
rewrites each one to the file on GitHub. Links that stay inside docs/ are left to MkDocs.

The rewrite works on the parsed page: a Markdown tree processor sees each <a> and <img> after
Python-Markdown has read the link, and before MkDocs checks it. Code spans and blocks are never
links, and every CommonMark link form arrives already parsed. Raw HTML is not parsed into the
tree, so an <a href> or <img src> in it that leaves docs/ is reported instead of rewritten.
"""

from __future__ import annotations

import logging
import posixpath
import re
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import markdown
from markdown.extensions import Extension
from markdown.treeprocessors import Treeprocessor, UnescapeTreeprocessor

# Under the mkdocs logger, so mkdocs build --strict counts these warnings and fails.
log = logging.getLogger("mkdocs.hooks.links")

_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def repo_path(target: str, page_src: str) -> str | None:
    """Return the repository path a link leaves docs/ for, or None to leave the link alone.

    page_src is the page's path inside docs/ (for example "how-it-works.md"). The repository root
    is returned as ".". A root-relative target ("/x") is left alone; mkdocs.yml warns about it.
    """
    if not target or target.startswith(("#", "/")) or _SCHEME.match(target):
        return None
    path = unquote(urlsplit(target).path)
    if not path:
        return None  # only a query or a fragment
    joined = posixpath.normpath(
        posixpath.join("docs", posixpath.dirname(page_src), path)
    )
    if joined == "docs" or joined.startswith("docs/"):
        return None
    if joined == ".." or joined.startswith("../"):
        return None  # leaves the repository; MkDocs reports it as not found
    return joined


def github_url(
    target: str,
    page_src: str,
    repo_url: str,
    *,
    image: bool = False,
    exists: Callable[[str], bool] | None = None,
    branch: str = "main",
) -> str | None:
    """Return the GitHub URL for a link that leaves docs/, or None to leave it alone.

    An image gets the raw file, which a browser can show; a link gets GitHub's file view. Logs a
    warning when exists() says the file is missing, or for an SVG image, which GitHub serves as
    text/plain.
    """
    joined = repo_path(target, page_src)
    if joined is None:
        return None
    if exists is not None and not exists(joined):
        log.warning(
            "Doc file '%s' links to '%s', which is not in the repository.",
            page_src,
            target,
        )
    if image and joined.lower().endswith(".svg"):
        log.warning(
            "Doc file '%s' shows '%s' from outside docs/; copy the SVG into docs/.",
            page_src,
            target,
        )
    split = urlsplit(target)
    if image:
        kind = "raw"
    elif split.path.endswith("/") or joined == ".":
        kind = "tree"
    else:
        kind = "blob"
    url = f"{repo_url.rstrip('/')}/{kind}/{branch}/{'' if joined == '.' else quote(joined)}"
    if split.query:
        url += "?" + split.query
    if split.fragment:
        url += "#" + split.fragment
    return url


class _HtmlTargets(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.targets: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if value and name in ("href", "src"):
                self.targets.append(value)


class _RepoLinks(Treeprocessor):
    def __init__(self, md: markdown.Markdown, page: dict) -> None:
        super().__init__(md)
        self.page = page

    def run(self, root):
        src, repo_url, exists = (
            self.page["src"],
            self.page["repo_url"],
            self.page["exists"],
        )
        # Backslash escapes are still placeholders until 'unescape' (0) runs, so decode them first.
        unescape = UnescapeTreeprocessor(self.md).unescape
        for el in root.iter():
            attr = {"a": "href", "img": "src"}.get(el.tag)
            if attr and el.get(attr):
                url = github_url(
                    unescape(el.get(attr)),
                    src,
                    repo_url,
                    image=el.tag == "img",
                    exists=exists,
                )
                if url is not None:
                    el.set(attr, url)
        # Raw HTML, block and inline, waits in the stash as text. Highlighted code is escaped there,
        # so only real tags are found.
        for block in self.md.htmlStash.rawHtmlBlocks:
            if isinstance(block, str):
                parser = _HtmlTargets()
                parser.feed(block)
                for target in parser.targets:
                    if repo_path(target, src) is not None:
                        log.warning(
                            "Doc file '%s' has an HTML link to '%s' outside docs/; use a Markdown link.",
                            src,
                            target,
                        )


class RepoLinksExtension(Extension):
    """Rewrite links that leave docs/ for the page named in self.page."""

    def __init__(self) -> None:
        super().__init__()
        self.page: dict = {"src": "", "repo_url": "", "exists": None}

    def extendMarkdown(self, md: markdown.Markdown) -> None:
        # After 'inline' (20) builds the links, before MkDocs' 'relpath' (0) checks them.
        md.treeprocessors.register(_RepoLinks(md, self.page), "repo_links", 3)


_EXTENSION = RepoLinksExtension()


def on_config(config):
    config.markdown_extensions.append(_EXTENSION)
    return config


def on_page_markdown(markdown, page, config, files):
    # MkDocs renders one page at a time, right after this event.
    root = Path(config.config_file_path).parent
    _EXTENSION.page.update(
        src=page.file.src_uri,
        repo_url=config["repo_url"],
        exists=lambda p: (root / p).exists(),
    )
    return markdown
