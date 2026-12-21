"""MkDocs hooks for the documentation site.

Pages under docs/ link to files elsewhere in the repository, such as ../deploy/arc-payables/README.md
or ../src/PaymentGuard.sol. Those links work on GitHub but point outside the site, so the build
rewrites each one to the file on GitHub. Links that stay inside docs/ are left to MkDocs.
"""

from __future__ import annotations

import logging
import posixpath
import re
from collections.abc import Callable
from pathlib import Path

# Under the mkdocs logger, so mkdocs build --strict counts these warnings and fails.
log = logging.getLogger("mkdocs.hooks.links")

# An inline link or image: [text](target) or ![alt](target "title"). Code spans and blocks are not
# excluded; a docs page that shows a relative link inside code would have it rewritten too. Link
# text containing brackets is not matched, so such a link is left to MkDocs, which reports a target
# outside docs/ as not found.
_INLINE = re.compile(r"(!?)(\[[^\[\]]*\]\()([^)\s]+)((?:\s+\"[^\"]*\")?\))")
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
# A raw HTML link or image target, which the rewrite does not touch and MkDocs does not check.
_HTML_ATTR = re.compile(r"""\b(?:href|src)\s*=\s*["']([^"']+)["']""")


def repo_path(target: str, page_src: str) -> str | None:
    """Return the repository path a link leaves docs/ for, or None to leave the link alone.

    page_src is the page's path inside docs/ (for example "how-it-works.md"). The repository root
    is returned as ".". A root-relative target ("/x") is left alone; mkdocs.yml warns about it.
    """
    if not target or target.startswith(("#", "/")) or _SCHEME.match(target):
        return None
    path = target.partition("#")[0]
    joined = posixpath.normpath(
        posixpath.join("docs", posixpath.dirname(page_src), path)
    )
    if joined == "docs" or joined.startswith("docs/"):
        return None
    if joined == ".." or joined.startswith("../"):
        return None  # leaves the repository; MkDocs reports it as not found
    return joined


def outside_docs_url(
    target: str,
    page_src: str,
    repo_url: str,
    *,
    image: bool = False,
    branch: str = "main",
) -> str | None:
    """Return the GitHub URL for a link that leaves docs/, or None to leave it alone.

    An image gets the raw file, which a browser can show; a link gets GitHub's file view.
    """
    joined = repo_path(target, page_src)
    if joined is None:
        return None
    path, sep, fragment = target.partition("#")
    if image:
        kind = "raw"
    elif path.endswith("/") or joined == ".":
        kind = "tree"
    else:
        kind = "blob"
    url = f"{repo_url.rstrip('/')}/{kind}/{branch}/{'' if joined == '.' else joined}"
    return url + sep + fragment


def rewrite_links(
    markdown: str,
    page_src: str,
    repo_url: str,
    exists: Callable[[str], bool] | None = None,
) -> str:
    """Rewrite each link that leaves docs/; warn when exists() says its file is missing."""

    def replace(match: re.Match[str]) -> str:
        bang, opening, target, closing = match.groups()
        url = outside_docs_url(target, page_src, repo_url, image=bool(bang))
        if url is None:
            return match.group(0)
        joined = repo_path(target, page_src)
        if exists is not None and joined is not None and not exists(joined):
            log.warning(
                "Doc file '%s' links to '%s', which is not in the repository.",
                page_src,
                target,
            )
        if bang and joined is not None and joined.lower().endswith(".svg"):
            # GitHub serves raw SVG as text/plain, which a browser will not show in <img>.
            log.warning(
                "Doc file '%s' shows '%s' from outside docs/; copy the SVG into docs/.",
                page_src,
                target,
            )
        return bang + opening + url + closing

    for target in _HTML_ATTR.findall(markdown):
        if repo_path(target, page_src) is not None:
            log.warning(
                "Doc file '%s' has an HTML link to '%s' outside docs/; use a Markdown link.",
                page_src,
                target,
            )
    return _INLINE.sub(replace, markdown)


def on_page_markdown(markdown, page, config, files):
    root = Path(config.config_file_path).parent
    return rewrite_links(
        markdown,
        page.file.src_uri,
        config["repo_url"],
        exists=lambda p: (root / p).exists(),
    )
