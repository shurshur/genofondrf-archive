#!/usr/bin/env python3
"""Extract article texts, metadata and comments from the static Genofond archive.

The archive in ./public is a flattened webarchive_downloader_rust dump.  Every
downloaded HTML file begins with a comment that contains the original Wayback
Machine URL, for example:

    <!-- Archived from Wayback Machine:
    https://web.archive.org/web/20260807120059/https://xn--.../?page_id=36501 -->

We use that comment to get the original page_id, the capture timestamp and the
content-pagination number.  Article bodies are in <div id="article-content">.
Comments are in <article id="comment-N" class="comment"> and may be spread over
several archived captures (cpage=..., all_comments=1, ...).

Output: one pretty-printed JSON file per original page_id in ./articles_json,
plus an index.json with a short summary of all extracted articles.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

from bs4 import BeautifulSoup, NavigableString

ROOT = Path(__file__).resolve().parent
PUBLIC = ROOT / "public"
OUT_DIR = ROOT / "articles_json"

HEADER_RE = re.compile(r"<!--\s*Archived from Wayback Machine:\s*(\S+)\s*-->")
WB_RE = re.compile(r"^https?://web\.archive\.org/web/(\d{14})(?:[a-z_]*)?/(.*)$", re.I)
COMMENT_ID_RE = re.compile(r"^comment-(\d+)$")
LI_COMMENT_ID_RE = re.compile(r"^li-comment-(\d+)$")

BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3",
    "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
    "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
}


def clean_ws(value: str | None) -> str:
    """Collapse all whitespace (including NBSP) into single spaces."""
    if not value:
        return ""
    return re.sub(r"\s+", " ", value.replace("\xa0", " ")).strip()


def node_text(node) -> str:
    """Extract readable text while keeping block boundaries."""
    chunks: list[str] = []

    def walk(el) -> None:
        if isinstance(el, NavigableString):
            chunks.append(str(el))
            return
        name = getattr(el, "name", None)
        if name in {"script", "style", "noscript"}:
            return
        if name == "br":
            chunks.append("\n")
            return
        if name in BLOCK_TAGS:
            chunks.append("\n")
        for child in el.children:
            walk(child)
        if name in BLOCK_TAGS:
            chunks.append("\n")

    walk(node)

    text = "".join(chunks).replace("\r", "\n")
    lines = [re.sub(r"[ \t\f\v]+", " ", line).strip() for line in text.split("\n")]
    out: list[str] = []
    for line in lines:
        if line:
            out.append(line)
        elif out and out[-1] != "":
            out.append("")
    return "\n".join(out).strip()


def timestamp_to_iso(ts: str) -> str:
    return f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]}T{ts[8:10]}:{ts[10:12]}:{ts[12:14]}Z"


def parse_date(raw: str | None) -> str | None:
    if not raw:
        return None
    m = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", raw)
    if not m:
        return None
    day, month, year = m.groups()
    return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"


def parse_wayback(wb_url: str) -> dict | None:
    m = WB_RE.match(wb_url)
    if not m:
        return None
    ts, original = m.group(1), m.group(2)
    parsed = urlparse(original)
    query = parse_qs(parsed.query, keep_blank_values=True)

    raw_page_id = None
    for key, values in query.items():
        # page_id, page id, Page_id, page%20id (already decoded by parse_qs)
        if re.sub(r"[\s_]+", "", key).lower() == "pageid" and values:
            raw_page_id = values[0]
            break
    if raw_page_id is None:
        # Handles rare malformed keys such as "page%20id" or "page-id".
        m2 = re.search(r"(?i)page[\s_-]*id\s*=\s*([^&]*)", unquote(parsed.query))
        if m2:
            raw_page_id = m2.group(1)

    page_id = None
    if raw_page_id is not None:
        m3 = re.match(r"\s*(\d+)", raw_page_id)
        if m3:
            page_id = int(m3.group(1))

    page_number = 1
    page_values = query.get("page")
    if page_values:
        m4 = re.match(r"\s*(\d+)", page_values[0])
        if m4:
            page_number = int(m4.group(1))

    return {
        "timestamp": ts,
        "archived_at": timestamp_to_iso(ts),
        "original_url": original,
        "page_id": page_id,
        "page_number": page_number,
        "query": {k: v for k, v in query.items()},
    }


def first_direct_child(node, name: str, class_name: str | None = None):
    if node is None:
        return None
    for child in node.children:
        if getattr(child, "name", None) != name:
            continue
        if class_name is None:
            return child
        if class_name in (child.get("class") or []):
            return child
    return None


def extract_article_metadata(soup: BeautifulSoup, main, article_content):
    title = None
    if main is not None:
        for h2 in main.find_all("h2", recursive=False):
            text = clean_ws(h2.get_text(" ", strip=True))
            if text and text not in {"Доска объявлений", "Избранное"}:
                title = text
                break
    if not title and soup.title:
        title = clean_ws(soup.title.get_text(" ", strip=True))
        title = re.sub(r"\s*\|\s*Генофонд РФ\s*$", "", title).strip() or None

    date_raw = None
    if main is not None:
        date_el = first_direct_child(main, "p", "post-date")
        if date_el:
            date_raw = clean_ws(date_el.get_text(" ", strip=True))

    breadcrumbs: list[str] = []
    if main is not None:
        bc = main.find("div", class_="dp_breadcrumb_main")
        if bc:
            for part in bc.stripped_strings:
                part = clean_ws(part)
                if part and part not in {"/", "›", "»"}:
                    breadcrumbs.append(part)
            if breadcrumbs and breadcrumbs[0].lower() in {
                "генофонд.рф", "генофонд.рф /", "генофонд рф",
            }:
                breadcrumbs = breadcrumbs[1:]

    author_parts: list[str] = []
    subtitle = ""
    thumb_caption = ""
    thumb_image = None
    if main is not None:
        for child in main.children:
            if child is article_content:
                break
            if getattr(child, "name", None) is None:
                continue
            classes = child.get("class") or []
            if "page_thumb" in classes:
                thumb_caption = clean_ws(child.get_text(" ", strip=True))
                img = child.find("img")
                if img:
                    thumb_image = {
                        "src": img.get("src"),
                        "alt": clean_ws(img.get("alt")),
                    }
            elif "subtitle" in classes:
                subtitle = clean_ws(child.get_text(" ", strip=True))
            elif child.name == "div" and not classes:
                text = clean_ws(child.get_text(" ", strip=True))
                if text:
                    author_parts.append(text)

    return {
        "title": title,
        "published_at": parse_date(date_raw),
        "published_at_raw": date_raw or None,
        "author": "; ".join(author_parts) if author_parts else None,
        "subtitle": subtitle or None,
        "breadcrumbs": breadcrumbs,
        "thumbnail": thumb_image,
        "thumbnail_caption": thumb_caption or None,
    }


def extract_comments(soup: BeautifulSoup, meta: dict) -> list[dict]:
    comments: list[dict] = []
    for art in soup.find_all("article", class_="comment"):
        m = COMMENT_ID_RE.match(art.get("id", ""))
        if not m:
            continue
        cid = int(m.group(1))

        li = art.find_parent("li")
        parent_id = None
        depth = None
        if li is not None:
            for cls in li.get("class") or []:
                dm = re.match(r"depth-(\d+)$", cls)
                if dm:
                    depth = int(dm.group(1))
            ul = li.find_parent("ul")
            if ul is not None and "children" in (ul.get("class") or []):
                parent_li = ul.find_parent("li")
                if parent_li is not None:
                    pm = LI_COMMENT_ID_RE.match(parent_li.get("id", ""))
                    if pm:
                        parent_id = int(pm.group(1))

        cite = art.find("cite", class_="fn")
        if cite is None:
            cite = art.select_one(".comment-author .fn")
        author = clean_ws(cite.get_text(" ", strip=True)) if cite else ""

        time_el = art.find("time")
        published_at = time_el.get("datetime") if time_el else None
        published_at_text = (
            clean_ws(time_el.get_text(" ", strip=True)) if time_el else ""
        )

        content_el = art.find("div", class_="comment-content")
        if content_el is None:
            content_el = art.find("div", class_="comment-body")
        if content_el is None:
            content_html = ""
            content_text = ""
        else:
            for tag in content_el.find_all(["script", "style"]):
                tag.decompose()
            content_html = content_el.decode_contents().strip()
            content_text = node_text(content_el)

        comments.append({
            "id": cid,
            "parent_id": parent_id,
            "depth": depth,
            "author": author or None,
            "published_at": published_at or None,
            "published_at_text": published_at_text or None,
            "content_html": content_html,
            "content_text": content_text,
            "_archived_at": meta["archived_at"],
            "_source_file": meta["source_file"],
            "_wayback_url": meta["wayback_url"],
        })
    return comments


def extract_file(path_str: str) -> dict | None:
    path = Path(path_str)
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            page = f.read()
    except OSError as exc:
        return {"_error": f"{path.name}: {exc}"}

    m = HEADER_RE.search(page[:8192])
    if not m:
        return None
    wb_url = m.group(1)
    meta = parse_wayback(wb_url)
    if meta is None:
        return None

    has_article = (
        'id="article-content"' in page
        or "id='article-content'" in page
        or 'class="dialog"' in page
        or "class='dialog'" in page
    )
    has_comments = (
        'class="comment"' in page or "class='comment'" in page
    )
    if not has_article and not has_comments:
        return None
    if meta["page_id"] is None:
        return None

    try:
        soup = BeautifulSoup(page, "lxml")
    except Exception as exc:  # noqa: BLE001 - keep the extraction going
        return {"_error": f"{path.name}: parse error: {exc}"}

    result = {
        "page_id": meta["page_id"],
        "page_number": meta["page_number"],
        "archived_at": meta["archived_at"],
        "wayback_url": wb_url,
        "original_url": meta["original_url"],
        "source_file": path.name,
        "article": None,
        "comments": [],
    }

    article_el = None
    if has_article:
        article_el = soup.find("div", id="article-content")
        if article_el is None:
            # A few special pages (e.g. "Диалоги наук") use div.dialog
            # instead of div#article-content.
            article_el = soup.find("div", class_="dialog")
    if article_el is not None:
        main = soup.find("div", id="page-main-content")
        article_meta = extract_article_metadata(soup, main, article_el)
        for tag in article_el.find_all(["script", "style"]):
            tag.decompose()
        content_html = article_el.decode_contents().strip()
        content_text = node_text(article_el)
        article_meta["content_html"] = content_html
        article_meta["content_text"] = content_text
        result["article"] = article_meta

    if has_comments:
        result["comments"] = extract_comments(soup, result)

    return result


def usable_article(rec: dict) -> bool:
    art = rec.get("article")
    if not art:
        return False
    title = (art.get("title") or "").strip()
    html = (art.get("content_html") or "").strip()
    text = (art.get("content_text") or "").strip()
    if not title or title.startswith("Все комментарии к статье:"):
        return False
    if len(text) < 20 and len(html) < 100:
        return False
    # Reject captures that were decoded as binary garbage.
    if text:
        bad = sum(1 for ch in text if ch == "\ufffd" or (ord(ch) < 32 and ch not in "\n\t"))
        if bad / max(1, len(text)) > 0.02:
            return False
    return True


def better_comment(new: dict, old: dict | None) -> bool:
    if old is None:
        return True
    new_key = (new.get("_archived_at") or "", len(new.get("content_text") or ""))
    old_key = (old.get("_archived_at") or "", len(old.get("content_text") or ""))
    return new_key > old_key


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=min(8, os.cpu_count() or 1))
    parser.add_argument("--limit", type=int, default=0,
                        help="process only the first N candidate files (debug)")
    args = parser.parse_args()

    files = sorted(str(p) for p in PUBLIC.glob("*.html"))
    if args.limit:
        files = files[:args.limit]

    started = time.time()
    print(f"Scanning {len(files)} files with {args.workers} workers...", flush=True)

    article_candidates: dict[int, list[dict]] = {}
    comments_by_page: dict[int, dict[int, dict]] = {}
    errors: list[str] = []

    def consume(rec: dict | None) -> None:
        if not rec:
            return
        if "_error" in rec:
            errors.append(rec["_error"])
            return
        pid = rec["page_id"]
        if rec.get("article") is not None:
            article_candidates.setdefault(pid, []).append(rec)
        for comment in rec.get("comments") or []:
            bucket = comments_by_page.setdefault(pid, {})
            old = bucket.get(comment["id"])
            if better_comment(comment, old):
                bucket[comment["id"]] = comment

    if args.workers <= 1:
        for i, path in enumerate(files, 1):
            consume(extract_file(path))
            if i % 250 == 0:
                print(f"  {i}/{len(files)} files...", flush=True)
    else:
        ctx = mp.get_context("fork") if hasattr(os, "fork") else mp.get_context()
        with ctx.Pool(processes=args.workers, maxtasksperchild=100) as pool:
            for i, rec in enumerate(
                pool.imap_unordered(extract_file, files, chunksize=4), 1
            ):
                consume(rec)
                if i % 500 == 0:
                    print(f"  {i}/{len(files)} files...", flush=True)

    print(
        f"Parsed files. Article page_ids: {len(article_candidates)}, "
        f"page_ids with comments: {len(comments_by_page)}, "
        f"errors: {len(errors)}",
        flush=True,
    )

    OUT_DIR.mkdir(parents=True, exist_ok=True)

    # Build one result per page_id that has at least one usable article capture.
    index_items: list[dict] = []
    total_comments = 0
    multipage_articles = 0
    missing_dates = 0

    for pid in sorted(article_candidates):
        candidates = article_candidates[pid]

        # For articles split into content pages (?page=2, ...) keep the newest
        # usable capture for every page number independently.
        by_page: dict[int, list[dict]] = {}
        for rec in candidates:
            if usable_article(rec):
                by_page.setdefault(rec["page_number"], []).append(rec)
        if not by_page:
            continue

        selected_pages: list[dict] = []
        for page_number in sorted(by_page):
            rec = max(
                by_page[page_number],
                key=lambda r: (
                    r["archived_at"],
                    len((r.get("article") or {}).get("content_text") or ""),
                ),
            )
            selected_pages.append(rec)

        main_rec = selected_pages[0]
        main_art = main_rec["article"]

        # Some old/static captures have no date or author.  Fill those fields
        # from any other usable capture of the same page_id.
        def first_nonempty(field: str):
            value = main_art.get(field)
            if value:
                return value
            for rec in selected_pages[1:]:
                value = (rec.get("article") or {}).get(field)
                if value:
                    return value
            for rec in candidates:
                if not usable_article(rec):
                    continue
                value = (rec.get("article") or {}).get(field)
                if value:
                    return value
            return value

        title = first_nonempty("title")
        published_at = first_nonempty("published_at")
        published_at_raw = first_nonempty("published_at_raw")
        author = first_nonempty("author")
        subtitle = first_nonempty("subtitle")
        breadcrumbs = first_nonempty("breadcrumbs")
        thumbnail = first_nonempty("thumbnail")
        thumbnail_caption = first_nonempty("thumbnail_caption")

        page_records = []
        for rec in selected_pages:
            art = rec["article"]
            page_records.append({
                "page": rec["page_number"],
                "archived_at": rec["archived_at"],
                "wayback_url": rec["wayback_url"],
                "source_file": rec["source_file"],
                "content_html": art.get("content_html") or "",
                "content_text": art.get("content_text") or "",
            })

        full_html = "\n\n".join(p["content_html"] for p in page_records)
        full_text = "\n\n".join(p["content_text"] for p in page_records)

        page_comments = comments_by_page.get(pid, {})
        comments = []
        for c in page_comments.values():
            comments.append({
                "id": c["id"],
                "parent_id": c["parent_id"],
                "depth": c["depth"],
                "author": c["author"],
                "published_at": c["published_at"],
                "published_at_text": c["published_at_text"],
                "content_html": c["content_html"],
                "content_text": c["content_text"],
                "url": f"https://генофонд.рф/?page_id={pid}#comment-{c['id']}",
            })
        comments.sort(key=lambda c: (c.get("published_at") or "", c["id"]))

        result = {
            "page_id": pid,
            "url": f"https://генофонд.рф/?page_id={pid}",
            "title": title,
            "subtitle": subtitle,
            "author": author,
            "published_at": published_at,
            "published_at_raw": published_at_raw,
            "breadcrumbs": breadcrumbs or [],
            "thumbnail": thumbnail or None,
            "thumbnail_caption": thumbnail_caption or None,
            "source": {
                "file": main_rec["source_file"],
                "wayback_url": main_rec["wayback_url"],
                "archived_at": main_rec["archived_at"],
            },
            "pages_count": len(page_records),
            "content_html": full_html,
            "content_text": full_text,
            "comments_count": len(comments),
            "comments": comments,
        }
        if len(page_records) > 1:
            result["pages"] = page_records
            multipage_articles += 1
        if not published_at:
            missing_dates += 1

        out_path = OUT_DIR / f"{pid}.json"
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
            f.write("\n")

        total_comments += len(comments)
        index_items.append({
            "page_id": pid,
            "title": title,
            "published_at": published_at,
            "comments_count": len(comments),
            "pages_count": len(page_records),
            "file": out_path.name,
        })

    index = {
        "source_archive": str(PUBLIC.relative_to(ROOT)),
        "articles_count": len(index_items),
        "comments_count": total_comments,
        "multipage_articles": multipage_articles,
        "articles_without_date": missing_dates,
        "articles": index_items,
    }
    with open(OUT_DIR / "index.json", "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=2)
        f.write("\n")

    elapsed = time.time() - started
    print(
        f"Wrote {len(index_items)} article files, {total_comments} comments "
        f"({multipage_articles} multipage articles) to {OUT_DIR} "
        f"in {elapsed:.1f}s.",
        flush=True,
    )
    if errors:
        print(f"Warnings/errors: {len(errors)}", flush=True)
        for line in errors[:20]:
            print(f"  {line}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
