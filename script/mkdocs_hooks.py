"""MkDocs hooks for the documentation site.

Pages under docs/ link to files elsewhere in the repository, such as ../deploy/arc-payables/README.md
or ../src/PaymentGuard.sol. Those links work on GitHub but point outside the site, so the build
rewrites each one to the file on GitHub. Links that stay inside docs/ are left to MkDocs.
"""

from __future__ import annotations

import posixpath
import re

# An inline link or image target: ](target) or ](target "title"). Code spans and blocks are not
# excluded; a docs page that shows a relative link inside code would have it rewritten too.
_INLINE = re.compile(r"(\]\()([^)\s]+)((?:\s+\"[^\"]*\")?\))")
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def outside_docs_url(
    target: str, page_src: str, repo_url: str, branch: str = "main"
) -> str | None:
    """Return the GitHub URL for a link that leaves docs/, or None to leave it alone.

    page_src is the page's path inside docs/ (for example "how-it-works.md").
    """
    if not target or target.startswith(("#", "/")) or _SCHEME.match(target):
        return None
    path, sep, fragment = target.partition("#")
    joined = posixpath.normpath(
        posixpath.join("docs", posixpath.dirname(page_src), path)
    )
    if joined == "docs" or joined.startswith("docs/"):
        return None
    if joined.startswith("../") or joined == "..":
        return None  # leaves the repository; nothing on GitHub to point at
    kind = "tree" if path.endswith("/") or joined == "." else "blob"
    url = f"{repo_url.rstrip('/')}/{kind}/{branch}/{'' if joined == '.' else joined}"
    return url + sep + fragment


def rewrite_links(markdown: str, page_src: str, repo_url: str) -> str:
    def replace(match: re.Match[str]) -> str:
        url = outside_docs_url(match.group(2), page_src, repo_url)
        return match.group(0) if url is None else match.group(1) + url + match.group(3)

    return _INLINE.sub(replace, markdown)


def on_page_markdown(markdown, page, config, files):
    return rewrite_links(markdown, page.file.src_uri, config["repo_url"])
