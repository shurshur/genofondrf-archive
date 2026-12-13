#!/usr/bin/env python3
"""Rewrite internal URLs in a built Jekyll site to relative file paths.

The ZIM format expects links to be relative to the current document and not
to start with ``/``.  Jekyll's ``relative_url`` filter produces root-relative
URLs (``/assets/...``), so this script is run on the finished ``site/_site``
tree, after Jekyll and before ``zimwriterfs``.

It also handles pre-generated HTML pages (comments, dictionary, Q&A, authors)
and static CSS files, which a Jekyll template filter would not cover.

Usage:
    python3 relativize_site.py [SITE] [--report FILE] [--asset-map FILE]
                               [--check] [--strict]

``SITE`` defaults to ``site/_site``.  The script skips any element with a
``data-no-relativize`` attribute (and its descendants), which is used for
links that must stay absolute, such as the original-site link in an article
footer.
"""

from __future__ import annotations

import argparse
import html
import json
import posixpath
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

from bs4 import BeautifulSoup, Tag

ROOT = Path(__file__).resolve().parent
DEFAULT_SITE = ROOT / "site" / "_site"
DEFAULT_REPORT = ROOT / "relativize_report.txt"
DEFAULT_ASSET_MAP = ROOT / "asset_map.json"

INTERNAL_HOST_MARKERS = ("генофонд", "xn--c1acc6aafa1c")
SKIP_SCHEMES = {"mailto", "tel", "javascript", "data", "blob", "about", "zim", "file"}

# Attributes that contain a single URL.  ``srcset`` and ``style`` are handled
# separately because they can contain several URLs.
URL_ATTRS = [
    "href",
    "src",
    "poster",
    "action",
    "formaction",
    "data",
    "cite",
    "background",
    "longdesc",
    "xlink:href",
]

CSS_URL_RE = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE | re.DOTALL)
CSS_IMPORT_RE = re.compile(r"(@import\s+)(['\"])([^'\"]+)\2", re.IGNORECASE)
META_REFRESH_RE = re.compile(r"(url\s*=\s*)(['\"]?)([^\"';\s]+)\2", re.IGNORECASE)


@dataclass
class Report:
    files_seen: int = 0
    files_changed: int = 0
    urls_rewritten: int = 0
    protected_urls: int = 0
    external_urls: int = 0
    skipped_urls: int = 0
    unresolved: list[tuple[str, str, str]] = field(default_factory=list)

    def add_unresolved(self, file_rel: str, url: str, reason: str) -> None:
        self.unresolved.append((file_rel, url, reason))


class AssetMap:
    """Map original asset paths/URLs to files copied into site/assets."""

    def __init__(self, path: Path):
        self.images: dict[str, str] = {}
        self.files: dict[str, str] = {}
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"warning: cannot read asset map {path}: {exc}", file=sys.stderr)
            return
        self.images = {
            str(key): str(value)
            for key, value in (data.get("images") or {}).items()
        }
        self.files = {
            str(key): str(value)
            for key, value in (data.get("files") or {}).items()
        }

    def lookup(self, value: str | None) -> str | None:
        if not value:
            return None
        candidates = [value]
        stripped = value.lstrip("/")
        candidates.append(stripped)
        try:
            candidates.append(unquote(stripped))
        except Exception:
            pass
        for key in candidates:
            if key in self.images:
                return f"assets/images/{self.images[key]}"
            if key in self.files:
                return f"assets/files/{self.files[key]}"
        return None


def is_internal_host(host: str | None) -> bool:
    if not host:
        return False
    host = host.lower().rstrip(".")
    return any(marker in host for marker in INTERNAL_HOST_MARKERS)


def is_protected(tag: Tag) -> bool:
    current = tag
    while isinstance(current, Tag):
        if current.has_attr("data-no-relativize"):
            return True
        current = current.parent
    return False


def page_target_from_query(query: str, site_root: Path) -> str | None:
    """Resolve ?page_id=N to a local article/dictionary/comment/QA page."""
    if not query:
        return None
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key.lower() != "page_id" or not value.isdigit():
            continue
        for folder in ("articles", "dictionary", "comments", "qa", "authors"):
            candidate = f"{folder}/{value}.html"
            if (site_root / candidate).is_file():
                return candidate
    return None


def strip_page_id(query: str) -> str:
    params = [
        (key, value)
        for key, value in parse_qsl(query, keep_blank_values=True)
        if key.lower() != "page_id"
    ]
    return urlencode(params, doseq=True)


def make_relative(target: str, page_rel: str) -> str:
    page_dir = posixpath.dirname(page_rel) or "."
    result = posixpath.relpath(target, page_dir)
    return "index.html" if result == "." else result


def url_suffix(query: str, fragment: str) -> str:
    suffix = ""
    if query:
        suffix += "?" + query
    if fragment:
        suffix += "#" + fragment
    return suffix


def target_for_path(
    path: str,
    site_root: Path,
    asset_map: AssetMap,
    full_url: str | None = None,
) -> tuple[str, bool]:
    """Return (site-relative target, target_exists)."""
    if full_url:
        asset = asset_map.lookup(full_url)
        if asset:
            return asset, True

    if not path or path == "/":
        return "index.html", (site_root / "index.html").is_file()

    clean = path.lstrip("/")
    if not clean:
        return "index.html", (site_root / "index.html").is_file()

    asset = asset_map.lookup(clean)
    if asset:
        return asset, True

    if clean.endswith("/"):
        candidate = clean + "index.html"
        return candidate, (site_root / candidate).is_file()

    candidate_path = site_root / clean
    if candidate_path.is_dir():
        candidate = clean.rstrip("/") + "/index.html"
        return candidate, (site_root / candidate).is_file()
    if candidate_path.is_file():
        return clean, True
    return clean, False


def rewrite_internal_absolute(
    parts,
    raw: str,
    page_rel: str,
    site_root: Path,
    asset_map: AssetMap,
    report: Report,
) -> str:
    query = parts.query
    fragment = parts.fragment

    target = page_target_from_query(query, site_root)
    if target:
        query = strip_page_id(query)
        return make_relative(target, page_rel) + url_suffix(query, fragment)

    target, exists = target_for_path(
        parts.path, site_root, asset_map, full_url=raw
    )
    if not exists:
        report.add_unresolved(
            page_rel, raw, f"internal target not found: {target}"
        )
        # Keep the original absolute URL: it may be an intentional external
        # reference to the original site or to a resource not in the archive.
        return raw
    return make_relative(target, page_rel) + url_suffix(query, fragment)


def rewrite_root_relative(
    parts,
    raw: str,
    page_rel: str,
    site_root: Path,
    asset_map: AssetMap,
    report: Report,
) -> str:
    query = parts.query
    fragment = parts.fragment

    target = page_target_from_query(query, site_root)
    if target:
        query = strip_page_id(query)
        return make_relative(target, page_rel) + url_suffix(query, fragment)

    target, exists = target_for_path(parts.path, site_root, asset_map)
    if not exists:
        report.add_unresolved(
            page_rel, raw, f"root-relative target not found: {target}"
        )
    # Even if the target is missing, keep the link relative: the ZIM format
    # requirement forbids leading '/'.
    return make_relative(target, page_rel) + url_suffix(query, fragment)


def rewrite_relative(
    parts,
    raw: str,
    page_rel: str,
    site_root: Path,
    asset_map: AssetMap,
    report: Report,
) -> str:
    if not parts.path:
        # Query-only link: handle ?page_id=N specially and leave the rest.
        if parts.query:
            target = page_target_from_query(parts.query, site_root)
            if target:
                query = strip_page_id(parts.query)
                return make_relative(target, page_rel) + url_suffix(
                    query, parts.fragment
                )
        return raw

    page_dir = posixpath.dirname(page_rel) or "."
    target = posixpath.normpath(posixpath.join(page_dir, parts.path))
    if target == ".." or target.startswith("../"):
        # Link points outside the site root; leave it alone.
        return raw

    if target == ".":
        target = "index.html"
    elif parts.path.endswith("/") or (site_root / target).is_dir():
        target = target.rstrip("/") + "/index.html"

    # Normalize directory links to an explicit index.html.  File links are
    # already relative and are left untouched.
    if target == "index.html" or target.endswith("/index.html"):
        return make_relative(target, page_rel) + url_suffix(
            parts.query, parts.fragment
        )
    return raw


def rewrite_url(
    value: str,
    page_rel: str,
    site_root: Path,
    asset_map: AssetMap,
    report: Report,
) -> str:
    raw = value
    value = html.unescape(value).strip()
    if not value:
        return raw
    if value.startswith("#"):
        return raw
    if value.startswith("//"):
        report.external_urls += 1
        return raw

    parts = urlsplit(value)
    scheme = parts.scheme.lower()
    if scheme:
        if scheme in ("http", "https"):
            if not is_internal_host(parts.hostname):
                report.external_urls += 1
                return raw
            return rewrite_internal_absolute(
                parts, raw, page_rel, site_root, asset_map, report
            )
        report.skipped_urls += 1
        return raw

    if value.startswith("/"):
        return rewrite_root_relative(
            parts, raw, page_rel, site_root, asset_map, report
        )
    return rewrite_relative(parts, raw, page_rel, site_root, asset_map, report)


def rewrite_srcset(
    value: str,
    page_rel: str,
    site_root: Path,
    asset_map: AssetMap,
    report: Report,
) -> str:
    if value.strip().startswith("data:"):
        return value
    result = []
    for candidate in value.split(","):
        candidate = candidate.strip()
        if not candidate:
            continue
        bits = candidate.split()
        if not bits:
            continue
        url = bits[0]
        descriptor = " ".join(bits[1:])
        new_url = rewrite_url(url, page_rel, site_root, asset_map, report)
        result.append(new_url + (f" {descriptor}" if descriptor else ""))
    return ", ".join(result)


def rewrite_css_text(
    text: str,
    file_rel: str,
    site_root: Path,
    asset_map: AssetMap,
    report: Report,
) -> str:
    def url_repl(match: re.Match) -> str:
        quote = match.group(1) or ""
        value = match.group(2).strip()
        if not value or value.startswith(("data:", "#", "//")):
            return match.group(0)
        new_value = rewrite_url(value, file_rel, site_root, asset_map, report)
        return f"url({quote}{new_value}{quote})"

    text = CSS_URL_RE.sub(url_repl, text)

    def import_repl(match: re.Match) -> str:
        quote = match.group(2)
        value = match.group(3).strip()
        if not value or value.startswith(("data:", "#", "//")):
            return match.group(0)
        new_value = rewrite_url(value, file_rel, site_root, asset_map, report)
        return f"{match.group(1)}{quote}{new_value}{quote}"

    return CSS_IMPORT_RE.sub(import_repl, text)


def rewrite_meta_refresh(
    content: str,
    page_rel: str,
    site_root: Path,
    asset_map: AssetMap,
    report: Report,
) -> str:
    def repl(match: re.Match) -> str:
        quote = match.group(2)
        value = match.group(3)
        new_value = rewrite_url(value, page_rel, site_root, asset_map, report)
        return f"{match.group(1)}{quote}{new_value}{quote}"

    return META_REFRESH_RE.sub(repl, content)


def process_html(
    path: Path,
    site_root: Path,
    asset_map: AssetMap,
    report: Report,
    check: bool,
) -> None:
    rel = path.relative_to(site_root).as_posix()
    report.files_seen += 1
    text = path.read_text(encoding="utf-8", errors="ignore")
    soup = BeautifulSoup(text, "lxml")
    changed = False

    for tag in soup.find_all(True):
        protected = is_protected(tag)

        for attr in URL_ATTRS:
            if not tag.has_attr(attr):
                continue
            if protected:
                report.protected_urls += 1
                continue
            old = tag.get(attr)
            if not isinstance(old, str):
                continue
            new = rewrite_url(old, rel, site_root, asset_map, report)
            if new != old:
                tag[attr] = new
                report.urls_rewritten += 1
                changed = True

        if tag.has_attr("srcset"):
            if protected:
                report.protected_urls += 1
            else:
                old = tag.get("srcset") or ""
                new = rewrite_srcset(old, rel, site_root, asset_map, report)
                if new != old:
                    tag["srcset"] = new
                    report.urls_rewritten += 1
                    changed = True

        if tag.has_attr("style"):
            if protected:
                report.protected_urls += 1
            else:
                old = tag.get("style") or ""
                new = rewrite_css_text(old, rel, site_root, asset_map, report)
                if new != old:
                    tag["style"] = new
                    report.urls_rewritten += 1
                    changed = True

        if tag.name == "style":
            if protected:
                report.protected_urls += 1
            else:
                old = tag.string if tag.string is not None else tag.get_text()
                new = rewrite_css_text(old or "", rel, site_root, asset_map, report)
                if new != (old or ""):
                    tag.string = new
                    report.urls_rewritten += 1
                    changed = True

        if tag.name == "meta" and (tag.get("http-equiv") or "").lower() == "refresh":
            if protected:
                report.protected_urls += 1
            else:
                old = tag.get("content") or ""
                new = rewrite_meta_refresh(old, rel, site_root, asset_map, report)
                if new != old:
                    tag["content"] = new
                    report.urls_rewritten += 1
                    changed = True

    if changed:
        report.files_changed += 1
        if not check:
            path.write_text(str(soup), encoding="utf-8")


def process_css(
    path: Path,
    site_root: Path,
    asset_map: AssetMap,
    report: Report,
    check: bool,
) -> None:
    rel = path.relative_to(site_root).as_posix()
    report.files_seen += 1
    text = path.read_text(encoding="utf-8", errors="ignore")
    new_text = rewrite_css_text(text, rel, site_root, asset_map, report)
    if new_text != text:
        report.files_changed += 1
        if not check:
            path.write_text(new_text, encoding="utf-8")


def write_report(path: Path, site_root: Path, report: Report, check: bool) -> None:
    lines = [
        "Relativize report",
        f"site: {site_root}",
        f"mode: {'check (no files written)' if check else 'write'}",
        f"files seen: {report.files_seen}",
        f"files changed: {report.files_changed}",
        f"urls rewritten: {report.urls_rewritten}",
        f"protected urls skipped: {report.protected_urls}",
        f"external urls left: {report.external_urls}",
        f"skipped urls: {report.skipped_urls}",
        f"unresolved internal urls: {len(report.unresolved)}",
        "",
    ]
    for file_rel, url, reason in report.unresolved:
        lines.append(f"{file_rel}: {url} ({reason})")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Rewrite internal links in a built Jekyll site to relative paths."
    )
    parser.add_argument(
        "site",
        nargs="?",
        default=str(DEFAULT_SITE),
        help="built site directory (default: site/_site)",
    )
    parser.add_argument(
        "--report",
        default=str(DEFAULT_REPORT),
        help="report file (default: relativize_report.txt)",
    )
    parser.add_argument(
        "--asset-map",
        default=str(DEFAULT_ASSET_MAP),
        help="asset map generated by build_markdown_site.py",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="do not write files, only report",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit with status 1 if unresolved internal links remain",
    )
    args = parser.parse_args()

    site_root = Path(args.site).resolve()
    if not site_root.is_dir():
        print(f"site directory not found: {site_root}", file=sys.stderr)
        return 2

    asset_map = AssetMap(Path(args.asset_map))
    report = Report()

    html_files = sorted(site_root.rglob("*.html"))
    css_files = sorted(site_root.rglob("*.css"))

    for path in html_files:
        process_html(path, site_root, asset_map, report, args.check)
    for path in css_files:
        process_css(path, site_root, asset_map, report, args.check)

    report_path = Path(args.report)
    write_report(report_path, site_root, report, args.check)

    print(
        f"relativize: {report.files_seen} files, "
        f"{report.files_changed} changed, "
        f"{report.urls_rewritten} urls rewritten, "
        f"{len(report.unresolved)} unresolved"
    )
    if report.unresolved:
        print("first unresolved links:")
        for file_rel, url, reason in report.unresolved[:20]:
            print(f"  {file_rel}: {url} ({reason})")
    print(f"report: {report_path}")

    if args.strict and report.unresolved:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
