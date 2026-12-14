#!/usr/bin/env python3
"""Build a Jekyll/GitHub Pages compatible Markdown site from articles_json.

The script creates ./site with:

  * one Markdown file per extracted article (site/articles/<page_id>.md)
  * article/category front matter usable by Jekyll and similar generators
  * a layout in the spirit of the original Genofond site
  * left/right navigation, breadcrumbs
  * copied local images used by the articles, including large originals
  * copied PDF, audio and other files from library, uploads and _hosts
  * category listing pages and paginated comment pages

Cross-links to other articles are rewritten to the corresponding Markdown
site page; links to local images and files are rewritten to copied assets.
Links to pages that were not extracted are either kept as original-site links
or unwrapped, so the generated site has no links to local archive filenames.
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import html2text
import yaml
from bs4 import BeautifulSoup, NavigableString

ROOT = Path(__file__).resolve().parent
ARTICLES_JSON = ROOT / "articles_json"
PUBLIC = ROOT / "public"
CAPTURES = PUBLIC / ".wayback-state" / "captures.jsonl"
RECOVERED = ROOT / "recovered_pdf"
RESTORED = ROOT / "restored"
ORIG = ROOT / "orig" / "xn--c1acc6aafa1c.xn--p1ai"
SITE = ROOT / "site"
OVERRIDES = ROOT / "overrides"
MEDIA_ROOTS = ([ORIG] if ORIG.exists() else []) + [PUBLIC, RECOVERED, RESTORED]

INTERNAL_HOST_MARKERS = ("xn--c1acc6aafa1c", "генофонд")
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".tif", ".tiff"}
COMMENTS_PER_PAGE = 100

TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}
for _c in "abcdefghijklmnopqrstuvwxyz0123456789":
    TRANSLIT[_c] = _c
TRANSLIT.update({_c.upper(): _v for _c, _v in list(TRANSLIT.items())})


def clean_ws(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value.replace("\xa0", " ")).strip()


def slugify(value: str, max_len: int = 70) -> str:
    out = []
    for ch in value:
        if ch in TRANSLIT:
            out.append(TRANSLIT[ch])
        elif ch.isalnum():
            out.append(ch)
        else:
            out.append("-")
    s = re.sub(r"-+", "-", "".join(out)).strip("-").lower()
    if len(s) > max_len:
        s = s[:max_len].rstrip("-")
    return s or "section"


def safe_asset_name(path: str, used: dict[str, str]) -> str:
    base = unquote(Path(path).name)
    stem, ext = os.path.splitext(base)
    if not stem:
        stem = "image"
    stem = slugify(stem, max_len=90) or "image"
    ext = re.sub(r"[^A-Za-z0-9.]+", "", ext.lower())
    if ext not in IMAGE_EXTS and ext:
        # Keep unusual image extensions only if they look harmless.
        ext = ".img"
    name = stem + ext
    if name in used and used[name] != path:
        digest = hashlib.sha1(path.encode("utf-8")).hexdigest()[:8]
        name = f"{stem}-{digest}{ext}"
    used[name] = path
    return name


def safe_file_name(path: str, used: dict[str, str]) -> str:
    base = unquote(Path(path).name)
    stem, ext = os.path.splitext(base)
    if not stem:
        stem = "file"
    stem = slugify(stem, max_len=90) or "file"
    ext = re.sub(r"[^A-Za-z0-9.]+", "", ext.lower())
    name = stem + ext
    if name in used and used[name] != path:
        digest = hashlib.sha1(path.encode("utf-8")).hexdigest()[:8]
        name = f"{stem}-{digest}{ext}"
    used[name] = path
    return name


def file_digest(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def copy_if_needed(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        if dest.exists() and dest.stat().st_size == src.stat().st_size:
            return
    except OSError:
        pass
    if dest.exists():
        dest.unlink()
    shutil.copy2(src, dest)


def canonical_url_key(url: str) -> tuple[str, str] | None:
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    return host, unquote(parsed.path)


def sniff_image_ext(path: Path) -> str | None:
    try:
        with open(path, "rb") as f:
            head = f.read(256)
    except OSError:
        return None
    if head.startswith(b"\xff\xd8"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return ".webp"
    if head.startswith(b"BM"):
        return ".bmp"
    low = head.lower()
    if b"<svg" in low:
        return ".svg"
    return None


def normalize_local_path(value: str) -> str | None:
    if not value:
        return None
    value = html.unescape(value).strip()
    value = value.replace("\\", "/")
    value = value.split("#", 1)[0].split("?", 1)[0]
    value = unquote(value).replace("\xa0", " ")
    value = value.strip().strip("'\"")
    value = re.sub(r"^(?:\./|/)+", "", value)
    # Some old links contain a malformed prefix like " http_/генофонд.рф/".
    m = re.search(r"(index(?:__q_[0-9a-f]+)?\.html)$", value)
    if m:
        return m.group(1)
    if value.startswith(("http://", "https://")):
        return None
    return value or None


def is_internal_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(marker in host for marker in INTERNAL_HOST_MARKERS)


def local_path_from_url(url: str) -> str | None:
    url = html.unescape(url).strip()
    if url.startswith(("http://", "https://")):
        if not is_internal_url(url):
            return None
        parsed = urlparse(url)
        return normalize_local_path(parsed.path)
    return normalize_local_path(url)


def parse_page_id_from_url(url: str) -> int | None:
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    query = parse_qs(parsed.query, keep_blank_values=True)
    for key, values in query.items():
        norm = re.sub(r"[\s_-]+", "", key).lower()
        if norm in {"pageid", "p"} and values:
            m = re.match(r"\s*(\d+)", values[0])
            if m:
                return int(m.group(1))
    # query could be unparsable/percent-encoded
    m = re.search(r"(?i)(?:page[_ -]?id|p)=(\d+)", unquote(parsed.query))
    return int(m.group(1)) if m else None


def resolve_local_file(path: str | None, image_only: bool = False) -> tuple[Path, str] | None:
    """Return (absolute file, path relative to public) for a local archive path."""
    if not path:
        return None
    path = normalize_local_path(path)
    if not path:
        return None
    candidates = [path]
    if path.lower().endswith(".html"):
        candidates.insert(0, path[:-5])
    for candidate in candidates:
        for root in MEDIA_ROOTS:
            abs_path = root / candidate
            if not abs_path.is_file():
                continue
            ext = abs_path.suffix.lower()
            if ext == ".html":
                continue
            if image_only:
                if ext in IMAGE_EXTS:
                    return abs_path, candidate
                if not ext and sniff_image_ext(abs_path):
                    return abs_path, candidate
                continue
            return abs_path, candidate
    return None


def load_local_page_map() -> dict[str, dict]:
    """Map flattened local archive paths to the original URL/page_id."""
    result: dict[str, dict] = {}

    def add(local_path: str, original: str, timestamp: str) -> None:
        if not local_path or not original:
            return
        pid = parse_page_id_from_url(original)
        current = result.get(local_path)
        if current is None or timestamp > current.get("timestamp", ""):
            result[local_path] = {
                "original": original,
                "page_id": pid,
                "timestamp": timestamp,
            }

    if CAPTURES.exists():
        with open(CAPTURES, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                local_path = row.get("local_path")
                record = row.get("record") or {}
                add(local_path, record.get("original", ""), record.get("timestamp", ""))

    # Supplement with the comment at the top of every saved HTML file.  This
    # covers files that may not be present in captures.jsonl.
    header_re = re.compile(r"<!--\s*Archived from Wayback Machine:\s*(\S+)\s*-->")
    wb_re = re.compile(r"^https?://web\.archive\.org/web/(\d{14})(?:[a-z_]*)?/(.*)$", re.I)
    for path in PUBLIC.glob("*.html"):
        if path.name in result:
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                head = f.read(4096)
        except OSError:
            continue
        m = header_re.search(head)
        if not m:
            continue
        wm = wb_re.match(m.group(1))
        if not wm:
            continue
        add(path.name, wm.group(2), wm.group(1))

    return result


def load_url_to_local_map() -> dict:
    """Map original external URLs to downloaded local archive files."""
    result: dict = {}
    if not CAPTURES.exists():
        return result
    with open(CAPTURES, "r", encoding="utf-8") as f:
        for line in f:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            local_path = row.get("local_path")
            record = row.get("record") or {}
            original = record.get("original", "")
            if not local_path or not original:
                continue
            if not (PUBLIC / local_path).is_file():
                continue
            result[original] = local_path
            key = canonical_url_key(original)
            if key:
                result[key] = local_path
    return result


def resolve_reference(value: str, url_to_local: dict, image_only: bool = False):
    """Resolve a local path or archived external URL to a file on disk."""
    value = html.unescape(value or "").strip()
    if not value:
        return None
    if (
        len(value) > 2000
        or value.startswith(("data:", "image/", "application/"))
        or "base64," in value[:100]
    ):
        return None
    if value.startswith(("http://", "https://")):
        if is_internal_url(value):
            return resolve_local_file(local_path_from_url(value), image_only=image_only)
        local_path = url_to_local.get(value)
        if local_path is None:
            key = canonical_url_key(value)
            if key:
                local_path = url_to_local.get(key)
        if local_path:
            return resolve_local_file(local_path, image_only=image_only)
        return None
    return resolve_local_file(value, image_only=image_only)


def make_html2text() -> html2text.HTML2Text:
    h = html2text.HTML2Text()
    h.body_width = 0
    h.unicode_snob = True
    h.ignore_links = False
    h.ignore_images = False
    h.ignore_tables = False
    h.protect_links = False
    h.single_line_break = False
    h.skip_internal_links = False
    h.use_automatic_links = True
    return h


def fix_markdown(md: str) -> str:
    md = md.replace("\r\n", "\n").replace("\r", "\n")
    md = re.sub(r"[ \t]+\n", "\n", md)
    md = re.sub(r"\n{3,}", "\n\n", md)
    md = re.sub(r"(?m)^\s*(\*{3,}|-{3,}|_{3,})\s*$", "", md)
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip() + "\n"


INLINE_FORMAT_TAGS = ["strong", "b", "em", "i"]
LIST_DOT_TOKEN = "\ue000"
LIST_START_TOKEN_PREFIX = "GENOFONDLISTSTART"


def _ws_only(value: str) -> bool:
    return not value.replace("\xa0", " ").strip()


BLOCK_TAGS = [
    "p", "div", "table", "ul", "ol", "blockquote", "pre",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "section", "article", "aside", "header", "footer",
    "figure", "figcaption", "hr",
]


def normalize_span_wrappers(soup: BeautifulSoup) -> None:
    """Unwrap inline ``<span>`` wrappers.

    Spans often carry only visual styles that the archive does not reproduce.
    Unwrapping them also exposes line breaks and emphasis directly, which
    makes the Markdown conversion much more predictable.
    """
    for span in soup.find_all("span"):
        if span.get("id"):
            continue
        span.unwrap()


def normalize_div_wrappers(soup: BeautifulSoup) -> None:
    """Unwrap simple ``<div>`` wrappers and drop empty ones.

    Pandoc preserves ``<div>`` blocks in Markdown, and kramdown does not parse
    Markdown inside raw HTML by default.  Plain divs that only wrap inline
    content are safer as ordinary paragraphs.
    """
    for div in soup.find_all("div"):
        if div.attrs:
            continue
        if div.find(BLOCK_TAGS):
            continue
        if not div.get_text(strip=True) and not div.find(["img", "br", "audio", "video"]):
            div.decompose()
        else:
            div.unwrap()


def normalize_inline_formatting(soup: BeautifulSoup) -> None:
    """Make inline formatting safe for Markdown conversion.

    html2text produces ambiguous sequences such as ``** ** _text_**`` when an
    inline tag contains only whitespace, or when whitespace sits at the edge
    of a tag.  Remove whitespace-only tags and move edge whitespace outside
    the tag, so that the resulting Markdown is unambiguous.
    """
    for tag in soup.find_all(INLINE_FORMAT_TAGS):
        if tag.find(["img", "audio", "video"]):
            continue
        text = tag.get_text()
        has_br = tag.find("br") is not None
        if has_br and _ws_only(text):
            tag.unwrap()
            continue
        if has_br:
            continue
        if text and _ws_only(text):
            tag.replace_with(NavigableString(" "))
        elif not text:
            tag.unwrap()

    for _ in range(8):
        changed = False
        for tag in soup.find_all(INLINE_FORMAT_TAGS):
            if tag.parent is None:
                continue
            # A line break at the edge of an inline tag produces a closing
            # marker on its own line, which Markdown cannot parse reliably.
            while tag.contents and getattr(tag.contents[-1], "name", None) == "br":
                line_break = tag.contents[-1].extract()
                tag.insert_after(line_break)
                changed = True
            while tag.contents and getattr(tag.contents[0], "name", None) == "br":
                line_break = tag.contents[0].extract()
                tag.insert_before(line_break)
                changed = True
            if tag.contents:
                first = tag.contents[0]
                if isinstance(first, NavigableString):
                    value = str(first)
                    match = re.match(r"^[\s\u00a0]+", value)
                    if match:
                        whitespace = match.group(0)
                        rest = value[match.end():]
                        if rest:
                            first.replace_with(NavigableString(rest))
                        else:
                            first.extract()
                        tag.insert_before(NavigableString(whitespace))
                        changed = True
            if tag.contents:
                last = tag.contents[-1]
                if isinstance(last, NavigableString):
                    value = str(last)
                    match = re.search(r"[\s\u00a0]+$", value)
                    if match:
                        whitespace = match.group(0)
                        rest = value[:match.start()]
                        if rest:
                            last.replace_with(NavigableString(rest))
                        else:
                            last.extract()
                        tag.insert_after(NavigableString(whitespace))
                        changed = True
        if not changed:
            break

    for tag in soup.find_all(INLINE_FORMAT_TAGS):
        if not tag.get_text() and not tag.find(["img", "br"]):
            tag.unwrap()


def escape_paragraph_list_numbers(soup: BeautifulSoup) -> None:
    """Keep ``2.<em>text</em>`` a paragraph instead of an accidental list.

    html2text inserts a space after the dot when an inline tag follows it,
    which makes the paragraph look like an ordered-list item.  Replace the dot
    with a private-use marker and restore it as an escaped dot after conversion.
    """
    for paragraph in soup.find_all("p"):
        if paragraph.find_parent(["li", "ol", "ul"]):
            continue
        first = paragraph.contents[0] if paragraph.contents else None
        if not isinstance(first, NavigableString):
            continue
        value = str(first)
        match = re.match(r"^([\s\u00a0]*)(\d+)\.(?!\s)", value)
        if not match:
            continue
        dot_end = match.end()
        if value[dot_end:]:
            # The dot is followed by ordinary text; no Markdown ambiguity.
            continue
        sibling = first.next_sibling
        while isinstance(sibling, NavigableString) and _ws_only(str(sibling)):
            sibling = sibling.next_sibling
        if not getattr(sibling, "name", None):
            continue
        first.replace_with(
            NavigableString(value[:dot_end - 1] + LIST_DOT_TOKEN + value[dot_end:])
        )


def add_ordered_list_markers(soup: BeautifulSoup) -> dict[str, int]:
    """Insert temporary markers after ordered lists with a non-1 start.

    Kramdown ignores the number written in the Markdown list itself.  It does
    honour the IAL ``{: start="N"}`` placed immediately after the list, so we
    add a marker paragraph and replace it with the IAL after conversion.
    """
    markers: dict[str, int] = {}
    counter = 0
    for ordered_list in soup.find_all("ol"):
        raw_start = ordered_list.get("start")
        if raw_start is None:
            continue
        try:
            start = int(str(raw_start).strip())
        except (TypeError, ValueError):
            continue
        if start == 1:
            continue
        # Nested lists need a different IAL placement; leave them to overrides.
        if ordered_list.find_parent("li") is not None:
            continue
        counter += 1
        token = f"{LIST_START_TOKEN_PREFIX}{counter}TOKEN"
        markers[token] = start
        marker = soup.new_tag("p")
        marker.string = token
        ordered_list.insert_after(marker)
    return markers


def apply_ordered_list_markers(md: str, markers: dict[str, int]) -> str:
    for token, start in markers.items():
        ial = f'{{: start="{start}"}}'
        pattern = re.compile(rf"\n+{re.escape(token)}\n+")
        md, count = pattern.subn(f"\n{ial}\n\n", md)
        if count == 0:
            md = md.replace(token, ial)
    return md


def convert_with_pandoc(html_text: str) -> str | None:
    try:
        result = subprocess.run(
            ["pandoc", "-f", "html", "-t", "markdown", "--wrap=none"],
            input=html_text,
            text=True,
            capture_output=True,
            check=True,
        )
        return result.stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"pandoc failed ({exc}); keeping html2text output", file=sys.stderr)
        return None


AMBIGUOUS_MARKDOWN_PATTERNS = [
    re.compile(r"\*\*\*\*"),
    re.compile(r"\*\*\s+_"),
    re.compile(r"_\s+\*\*"),
    # Two separate strong spans inside one italic span.
    re.compile(r"_[^\n]*\*\*\s+\*\*[^\n]*_"),
    re.compile(r"\*\*\*[^\n]*\*\*\s+\*\*"),
]


def markdown_is_ambiguous(md: str) -> bool:
    return any(pattern.search(md) for pattern in AMBIGUOUS_MARKDOWN_PATTERNS)


RAW_BLOCK_PREFIX = "GENOFONDRAWBLOCK"
RAW_INLINE_PREFIX = "GENOFONDRAWINLINE"


def _has_complex_inline(block) -> bool:
    """Return True when Markdown cannot represent the inline structure safely."""
    top_level = [
        tag for tag in block.find_all(INLINE_FORMAT_TAGS)
        if tag.find_parent(INLINE_FORMAT_TAGS) is None
    ]
    nested = any(
        tag.find(INLINE_FORMAT_TAGS) is not None
        for tag in top_level
    )
    if len(top_level) >= 2 and nested:
        return True
    for tag in block.find_all(INLINE_FORMAT_TAGS):
        # Literal asterisks/underscores inside emphasis are interpreted by
        # Markdown, so preserve such fragments as raw HTML.
        if "*" in tag.get_text() or "_" in tag.get_text():
            return True
        direct = tag.find_all(INLINE_FORMAT_TAGS, recursive=False)
        if len(direct) >= 2:
            return True
        for child in direct:
            if len(child.find_all(INLINE_FORMAT_TAGS)) >= 2:
                return True
    return False


def _should_protect_list(ordered_list) -> bool:
    """Preserve complex ordered lists as HTML instead of Markdown."""
    if ordered_list.find("ol") is not None:
        # Nested lists and their numbering are safer as raw HTML.
        return True
    raw_start = ordered_list.get("start")
    if raw_start is None:
        return False
    try:
        start = int(str(raw_start).strip())
    except (TypeError, ValueError):
        return False
    if start == 1:
        return False
    return ordered_list.find(["img", "div", "p", "table"]) is not None


def protect_complex_inline_blocks(soup: BeautifulSoup) -> tuple[dict, dict]:
    """Replace ambiguous inline blocks with temporary raw-HTML markers.

    Markdown cannot represent structures such as
    ``<em><strong>a</strong> <strong>b</strong></em>`` unambiguously.
    Preserve those blocks as raw HTML instead of risking broken emphasis.
    """
    blocks: dict[str, str] = {}
    inline: dict[str, str] = {}
    counter = 0
    for block in soup.find_all(["p", "li", "table", "ol"]):
        if block.parent is None:
            continue
        if block.name != "table" and block.find_parent("table") is not None:
            continue
        ancestor_ol = block.find_parent("ol")
        if block.name != "ol" and ancestor_ol is not None and ancestor_ol.parent is None:
            continue
        if block.find_parent("li") is not None and block.name in {"p", "table"}:
            continue
        if block.name == "ol":
            if not _should_protect_list(block):
                continue
        elif block.name == "table":
            # Tables are better preserved as HTML: html2text's table
            # conversion loses cell structure and can introduce stray
            # emphasis markers.
            pass
        elif not _has_complex_inline(block):
            continue
        counter += 1
        if block.name in {"p", "table", "ol"}:
            token = f"{RAW_BLOCK_PREFIX}{counter}TOKEN"
            blocks[token] = str(block)
            marker = soup.new_tag("p")
            marker.string = token
            block.replace_with(marker)
        else:
            token = f"{RAW_INLINE_PREFIX}{counter}TOKEN"
            inline[token] = block.decode_contents()
            block.clear()
            block.append(NavigableString(token))
    return blocks, inline


def apply_raw_html_markers(md: str, blocks: dict[str, str], inline: dict[str, str]) -> str:
    for token, raw_html in blocks.items():
        pattern = re.compile(rf"(?m)^([ \t]*(?:>[ \t]*)*){re.escape(token)}[ \t]*$")

        def repl(match, raw_html=raw_html):
            prefix = match.group(1)
            if prefix:
                return "\n".join(prefix + line for line in raw_html.splitlines())
            return raw_html

        md = pattern.sub(repl, md)
    for token, raw_html in inline.items():
        md = md.replace(token, raw_html)
    return md


def render_markdown(article: dict, local_pages: dict, article_pids: set[int],
                    assets: dict[str, str], file_assets: dict[str, str],
                    url_to_local: dict, missing_images: Counter) -> str:
    pid = article["page_id"]
    soup = BeautifulSoup(article["content_html"], "lxml")

    normalize_div_wrappers(soup)
    normalize_span_wrappers(soup)
    normalize_inline_formatting(soup)
    escape_paragraph_list_numbers(soup)

    for tag in soup.find_all(["script", "style", "noscript"]):
        tag.decompose()

    # Drop empty paragraphs produced by the old editor.
    for p in soup.find_all("p"):
        if p.get_text(strip=True):
            continue
        if p.find(["img", "iframe", "br", "video", "audio"]):
            continue
        p.decompose()

    title = clean_ws(article.get("title"))
    # Some special pages (dialogues) repeat the title as the first heading.
    for first in soup.find_all(["h1", "h2"], limit=2):
        if clean_ws(first.get_text(" ", strip=True)) == title:
            first.decompose()
        break

    def rewrite_image_src(src: str) -> str | None:
        src = html.unescape(src).strip()
        if not src:
            return None
        if src.startswith("data:"):
            return src
        if "base64," in src[:100]:
            return src if src.startswith("data:") else "data:" + src
        local = resolve_reference(src, url_to_local, image_only=True)
        if local:
            path, rel = local
            asset = assets.get(rel)
            if asset:
                return f"../assets/images/{asset}"
        if src.startswith(("http://", "https://")):
            return src
        # Missing local image: point to the original site instead of a broken
        # relative path.  The text itself is preserved by the Markdown image.
        path = normalize_local_path(src)
        if path and path.startswith("wp-content/"):
            if path.lower().endswith(".html"):
                path = path[:-5]
            missing_images[path] += 1
            return f"https://генофонд.рф/{quote(path)}"
        if path:
            missing_images[path] += 1
        return None

    for img in soup.find_all("img"):
        new_src = rewrite_image_src(img.get("src") or "")
        if new_src:
            img["src"] = new_src
        else:
            img.decompose()

    audio_markers: dict[str, str] = {}
    for audio in soup.find_all("audio"):
        candidates = []
        if audio.get("src"):
            candidates.append(audio.get("src"))
        for source in audio.find_all("source"):
            if source.get("src"):
                candidates.append(source.get("src"))
        for link in audio.find_all("a"):
            if link.get("href"):
                candidates.append(link.get("href"))
        chosen = None
        for candidate in candidates:
            local = resolve_reference(candidate, url_to_local)
            if not local:
                continue
            file_path, rel = local
            ext = file_path.suffix.lower()
            if ext not in IMAGE_EXTS and ext not in {".html", ""}:
                chosen = file_assets.get(rel)
                if chosen:
                    break
        if chosen:
            marker = f"AUDIOHTMLTOKEN{len(audio_markers)}"
            audio_markers[marker] = (
                f'<audio controls preload="none" src="../assets/files/{chosen}"></audio>\n'
                f'<p><a href="../assets/files/{chosen}">Скачать аудиофайл</a></p>'
            )
            p = soup.new_tag("p")
            p.string = marker
            audio.replace_with(p)
        else:
            fallback = next(
                (a.get("href") for a in audio.find_all("a") if a.get("href")),
                None,
            )
            if fallback:
                p = soup.new_tag("p")
                link = soup.new_tag("a", href=fallback)
                link.string = "Аудиозапись"
                p.append(link)
                audio.replace_with(p)
            else:
                audio.decompose()

    def page_id_from_href(href: str) -> tuple[int | None, str]:
        fragment = ""
        if "#" in href:
            fragment = "#" + href.split("#", 1)[1]
        clean = href.split("#", 1)[0]
        if clean.startswith(("http://", "https://")):
            if is_internal_url(clean):
                return parse_page_id_from_url(clean), fragment
            return None, fragment
        # Relative query form: ?page_id=...
        if clean.startswith("?"):
            fake = "https://генофонд.рф/" + clean
            return parse_page_id_from_url(fake), fragment
        local = local_path_from_url(clean)
        if local and local in local_pages:
            return local_pages[local].get("page_id"), fragment
        return None, fragment

    def rewrite_href(href: str) -> str | None:
        href = html.unescape(href).strip()
        href = re.sub(r"^(?:\s|%20)+", "", href)
        if not href:
            return None
        if href.startswith("//"):
            return "https:" + href
        low = href.lower()
        if low.startswith(("mailto:", "tel:", "javascript:")):
            return None if low.startswith("javascript:") else href
        if href.startswith("#"):
            return href
        if low.startswith(("http://", "https://")):
            if is_internal_url(href):
                target_pid = parse_page_id_from_url(href)
                if target_pid in article_pids:
                    fragment = "#" + href.split("#", 1)[1] if "#" in href else ""
                    return f"{target_pid}.html{fragment}"
                local_file = resolve_reference(href, url_to_local)
                if local_file:
                    file_path, rel = local_file
                    ext = file_path.suffix.lower()
                    if ext not in IMAGE_EXTS and ext not in {".html", ""}:
                        asset = file_assets.get(rel)
                        if asset:
                            return f"../assets/files/{asset}"
            return href

        # Relative links that point to an archived article.
        target_pid, fragment = page_id_from_href(href)
        if target_pid in article_pids:
            return f"{target_pid}.html{fragment}"

        # PDF, audio, archives and other non-image files from the archive.
        local_file = resolve_reference(href, url_to_local)
        if local_file:
            file_path, rel = local_file
            ext = file_path.suffix.lower()
            if ext not in IMAGE_EXTS and ext not in {".html", ""}:
                asset = file_assets.get(rel)
                if asset:
                    return f"../assets/files/{asset}"

        # Links to local images are handled by the image-link branch below.
        path = local_path_from_url(href)
        if path:
            if path in {"index.html", ""}:
                return "../index.html"
            if path in local_pages:
                original = local_pages[path].get("original")
                if original:
                    return original + fragment
            # Local page was not downloaded/extracted.  Do not leave a link
            # to an archive filename.
            return None
        return href

    for a in soup.find_all("a"):
        href = a.get("href") or ""
        low = href.lower().split("#", 1)[0].split("?", 1)[0]
        is_image_link = (
            any(low.endswith(ext) for ext in IMAGE_EXTS)
            or low.endswith(".html") and any(low[:-5].endswith(ext) for ext in IMAGE_EXTS)
        )
        if is_image_link:
            local = resolve_reference(href, url_to_local, image_only=True)
            if local:
                path, rel = local
                asset = assets.get(rel)
                if asset:
                    a["href"] = f"../assets/images/{asset}"
                    continue
            if href.startswith(("http://", "https://")):
                continue
            # Local full-size image not copied (too large or missing).  If the
            # anchor wraps an image, keep the visible thumbnail and unwrap it.
            if a.find("img"):
                a.unwrap()
            else:
                path = normalize_local_path(href)
                if path and path.startswith("wp-content/"):
                    if path.lower().endswith(".html"):
                        path = path[:-5]
                    a["href"] = f"https://генофонд.рф/{quote(path)}"
                else:
                    a.unwrap()
            continue

        new_href = rewrite_href(href)
        if new_href is None:
            a.unwrap()
        else:
            a["href"] = new_href

    raw_blocks, raw_inline = protect_complex_inline_blocks(soup)
    list_markers = add_ordered_list_markers(soup)

    converter = os.environ.get("GENOFOND_MARKDOWN_CONVERTER", "html2text").strip().lower()
    if converter == "pandoc":
        md = convert_with_pandoc(str(soup)) or make_html2text().handle(str(soup))
    else:
        md = make_html2text().handle(str(soup))
        # Optional experiment: pandoc handles some ambiguous emphasis better,
        # but it preserves <div> blocks that kramdown then treats as raw HTML.
        if (
            os.environ.get("GENOFOND_PANDOC_FALLBACK") == "1"
            and markdown_is_ambiguous(md)
            and shutil.which("pandoc")
        ):
            pandoc_md = convert_with_pandoc(str(soup))
            if pandoc_md:
                md = pandoc_md
    md = apply_raw_html_markers(md, raw_blocks, raw_inline)
    md = apply_ordered_list_markers(md, list_markers)
    md = md.replace(LIST_DOT_TOKEN, r"\.")
    for marker, snippet in audio_markers.items():
        md = md.replace(marker, snippet)
    return fix_markdown(md)


def render_comment_html(comment: dict, local_pages: dict, article_pids: set[int],
                        assets: dict[str, str], file_assets: dict[str, str],
                        url_to_local: dict) -> str:
    raw = comment.get("content_html") or ""
    # Old comments often contain MS Word conditional comments and XML junk.
    raw = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
    soup = BeautifulSoup(raw, "lxml")
    for tag in soup.find_all(["script", "style", "noscript", "xml"]):
        tag.decompose()
    for tag in soup.find_all(lambda t: t.name and ":" in t.name):
        tag.unwrap()
    for tag in soup.find_all(["html", "body"]):
        tag.unwrap()
    for p in soup.find_all("p"):
        if not p.get_text(strip=True) and not p.find(["img", "br", "audio", "video"]):
            p.decompose()

    def target_page_id(href: str) -> int | None:
        clean = href.split("#", 1)[0]
        if clean.startswith(("http://", "https://")):
            if is_internal_url(clean):
                return parse_page_id_from_url(clean)
            return None
        if clean.startswith("?"):
            return parse_page_id_from_url("https://генофонд.рф/" + clean)
        local = local_path_from_url(clean)
        if local in local_pages:
            return local_pages[local].get("page_id")
        return None

    for img in soup.find_all("img"):
        src = img.get("src") or ""
        if src.startswith("data:"):
            continue
        if "base64," in src[:100]:
            img["src"] = src if src.startswith("data:") else "data:" + src
            continue
        local = resolve_reference(src, url_to_local, image_only=True)
        if local:
            path, rel = local
            asset = assets.get(rel)
            if asset:
                img["src"] = f"../assets/images/{asset}"
                continue
        if not (img.get("src") or "").startswith(("http://", "https://")):
            img.decompose()

    for a in soup.find_all("a"):
        href = a.get("href") or ""
        href = re.sub(r"^(?:\s|%20)+", "", href)
        if not href or href.startswith(("#", "mailto:", "tel:")):
            continue
        if href.startswith("//"):
            a["href"] = "https:" + href
            continue
        low = href.lower().split("#", 1)[0].split("?", 1)[0]
        is_image_link = (
            any(low.endswith(ext) for ext in IMAGE_EXTS)
            or low.endswith(".html") and any(low[:-5].endswith(ext) for ext in IMAGE_EXTS)
        )
        if is_image_link:
            local = resolve_reference(href, url_to_local, image_only=True)
            if local:
                path, rel = local
                asset = assets.get(rel)
                if asset:
                    a["href"] = f"../assets/images/{asset}"
                    continue
            if href.startswith(("http://", "https://")):
                continue
            if a.find("img"):
                a.unwrap()
            else:
                a.unwrap()
            continue

        fragment = "#" + href.split("#", 1)[1] if "#" in href else ""
        pid = target_page_id(href)
        if pid in article_pids:
            a["href"] = f"../articles/{pid}.html{fragment}"
            continue
        local_file = resolve_reference(href, url_to_local)
        if local_file:
            file_path, rel = local_file
            ext = file_path.suffix.lower()
            if ext not in IMAGE_EXTS and ext not in {".html", ""}:
                asset = file_assets.get(rel)
                if asset:
                    a["href"] = f"../assets/files/{asset}"
                    continue
        if href.startswith(("http://", "https://")):
            continue
        # Root-relative links are only kept for real site sections. Other
        # absolute paths (e.g. /Users/... or /MyDocuments/... left in old
        # comments) are filesystem paths that do not exist in the archive.
        if href.startswith("/"):
            known = (
                "/articles/", "/categories/", "/dictionary/", "/qa/",
                "/authors/", "/toc/", "/comments/", "/assets/",
            )
            if href == "/" or href.startswith(known):
                continue
        a.unwrap()

    html_text = str(soup)
    # Protect Jekyll from accidental Liquid-looking text in comments.
    html_text = html_text.replace("{{", "&#123;&#123;").replace("{%", "&#123;%")
    return html_text


def front_matter(data: dict) -> str:
    dumped = yaml.safe_dump(
        data, allow_unicode=True, sort_keys=False, default_flow_style=False, width=120
    )
    return "---\n" + dumped + "---\n\n"


def category_breadcrumbs(prefix: tuple[str, ...], slug_map: dict[tuple[str, ...], str]) -> list[dict]:
    crumbs: list[dict] = []
    for i in range(len(prefix)):
        title = prefix[i]
        if i == len(prefix) - 1:
            crumbs.append({"title": title})
        else:
            parent = prefix[:i + 1]
            url = f"/categories/{slug_map[parent]}.html"
            crumbs.append({"title": title, "url": url})
    return crumbs


FAVICON_SRC = ROOT / "favicon_512.png"


def write_favicons() -> None:
    """Copy the source favicon and generate a multi-size .ico for the site."""
    if not FAVICON_SRC.is_file():
        return
    shutil.copy2(FAVICON_SRC, SITE / "favicon.png")
    try:
        from PIL import Image
    except Exception:
        return
    try:
        with Image.open(FAVICON_SRC) as image:
            image.save(
                SITE / "favicon.ico",
                format="ICO",
                sizes=[(16, 16), (32, 32), (48, 48), (64, 64)],
            )
    except Exception as exc:
        print(f"warning: cannot create favicon.ico: {exc}", file=sys.stderr)


def write_site_skeleton() -> None:
    SITE.mkdir(parents=True, exist_ok=True)
    (SITE / "_data").mkdir(exist_ok=True)
    (SITE / "_includes").mkdir(exist_ok=True)
    (SITE / "_layouts").mkdir(exist_ok=True)
    (SITE / "assets" / "css").mkdir(parents=True, exist_ok=True)
    (SITE / "assets" / "images").mkdir(parents=True, exist_ok=True)
    (SITE / "articles").mkdir(exist_ok=True)
    (SITE / "categories").mkdir(exist_ok=True)
    (SITE / "comments").mkdir(exist_ok=True)

    (SITE / "_config.yml").write_text(
        """title: Генофонд.рф
description: Синтез наук об этногенезе
lang: ru-RU
baseurl: ""
url: ""
markdown: kramdown
kramdown:
  input: GFM
  hard_wrap: false
exclude:
  - README.md
  - Gemfile
  - Gemfile.lock
""",
        encoding="utf-8",
    )

    (SITE / "_includes" / "head.html").write_text(
        """<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{% if page.title %}{{ page.title | escape }} | {% endif %}{{ site.title | escape }}</title>
<meta name="description" content="{{ page.description | default: site.description | escape }}">
<link rel="icon" href="{{ '/favicon.ico' | relative_url }}" sizes="any">
<link rel="icon" type="image/png" sizes="512x512" href="{{ '/favicon.png' | relative_url }}">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=PT+Sans:wght@400;700&family=PT+Serif:wght@400;700&display=swap" rel="stylesheet">
<link rel="stylesheet" href="{{ '/assets/css/style.css' | relative_url }}">
""",
        encoding="utf-8",
    )

    (SITE / "_includes" / "header.html").write_text(
        """<header class="site-header">
  <a class="site-brand" href="{{ '/' | relative_url }}">
    <span class="site-title">{{ site.title }}</span>
    <span class="site-tagline">Синтез наук об этногенезе</span>
  </a>
  <div class="header-note">архив сайта</div>
</header>
""",
        encoding="utf-8",
    )

    (SITE / "_includes" / "breadcrumbs.html").write_text(
        """{% if page.breadcrumbs %}
<nav class="breadcrumbs" aria-label="Хлебные крошки">
  <a href="{{ '/' | relative_url }}">Генофонд.рф</a>
  {% for crumb in page.breadcrumbs %}
    <span class="sep">/</span>
    {% if crumb.url %}
      <a href="{{ crumb.url | relative_url }}">{{ crumb.title | escape }}</a>
    {% else %}
      <span>{{ crumb.title | escape }}</span>
    {% endif %}
  {% endfor %}
</nav>
{% endif %}
""",
        encoding="utf-8",
    )

    (SITE / "_includes" / "sidebar-left.html").write_text(
        """<div class="widget">
  <h2>Разделы</h2>
  <ul class="nav-list">
  {% for item in site.data.navigation.left %}
    <li><a href="{{ item.url | relative_url }}">{{ item.title | escape }}</a>{% if item.count %}<span class="count">{{ item.count }}</span>{% endif %}</li>
  {% endfor %}
  </ul>
</div>
""",
        encoding="utf-8",
    )

    (SITE / "_includes" / "sidebar-right.html").write_text(
        """<div class="widget">
  <h2>Рубрики</h2>
  <ul class="nav-list nav-list-small">
  {% for group in site.data.navigation.right_groups %}
    <li>
      <a href="{{ group.url | relative_url }}">{{ group.title | escape }}</a>
      {% if group.children %}
      <ul class="subnav">
        {% for child in group.children %}
        <li><a href="{{ child.url | relative_url }}">{{ child.title | escape }}</a><span class="count">{{ child.count }}</span></li>
        {% endfor %}
      </ul>
      {% endif %}
    </li>
  {% endfor %}
  </ul>
</div>
<div class="widget">
  <h2>Самые обсуждаемые статьи</h2>
  <ul class="nav-list nav-list-small featured">
  {% for item in site.data.featured %}
    <li><a href="{{ item.url | relative_url }}">{{ item.title | escape }}</a>{% if item.comments_count %}<span class="count">{{ item.comments_count }}</span>{% endif %}</li>
  {% endfor %}
  </ul>
</div>
""",
        encoding="utf-8",
    )

    (SITE / "_includes" / "footer.html").write_text(
        """<footer class="site-footer">
  <p>Генофонд.рф — архив научно-просветительского портала о генетике, антропологии, археологии и этногенезе.</p>
  <p>Материалы собраны из архивных копий Wayback Machine. <a href="{{ '/about.html' | relative_url }}">О сайте</a></p>
</footer>
""",
        encoding="utf-8",
    )

    (SITE / "_layouts" / "default.html").write_text(
        """<!doctype html>
<html lang="ru">
<head>
{% include head.html %}
</head>
<body>
<div class="page-frame">
  {% include header.html %}
  <div class="page-grid">
    <aside class="sidebar sidebar-left">
      {% include sidebar-left.html %}
    </aside>
    <main class="main-column">
      {% include breadcrumbs.html %}
      {{ content }}
    </main>
    <aside class="sidebar sidebar-right">
      {% include sidebar-right.html %}
    </aside>
  </div>
  {% include footer.html %}
</div>
</body>
</html>
""",
        encoding="utf-8",
    )

    (SITE / "_layouts" / "article.html").write_text(
        """---
layout: default
---
<article class="article">
  <header class="article-header">
    <h1>{{ page.title | escape }}</h1>
    {% if page.subtitle %}<p class="subtitle">{{ page.subtitle | escape }}</p>{% endif %}
    <p class="article-meta">
      {% if page.date %}<time datetime="{{ page.date }}">{{ page.date | date: "%d.%m.%Y" }}</time>{% endif %}
      {% if page.author_links %}<span class="author">{% for a in page.author_links %}{% if a.url %}<a href="{{ a.url | relative_url }}">{{ a.name | escape }}</a>{% else %}{{ a.name | escape }}{% endif %}{% unless forloop.last %}, {% endunless %}{% endfor %}</span>{% elsif page.author %}<span class="author">{{ page.author | escape }}</span>{% endif %}
      {% if page.comments_count %}<span class="comments-count">Комментариев: {{ page.comments_count }}</span>{% endif %}
    </p>
    {% if page.recovered_from_pdf %}
    <p class="pdf-note">Текст восстановлен из PDF-версии{% if page.pdf_pages %} ({{ page.pdf_pages }} стр.){% endif %}.</p>
    {% endif %}
    {% if page.comments_url and page.comments_count > 0 %}
    <p class="comments-link"><a href="{{ page.comments_url | relative_url }}">Комментарии ({{ page.comments_count }})</a></p>
    {% endif %}
    {% if page.author_list_url %}
    <p class="author-list-link"><a href="{{ page.author_list_url | relative_url }}">Все статьи автора</a></p>
    {% endif %}
  </header>
  <div class="article-content">
    {{ content }}
  </div>
  <footer class="article-footer">
    {% if page.source_wayback %}<a href="{{ page.source_wayback }}" data-no-relativize="1">Архивная копия</a>{% endif %}
    {% if page.source_url %}<a href="{{ page.source_url }}" data-no-relativize="1">Оригинальная страница</a>{% endif %}
  </footer>
</article>
""",
        encoding="utf-8",
    )

    (SITE / "_layouts" / "category.html").write_text(
        """---
layout: default
---
<article class="category-page">
  <h1>{{ page.title | escape }}</h1>
  {% if page.full_title and page.full_title != page.title %}<p class="category-path">{{ page.full_title | escape }}</p>{% endif %}
  {{ content }}
</article>
""",
        encoding="utf-8",
    )

    (SITE / "_includes" / "comments_pagination.html").write_text(
        """{% if page.pages_total > 1 %}
<nav class="pagination" aria-label="Страницы комментариев">
  {% if page.prev_url %}<a href="{{ page.prev_url | relative_url }}">← Предыдущая</a>{% endif %}
  <span>Страница {{ page.page_number }} из {{ page.pages_total }}</span>
  {% if page.next_url %}<a href="{{ page.next_url | relative_url }}">Следующая →</a>{% endif %}
</nav>
{% endif %}
""",
        encoding="utf-8",
    )

    (SITE / "_layouts" / "comments.html").write_text(
        """---
layout: default
---
<article class="comments-page">
  <header class="comments-header">
    <h1>{{ page.title | escape }}</h1>
    <p class="comments-article-link">
      К статье: <a href="{{ page.article_url | relative_url }}">{{ page.article_title | escape }}</a>
    </p>
    <p class="comments-summary">
      Всего комментариев: {{ page.comments_count }}. Страница {{ page.page_number }} из {{ page.pages_total }}.
    </p>
  </header>
  {% include comments_pagination.html %}
  <div class="comments-list">
    {{ content }}
  </div>
  {% include comments_pagination.html %}
</article>
""",
        encoding="utf-8",
    )

    (SITE / "_layouts" / "page.html").write_text(
        """---
layout: default
---
<article class="simple-page">
  {% if page.title %}<h1>{{ page.title | escape }}</h1>{% endif %}
  {{ content }}
</article>
""",
        encoding="utf-8",
    )

    (SITE / "assets" / "css" / "style.css").write_text(
        """:root {
  --brown: #7b6558;
  --brown-dark: #5f4a3f;
  --teal: #1d7592;
  --beige: #fff7ed;
  --beige-2: #fff1da;
  --line: #d8cec5;
  --muted: #8f8178;
  --text: #292321;
  --white: #fff;
}

* { box-sizing: border-box; }

html { background: var(--brown); }

body {
  margin: 0;
  color: var(--text);
  background: var(--brown);
  font-family: "PT Sans", Arial, sans-serif;
  font-size: 16px;
  line-height: 1.55;
}

a { color: #85563a; }
a:hover { color: #892000; }

.page-frame {
  width: min(1400px, 96vw);
  margin: 22px auto;
  background: var(--white);
  box-shadow: 0 10px 40px rgba(0,0,0,.25);
}

.site-header {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 20px;
  padding: 30px 34px 24px;
  border-bottom: 1px solid var(--line);
  background:
    linear-gradient(180deg, rgba(255,247,237,.98), rgba(255,255,255,.98)),
    radial-gradient(circle at 10% 0, #efe1d2, transparent 55%);
}

.site-brand { text-decoration: none; color: inherit; }
.site-title {
  display: block;
  font-family: "PT Sans", Arial, sans-serif;
  font-size: clamp(30px, 4vw, 46px);
  font-weight: 700;
  line-height: 1;
  color: var(--brown-dark);
  letter-spacing: -.02em;
}
.site-tagline {
  display: block;
  margin-top: 7px;
  color: var(--teal);
  font-size: 17px;
}
.header-note {
  color: var(--muted);
  font-size: 12px;
  text-transform: uppercase;
  letter-spacing: .08em;
  white-space: nowrap;
}

.page-grid {
  display: grid;
  grid-template-columns: 232px minmax(0, 1fr) 278px;
  gap: 26px;
  padding: 24px 26px 34px;
}

.sidebar { min-width: 0; }

.widget {
  margin-bottom: 22px;
  padding: 16px 17px;
  background: var(--beige);
  border: 1px solid var(--line);
}

.widget h2 {
  margin: 0 0 12px;
  padding-bottom: 7px;
  border-bottom: 1px solid var(--line);
  color: var(--teal);
  font-size: 17px;
  line-height: 1.2;
}

.nav-list, .subnav {
  margin: 0;
  padding: 0;
  list-style: none;
}
.nav-list > li {
  margin: 0 0 7px;
  line-height: 1.3;
}
.nav-list a { text-decoration: none; }
.nav-list-small { font-size: 14px; }
.subnav {
  margin: 6px 0 8px 10px;
  padding-left: 9px;
  border-left: 1px solid var(--line);
}
.subnav li { margin: 4px 0; }
.count {
  float: right;
  margin-left: 8px;
  color: var(--muted);
  font-size: 11px;
}
.featured li { margin-bottom: 9px; }

.main-column { min-width: 0; }

/* Нумерованные списки не сдвигаем вправо: так они ближе к текстовым
   спискам вида «1. ...». Вложенные списки сохраняют отступ. */
.article-content ol {
  padding-left: 0;
  list-style-position: inside;
}
.article-content ol ol,
.article-content ol ul,
.article-content ul ol,
.article-content ul ul {
  padding-left: 1.5em;
  list-style-position: outside;
}

.breadcrumbs {
  margin: 0 0 20px;
  color: #aea199;
  font-size: 12px;
  line-height: 1.5;
}
.breadcrumbs a { color: #8f7b6d; text-decoration: none; }
.breadcrumbs .sep { padding: 0 5px; }

.article-header {
  margin-bottom: 24px;
  padding-bottom: 18px;
  border-bottom: 1px solid var(--line);
}
.article-header h1,
.category-page h1,
.simple-page h1 {
  margin: 0 0 10px;
  color: var(--teal);
  font-family: "PT Sans", Arial, sans-serif;
  font-size: clamp(26px, 3.3vw, 40px);
  line-height: 1.16;
  letter-spacing: -.02em;
}
.subtitle {
  margin: 0 0 12px;
  color: #5f5148;
  font-size: 19px;
  line-height: 1.4;
}
.article-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 16px;
  margin: 0;
  color: var(--muted);
  font-size: 13px;
}
.article-meta .author { color: #6f5a4c; }
.pdf-note {
  display: inline-block;
  margin: 10px 0 0;
  padding: 4px 9px;
  background: #fff1da;
  border: 1px solid var(--line);
  color: #7b6558;
  font-size: 12px;
}
.comments-link {
  margin: 12px 0 0;
  font-size: 15px;
}
.comments-link a {
  display: inline-block;
  padding: 5px 12px;
  background: var(--beige-2);
  border: 1px solid var(--line);
  text-decoration: none;
}

.article-content {
  font-family: "PT Serif", Georgia, serif;
  font-size: 17px;
  line-height: 1.68;
}
.article-content p { margin: 0 0 1.05em; }
.article-content h2,
.article-content h3,
.article-content h4 {
  color: var(--teal);
  font-family: "PT Sans", Arial, sans-serif;
  line-height: 1.25;
}
.article-content h2 { margin: 1.8em 0 .65em; font-size: 27px; }
.article-content h3 { margin: 1.5em 0 .55em; font-size: 21px; }
.article-content img {
  max-width: 100%;
  height: auto;
  vertical-align: middle;
}
.article-content figure,
.article-content .wp-caption {
  margin: 1.2em auto;
  text-align: center;
}
.article-content figcaption,
.article-content .wp-caption-text {
  color: #6e625a;
  font-size: 13px;
  line-height: 1.4;
  font-style: italic;
}
.article-content blockquote {
  margin: 1.2em 0;
  padding: 8px 20px;
  border-left: 4px solid var(--line);
  background: #fbf8f4;
}
.article-content table {
  max-width: 100%;
  margin: 1em 0;
  border-collapse: collapse;
}
.article-content th,
.article-content td {
  padding: 5px 8px;
  border: 1px solid #999;
  font-size: 14px;
  vertical-align: top;
}
.article-content pre {
  overflow-x: auto;
  padding: 12px;
  background: #f6f1ea;
}
.article-content iframe { max-width: 100%; }
.article-content audio { width: 100%; margin: 1em 0 .35em; }

.article-footer {
  display: flex;
  flex-wrap: wrap;
  gap: 10px 18px;
  margin-top: 28px;
  padding-top: 16px;
  border-top: 1px solid var(--line);
  color: var(--muted);
  font-size: 13px;
}

.category-page .category-path {
  margin: -4px 0 20px;
  color: var(--muted);
  font-size: 14px;
}
.category-page h2 {
  margin: 1.4em 0 .5em;
  color: var(--teal);
  font-family: "PT Sans", Arial, sans-serif;
  font-size: 20px;
}
.category-page ul { padding-left: 1.25em; }
.category-page li { margin: .35em 0; }
.category-page .date { color: var(--muted); font-size: 13px; }

.comments-header h1 {
  margin: 0 0 10px;
  color: var(--teal);
  font-family: "PT Sans", Arial, sans-serif;
  font-size: clamp(24px, 3vw, 34px);
  line-height: 1.18;
}
.comments-article-link,
.comments-summary {
  margin: 6px 0;
  color: var(--muted);
  font-size: 14px;
}
.pagination {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin: 16px 0;
  padding: 8px 10px;
  background: var(--beige);
  border: 1px solid var(--line);
  font-size: 14px;
}
.comments-list { margin-top: 18px; }
.comment {
  margin: 0 0 18px;
  padding: 12px 14px;
  background: #fdfaf6;
  border: 1px solid var(--line);
  border-left: 4px solid #d9b98e;
}
.comment.depth-2 { margin-left: 18px; }
.comment.depth-3 { margin-left: 36px; }
.comment.depth-4 { margin-left: 54px; }
.comment.depth-5, .comment.depth-6, .comment.depth-7,
.comment.depth-8, .comment.depth-9, .comment.depth-10 { margin-left: 72px; }
.comment-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 5px 12px;
  align-items: baseline;
  margin-bottom: 8px;
  color: var(--muted);
  font-size: 13px;
}
.comment-author { color: #6f5a4c; font-weight: 700; }
.comment-permalink { text-decoration: none; color: #aea199; }
.comment-parent { font-size: 12px; }
.comment-content {
  font-family: "PT Serif", Georgia, serif;
  font-size: 15px;
  line-height: 1.6;
  overflow-wrap: anywhere;
}
.comment-content p { margin: 0 0 .8em; }
.comment-content blockquote {
  margin: .8em 0;
  padding: 6px 14px;
  border-left: 3px solid var(--line);
  background: #fff;
}
.comment-content img { max-width: 100%; height: auto; }
.comment-content audio { width: 100%; }

.simple-page p { max-width: 70ch; }

.site-footer {
  padding: 18px 34px 24px;
  border-top: 1px solid var(--line);
  background: #fbf8f4;
  color: var(--muted);
  font-size: 13px;
}
.site-footer p { margin: 5px 0; }

@media (max-width: 1050px) {
  .page-grid { grid-template-columns: 210px minmax(0, 1fr); }
  .sidebar-right { grid-column: 1 / -1; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 20px; }
  .sidebar-right .widget { margin-bottom: 0; }
}

@media (max-width: 720px) {
  .page-frame { width: 100%; margin: 0; }
  .site-header { align-items: flex-start; flex-direction: column; padding: 24px 20px 18px; }
  .header-note { display: none; }
  .page-grid { display: block; padding: 18px; }
  .sidebar-left { margin-bottom: 18px; }
  .sidebar-right { display: block; margin-top: 18px; }
  .sidebar-right .widget { margin-bottom: 16px; }
  .article-content { font-size: 16px; }
}
""",
        encoding="utf-8",
    )

    write_favicons()

    (SITE / ".gitignore").write_text("_site/\n.jekyll-cache/\n.sass-cache/\n", encoding="utf-8")


def main() -> int:
    if not ARTICLES_JSON.exists():
        print("articles_json not found; run extract_articles.py first", file=sys.stderr)
        return 1

    print("Loading articles...", flush=True)
    articles: dict[int, dict] = {}
    for path in sorted(ARTICLES_JSON.glob("*.json")):
        if path.name == "index.json":
            continue
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        articles[int(data["page_id"])] = data
    article_pids = set(articles)

    print(f"Loaded {len(articles)} articles. Building local archive map...", flush=True)
    local_pages = load_local_page_map()
    url_to_local = load_url_to_local_map()

    # ------------------------------------------------------------------
    # Categories from breadcrumbs.  Breadcrumbs end with the article title,
    # so all preceding elements form the category path.
    # ------------------------------------------------------------------
    prefix_counts: Counter[tuple[str, ...]] = Counter()
    prefix_articles: dict[tuple[str, ...], list[int]] = defaultdict(list)
    article_prefixes: dict[int, tuple[str, ...]] = {}
    for pid, article in articles.items():
        breadcrumbs = [clean_ws(x) for x in (article.get("breadcrumbs") or [])]
        if breadcrumbs and breadcrumbs[-1] == clean_ws(article.get("title")):
            categories = tuple(breadcrumbs[:-1])
        else:
            categories = tuple(breadcrumbs)
        article_prefixes[pid] = categories
        for i in range(1, len(categories) + 1):
            prefix = categories[:i]
            prefix_counts[prefix] += 1
            prefix_articles[prefix].append(pid)

    # Stable, readable category slugs.
    slug_map: dict[tuple[str, ...], str] = {}
    used_slugs: Counter[str] = Counter()
    for prefix in sorted(prefix_counts, key=lambda p: (len(p), p)):
        base = "--".join(slugify(x) for x in prefix)
        candidate = base
        if used_slugs[candidate]:
            digest = hashlib.sha1((" / ".join(prefix)).encode("utf-8")).hexdigest()[:6]
            candidate = f"{base}-{digest}"
        used_slugs[candidate] += 1
        slug_map[prefix] = candidate

    # ------------------------------------------------------------------
    # Images: find every local image used in article HTML, copy visible ones
    # and reasonably small click-to-enlarge originals.
    # ------------------------------------------------------------------
    print("Scanning article and comment media...", flush=True)
    embedded: set[str] = set()
    linked: set[str] = set()
    file_refs: set[str] = set()
    missing_images: Counter[str] = Counter()

    def scan_fragment(html_text: str) -> None:
        soup = BeautifulSoup(html_text or "", "lxml")
        for img in soup.find_all("img"):
            src = img.get("src") or ""
            if src.startswith("data:") or "base64," in src[:100]:
                continue
            local = resolve_reference(src, url_to_local, image_only=True)
            if local:
                embedded.add(local[1])
        for a in soup.find_all("a"):
            href = a.get("href") or ""
            low = href.lower().split("#", 1)[0].split("?", 1)[0]
            if not (
                any(low.endswith(ext) for ext in IMAGE_EXTS)
                or low.endswith(".html") and any(low[:-5].endswith(ext) for ext in IMAGE_EXTS)
            ):
                continue
            local = resolve_reference(href, url_to_local, image_only=True)
            if local:
                linked.add(local[1])
        for el in soup.find_all(["a", "source", "audio", "video", "object", "embed"]):
            urls = []
            if el.name == "a":
                urls.append(el.get("href"))
            else:
                urls += [el.get("src"), el.get("data")]
                for child in el.find_all(["source", "a"]):
                    urls += [child.get("src"), child.get("href")]
            for value in urls:
                if not value:
                    continue
                local = resolve_reference(value, url_to_local)
                if not local:
                    continue
                file_path, rel = local
                ext = file_path.suffix.lower()
                if ext in IMAGE_EXTS or ext in {".html", ""}:
                    continue
                if rel.startswith(("library/", "wp-content/", "_hosts/")):
                    file_refs.add(rel)

    for article in articles.values():
        scan_fragment(article.get("content_html") or "")
        for comment in article.get("comments") or []:
            scan_fragment(comment.get("content_html") or "")

    copy_sources = embedded | linked

    # The web-archive downloader saved every external dependency under
    # public/_hosts. Preserve all of them, even the ones not referenced by the
    # extracted HTML (avatars, fonts, tracking pixels, etc.), so that nothing
    # from the original archive is lost.
    hosts_root = PUBLIC / "_hosts"
    hosts_rel: set[str] = set()
    if hosts_root.is_dir():
        for path in hosts_root.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(PUBLIC).as_posix()
            hosts_rel.add(rel)
            ext = path.suffix.lower()
            if ext in IMAGE_EXTS or (not ext and sniff_image_ext(path)):
                copy_sources.add(rel)
            else:
                file_refs.add(rel)

    print(
        f"Images: {len(embedded)} embedded, {len(linked)} linked; "
        f"copying {len(copy_sources)} images and {len(file_refs)} files...",
        flush=True,
    )
    write_site_skeleton()

    assets: dict[str, str] = {}
    used_asset_names: dict[str, str] = {}
    image_hash_to_name: dict[str, str] = {}
    total_bytes = 0
    for rel in sorted(copy_sources):
        src = next(
            (root / rel for root in MEDIA_ROOTS if (root / rel).is_file()),
            None,
        )
        if src is None:
            continue
        digest = file_digest(src)
        if digest in image_hash_to_name:
            assets[rel] = image_hash_to_name[digest]
            continue
        name = safe_asset_name(rel, used_asset_names)
        # For extensionless archived files, infer the real image extension.
        if not Path(name).suffix or Path(name).suffix == ".img":
            ext = sniff_image_ext(src)
            if ext:
                name = str(Path(name).with_suffix(ext))
        dest = SITE / "assets" / "images" / name
        copy_if_needed(src, dest)
        assets[rel] = name
        image_hash_to_name[digest] = name
        total_bytes += src.stat().st_size

    print(f"Copied {len(set(assets.values()))} image files ({total_bytes / 1e6:.1f} MB).", flush=True)

    file_assets: dict[str, str] = {}
    used_file_names: dict[str, str] = {}
    file_hash_to_name: dict[str, str] = {}
    files_bytes = 0
    for rel in sorted(file_refs):
        src = next(
            (root / rel for root in MEDIA_ROOTS if (root / rel).is_file()),
            None,
        )
        if src is None:
            continue
        digest = file_digest(src)
        if digest in file_hash_to_name:
            file_assets[rel] = file_hash_to_name[digest]
            continue
        name = safe_file_name(rel, used_file_names)
        dest = SITE / "assets" / "files" / name
        copy_if_needed(src, dest)
        file_assets[rel] = name
        file_hash_to_name[digest] = name
        files_bytes += src.stat().st_size

    print(
        f"Copied {len(set(file_assets.values()))} document/media files "
        f"({files_bytes / 1e6:.1f} MB).",
        flush=True,
    )

    # Remember files copied from public/_hosts so that the extra-sections
    # builder does not prune unreferenced external dependencies.
    preserved_hosts = {
        "images": sorted({assets[r] for r in hosts_rel if r in assets}),
        "files": sorted({file_assets[r] for r in hosts_rel if r in file_assets}),
    }
    (SITE / "_data" / "preserved_hosts.json").write_text(
        json.dumps(preserved_hosts, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # Map original archive paths to copied asset names.  relativize_site.py
    # uses this for internal absolute URLs such as /wp-content/uploads/...
    asset_map = {
        "images": {rel: name for rel, name in assets.items()},
        "files": {rel: name for rel, name in file_assets.items()},
    }
    (ROOT / "asset_map.json").write_text(
        json.dumps(asset_map, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # ------------------------------------------------------------------
    # Article Markdown pages.
    # ------------------------------------------------------------------
    print("Writing article Markdown...", flush=True)
    for i, pid in enumerate(sorted(articles), 1):
        article = articles[pid]
        breadcrumbs = []
        categories = article_prefixes.get(pid, ())
        for j, label in enumerate(categories):
            prefix = categories[:j + 1]
            breadcrumbs.append({
                "title": label,
                "url": f"/categories/{slug_map[prefix]}.html",
            })
        breadcrumbs.append({"title": clean_ws(article.get("title"))})

        front = {
            "layout": "article",
            "title": clean_ws(article.get("title")) or f"Материал {pid}",
            "page_id": pid,
            "permalink": f"/articles/{pid}.html",
            "breadcrumbs": breadcrumbs,
            "comments_count": int(article.get("comments_count") or 0),
            "source_url": article.get("url"),
            "source_wayback": (article.get("source") or {}).get("wayback_url"),
            "source_file": (article.get("source") or {}).get("file"),
        }
        if article.get("subtitle"):
            front["subtitle"] = clean_ws(article["subtitle"])
        if article.get("author"):
            front["author"] = clean_ws(article["author"])
        if article.get("published_at"):
            front["date"] = article["published_at"]
        if article.get("recovered_from_pdf"):
            front["recovered_from_pdf"] = True
            front["pdf_pages"] = article.get("pdf_pages")
        if int(article.get("comments_count") or 0) > 0:
            front["comments_url"] = f"/comments/{pid}.html"
        description = clean_ws(article.get("content_text"))[:240]
        if description:
            front["description"] = description

        out = SITE / "articles" / f"{pid}.md"
        override = OVERRIDES / "articles" / f"{pid}.md"
        if override.is_file():
            override_text = override.read_text(encoding="utf-8")
            if override_text.startswith("---\n"):
                # A full override with its own front matter.
                out.write_text(override_text, encoding="utf-8")
            else:
                # A body-only override; metadata still comes from the archive.
                out.write_text(
                    front_matter(front) + override_text.rstrip() + "\n",
                    encoding="utf-8",
                )
        else:
            body = render_markdown(
                article, local_pages, article_pids, assets,
                file_assets, url_to_local, missing_images,
            )
            out.write_text(front_matter(front) + body, encoding="utf-8")
        if i % 250 == 0:
            print(f"  {i}/{len(articles)} articles...", flush=True)

    # ------------------------------------------------------------------
    # Comment pages, paginated by 100 comments.
    # ------------------------------------------------------------------
    print("Writing comment pages...", flush=True)
    comment_pages_written = 0
    comments_written = 0
    for pid in sorted(articles):
        article = articles[pid]
        comments = article.get("comments") or []
        if not comments:
            continue
        article_title = clean_ws(article.get("title")) or f"Материал {pid}"
        chunks = [
            comments[i:i + COMMENTS_PER_PAGE]
            for i in range(0, len(comments), COMMENTS_PER_PAGE)
        ]
        page_by_comment: dict[int, int] = {}
        for page_no, chunk in enumerate(chunks, 1):
            for comment in chunk:
                page_by_comment[int(comment["id"])] = page_no

        def comments_url(page_no: int) -> str:
            return (
                f"/comments/{pid}.html"
                if page_no == 1
                else f"/comments/{pid}-{page_no}.html"
            )

        def comments_file(page_no: int) -> str:
            return (
                f"{pid}.html"
                if page_no == 1
                else f"{pid}-{page_no}.html"
            )

        for page_no, chunk in enumerate(chunks, 1):
            blocks = []
            for comment in chunk:
                cid = int(comment["id"])
                depth = int(comment.get("depth") or 1)
                author = html.escape(clean_ws(comment.get("author")) or "Аноним")
                date_text = clean_ws(
                    comment.get("published_at_text") or comment.get("published_at") or ""
                )
                meta = [f'<span class="comment-author">{author}</span>']
                if date_text:
                    meta.append(
                        f'<time datetime="{html.escape(comment.get("published_at") or "")}">'
                        f'{html.escape(date_text)}</time>'
                    )
                meta.append(
                    f'<a class="comment-permalink" href="#comment-{cid}">#</a>'
                )
                parent_id = comment.get("parent_id")
                if parent_id is not None:
                    parent_id = int(parent_id)
                    parent_page = page_by_comment.get(parent_id)
                    if parent_page:
                        parent_file = (
                            f"{pid}.html"
                            if parent_page == 1
                            else f"{pid}-{parent_page}.html"
                        )
                        meta.append(
                            f'<a class="comment-parent" '
                            f'href="{parent_file}#comment-{parent_id}">'
                            f'в ответ на комментарий</a>'
                        )
                content_html = render_comment_html(
                    comment, local_pages, article_pids, assets,
                    file_assets, url_to_local,
                )
                blocks.append(
                    f'<div class="comment depth-{min(depth, 10)}" id="comment-{cid}">\n'
                    f'  <div class="comment-meta">{" ".join(meta)}</div>\n'
                    f'  <div class="comment-content">{content_html}</div>\n'
                    f'</div>'
                )
            body = "\n".join(blocks) + "\n"
            page_title = f"Комментарии к статье: {article_title}"
            if len(chunks) > 1:
                page_title += f" — страница {page_no}"
            crumbs = [
                {"title": article_title, "url": f"/articles/{pid}.html"},
                {
                    "title": (
                        "Комментарии"
                        if len(chunks) == 1
                        else f"Комментарии, страница {page_no}"
                    )
                },
            ]
            front = {
                "layout": "comments",
                "title": page_title,
                "permalink": comments_url(page_no),
                "article_page_id": pid,
                "article_title": article_title,
                "article_url": f"/articles/{pid}.html",
                "comments_count": len(comments),
                "page_number": page_no,
                "pages_total": len(chunks),
                "breadcrumbs": crumbs,
            }
            if page_no > 1:
                front["prev_url"] = comments_url(page_no - 1)
            if page_no < len(chunks):
                front["next_url"] = comments_url(page_no + 1)
            out = SITE / "comments" / comments_file(page_no)
            out.write_text(front_matter(front) + body, encoding="utf-8")
            comment_pages_written += 1
            comments_written += len(chunk)

    print(
        f"Wrote {comment_pages_written} comment pages "
        f"({comments_written} comments).",
        flush=True,
    )

    # ------------------------------------------------------------------
    # Category pages.
    # ------------------------------------------------------------------
    print("Writing category pages...", flush=True)
    for prefix, count in sorted(prefix_counts.items(), key=lambda kv: (len(kv[0]), kv[0])):
        slug = slug_map[prefix]
        title = prefix[-1]
        full_title = " / ".join(prefix)
        crumbs = category_breadcrumbs(prefix, slug_map)

        children = []
        for other, other_count in prefix_counts.items():
            if len(other) == len(prefix) + 1 and other[:len(prefix)] == prefix:
                children.append((other, other_count))
        children.sort(key=lambda x: (-x[1], x[0][-1]))

        pids = sorted(
            prefix_articles[prefix],
            key=lambda p: (articles[p].get("published_at") or "", p),
            reverse=True,
        )

        lines: list[str] = []
        lines.append(f"В разделе: **{count}** материалов.\n")
        if children:
            lines.append("## Подразделы\n")
            for child, child_count in children:
                child_slug = slug_map[child]
                lines.append(
                    f"- [{child[-1]}](../categories/{child_slug}.html) — {child_count}"
                )
            lines.append("")
        lines.append("## Материалы\n")
        for p in pids:
            a = articles[p]
            date = a.get("published_at") or ""
            suffix = f" — <span class=\"date\">{date}</span>" if date else ""
            lines.append(f"- [{clean_ws(a.get('title'))}](../articles/{p}.html){suffix}")
        lines.append("")

        front = {
            "layout": "category",
            "title": title,
            "full_title": full_title,
            "permalink": f"/categories/{slug}.html",
            "breadcrumbs": crumbs,
            "description": f"Материалы раздела «{full_title}» на Генофонд.рф",
        }
        (SITE / "categories" / f"{slug}.md").write_text(
            front_matter(front) + "\n".join(lines), encoding="utf-8"
        )

    # ------------------------------------------------------------------
    # Navigation data.
    # ------------------------------------------------------------------
    top_prefixes = [p for p in prefix_counts if len(p) == 1]
    top_prefixes.sort(key=lambda p: (-prefix_counts[p], p[0]))
    left = [{"title": "Главная", "url": "/"}]
    for prefix in top_prefixes:
        left.append({
            "title": prefix[0],
            "url": f"/categories/{slug_map[prefix]}.html",
            "count": prefix_counts[prefix],
        })
    left.append({"title": "О сайте", "url": "/about.html"})

    right_groups = []
    for parent in top_prefixes:
        if prefix_counts[parent] < 5:
            continue
        children = [
            p for p in prefix_counts
            if len(p) == 2 and p[0] == parent[0]
        ]
        if not children:
            continue
        children.sort(key=lambda p: (-prefix_counts[p], p[1]))
        right_groups.append({
            "title": parent[0],
            "url": f"/categories/{slug_map[parent]}.html",
            "children": [
                {
                    "title": p[1],
                    "url": f"/categories/{slug_map[p]}.html",
                    "count": prefix_counts[p],
                }
                for p in children[:14]
            ],
        })
    right_groups = right_groups[:8]

    featured = sorted(
        articles.values(),
        key=lambda a: (int(a.get("comments_count") or 0), a.get("published_at") or ""),
        reverse=True,
    )[:20]
    featured_data = [
        {
            "title": clean_ws(a.get("title")),
            "url": f"/articles/{a['page_id']}.html",
            "comments_count": int(a.get("comments_count") or 0),
        }
        for a in featured
        if int(a.get("comments_count") or 0) > 0
    ]

    nav = {"left": left, "right_groups": right_groups}
    with open(SITE / "_data" / "navigation.yml", "w", encoding="utf-8") as f:
        yaml.safe_dump(nav, f, allow_unicode=True, sort_keys=False, width=120)
    with open(SITE / "_data" / "featured.yml", "w", encoding="utf-8") as f:
        yaml.safe_dump(featured_data, f, allow_unicode=True, sort_keys=False, width=120)

    # ------------------------------------------------------------------
    # Home page and about page.
    # ------------------------------------------------------------------
    latest = sorted(
        articles.values(),
        key=lambda a: (a.get("published_at") or "", a["page_id"]),
        reverse=True,
    )[:40]
    home_lines = [
        "Статическая версия научно-просветительского портала **Генофонд.рф**.",
        "",
        "Здесь собраны статьи, заметки, дискуссии и другие материалы о генетике, "
        "антропологии, археологии и этногенезе, сохранённые из веб-архива.",
        "",
        "## Последние материалы",
        "",
    ]
    for a in latest:
        date = a.get("published_at") or ""
        suffix = f" — <span class=\"date\">{date}</span>" if date else ""
        home_lines.append(f"- [{clean_ws(a.get('title'))}](articles/{a['page_id']}.html){suffix}")
    home_lines.extend(["", "## Разделы", ""])
    for prefix in top_prefixes:
        home_lines.append(
            f"- [{prefix[0]}](categories/{slug_map[prefix]}.html) — {prefix_counts[prefix]}"
        )
    home_lines.append("")
    home_front = {
        "layout": "default",
        "title": "Главная",
        "permalink": "/",
        "description": "Архив научно-просветительского портала Генофонд.рф",
    }
    (SITE / "index.md").write_text(front_matter(home_front) + "\n".join(home_lines), encoding="utf-8")

    recovered_count = sum(1 for a in articles.values() if a.get("recovered_from_pdf"))
    about_lines = [
        "Это статическая архивная версия материалов сайта **Генофонд.рф**, "
        "собранная из веб-архива и, где это было возможно, из свежей копии сайта.",
        "",
        "Тексты статей и метаданные извлечены из сохранённых страниц, перекрёстные ссылки "
        "между материалами по возможности сохранены. В архивной версии доступны документы, изображения, "
        "аудиозаписи с исходного сайта.",
        "",
        f"Всего {len(articles)} статей. К статьям сохранены комментарии пользователей.",
    ]
    if recovered_count:
        about_lines += [
            "",
            f"{recovered_count} статей были доступны лишь в pdf-версиях. Текст этих статей восстановлен, "
            "изображения добавлены в конец статьи, так для pdf сложно автоматически распознать фактическое "
            "расположение изображений в тексте.",
        ]
    about_lines += [
        "",
        "Инструменты архивации опубликованы на Github: <https://github.com/shurshur/genofondrf-archive>.",
        "",
        "Команда оригинального сайта «Генофонд.рф»:",
        "",
        "* **Балановский Олег Павлович***, координатор сайта, д.б.н., "
        "рук. лаборатории геномной географии Института общей генетики РАН.",
        "* **Клейн Лев Самуилович**, научный редактор гуманитарных исследований, "
        "профессор, д.и.н., археолог, историк.",
        "* **Балановская Елена Владимировна**, научный редактор естественнонаучных исследований, "
        "профессор, д.б.н., зав. лаб. популяционной генетики человека Медико-генетического центра.",
        "* **Маркина Надежда Вячеславовна**, редактор сайта, "
        "к.б.н., с.н.с. Института общей генетики РАН, научный журналист",
    ]
    about_front = {
        "layout": "page",
        "title": "О сайте",
        "permalink": "/about.html",
        "breadcrumbs": [{"title": "О сайте"}],
    }
    (SITE / "about.md").write_text(
        front_matter(about_front) + "\n".join(about_lines) + "\n", encoding="utf-8"
    )

    # ------------------------------------------------------------------
    # README.
    # ------------------------------------------------------------------
    site_bytes = sum(
        p.stat().st_size
        for p in SITE.rglob("*")
        if p.is_file() and "_site" not in p.relative_to(SITE).parts
    )
    readme = f"""# Генофонд.рф — статическая Markdown-версия

Каталог `site` — это Jekyll-совместимый статический сайт, который можно
опубликовать на GitHub Pages.

## Состав

- `articles/` — {len(articles)} Markdown-файлов статей с YAML front matter.
- `categories/` — {len(prefix_counts)} страниц разделов.
- `comments/` — {comment_pages_written} страниц комментариев (по {COMMENTS_PER_PAGE} на страницу).
- `_layouts/`, `_includes/`, `_data/` — общий layout, меню и данные.
- `assets/images/` — {len(set(assets.values()))} изображений, включая крупные оригиналы.
- `assets/files/` — {len(set(file_assets.values()))} файлов PDF, MP3, DOC, ZIP и других.
- `assets/css/style.css` — оформление в духе оригинального сайта.
- `favicon.png`, `favicon.ico` — иконка сайта (512×512 PNG и ICO).
- `index.md`, `about.md` — главная страница и страница «О сайте».

## Публикация на GitHub Pages

1. Скопируйте содержимое каталога `site` в корень репозитория (или настройте
   GitHub Pages на публикацию из этого каталога).
2. Включите GitHub Pages для ветки.
3. При необходимости задайте `baseurl` в `_config.yml`, если сайт публикуется
   в подкаталоге (`https://user.github.io/repository/`).

Локальный просмотр (если установлен Jekyll):

```bash
cd site
bundle exec jekyll serve
```

или:

```bash
cd site
jekyll serve
```

## Особенности

- Внутренние ссылки между статьями переписаны на `articles/<page_id>.html`.
- Изображения, на которые ссылаются статьи и комментарии, скопированы в
  `assets/images`, включая крупные оригиналы для ссылок «открыть полностью».
- PDF, MP3, DOC, ZIP и другие файлы из `library`, `wp-content/uploads` и
  `_hosts` скопированы в `assets/files`; ссылки в текстах переписаны на них.
- Аудиозаписи оформлены встроенными HTML5-плеерами.
- Для статей с комментариями созданы отдельные страницы `comments/<page_id>.html`.
  Комментарии собраны из всех архивных версий страницы и разбиты по
  {COMMENTS_PER_PAGE} на страницу.

## Размер

Каталог `site` занимает около **{site_bytes / (1024 ** 3):.1f} ГБ** из-за
крупных оригиналов изображений и медиафайлов. Это может превышать
рекомендуемый лимит GitHub Pages; при необходимости крупные файлы можно
вынести в отдельное хранилище, сохранив структуру ссылок.
"""
    (SITE / "README.md").write_text(readme, encoding="utf-8")

    print(
        f"Done: {len(articles)} articles, {len(prefix_counts)} categories, "
        f"{len(assets)} images. Site: {SITE}",
        flush=True,
    )
    if missing_images:
        print(f"Missing/uncopied local images: {len(missing_images)} unique paths", flush=True)

    extra_builder = ROOT / "build_extra_sections.py"
    if extra_builder.exists() and os.environ.get("GENOFOND_SKIP_EXTRA") != "1":
        print("Running extra sections builder...", flush=True)
        subprocess.run([sys.executable, str(extra_builder)], check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
