#!/usr/bin/env python3
"""Merge the live-site wget copy in ./orig into articles_json.

The original site is preferred when present: its article texts, metadata and
comments are newer.  Web-archive data is kept for pages that are absent from
./orig, and comments found only in the web archive are preserved.

The script is a no-op when ./orig does not exist.
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs

from bs4 import BeautifulSoup

import extract_articles as ea

ROOT = Path(__file__).resolve().parent
ORIG = ROOT / "orig" / "xn--c1acc6aafa1c.xn--p1ai"
ARTICLES = ROOT / "articles_json"


def query_of(path: str) -> dict:
    if "index.html?" not in path:
        return {}
    return parse_qs(path.split("index.html?", 1)[1], keep_blank_values=True)


def pid_of(path: str) -> int | None:
    q = query_of(path)
    raw = q.get("page_id", [None])[0]
    return int(raw) if raw and raw.isdigit() else None


def file_meta(path: str) -> dict:
    p = Path(path)
    abs_path = p if p.is_absolute() else ROOT / p
    try:
        mtime = datetime.fromtimestamp(os.path.getmtime(abs_path), tz=timezone.utc)
        archived_at = mtime.isoformat().replace("+00:00", "Z")
    except OSError:
        archived_at = None
    try:
        source_file = str(abs_path.relative_to(ROOT))
    except ValueError:
        source_file = str(abs_path)
    return {
        "archived_at": archived_at,
        "source_file": source_file,
        "wayback_url": None,
    }


def parse_article(path: str) -> dict | None:
    try:
        pg = Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    if 'id="article-content"' not in pg:
        return None
    try:
        soup = BeautifulSoup(pg, "lxml")
    except Exception:
        return None
    main = soup.find("div", id="page-main-content")
    ac = soup.find("div", id="article-content")
    if ac is None:
        return None
    meta = ea.extract_article_metadata(soup, main, ac)
    for tag in ac.find_all(["script", "style"]):
        tag.decompose()
    content_html = ac.decode_contents().strip()
    content_text = ea.node_text(ac)
    q = query_of(path)
    try:
        page_number = int(q.get("page", ["1"])[0])
    except ValueError:
        page_number = 1
    pid = pid_of(path)
    if pid is None:
        return None
    return {
        "pid": pid,
        "page": page_number,
        "file": str(Path(path).relative_to(ROOT)),
        "mtime": os.path.getmtime(path),
        "meta": meta,
        "content_html": content_html,
        "content_text": content_text,
    }


def parse_comments(path: str) -> tuple[int | None, list[dict]]:
    pid = pid_of(path)
    if pid is None:
        return None, []
    try:
        pg = Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return pid, []
    if 'class="comment"' not in pg:
        return pid, []
    try:
        soup = BeautifulSoup(pg, "lxml")
    except Exception:
        return pid, []
    comments = ea.extract_comments(soup, file_meta(path))
    return pid, comments


def choose_comments(comments: list[dict]) -> dict[int, dict]:
    result: dict[int, dict] = {}
    for c in comments:
        cid = int(c["id"])
        clean = {k: v for k, v in c.items() if not k.startswith("_")}
        old = result.get(cid)
        if old is None:
            result[cid] = clean
        else:
            if len(clean.get("content_text") or "") > len(old.get("content_text") or ""):
                result[cid] = clean
    return result


def update_index() -> None:
    entries = []
    total_comments = 0
    multipage = 0
    without_date = 0
    for path in sorted(ARTICLES.glob("*.json")):
        if path.name == "index.json":
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        pc = int(data.get("pages_count") or 1)
        if pc > 1:
            multipage += 1
        if not data.get("published_at"):
            without_date += 1
        cc = int(data.get("comments_count") or 0)
        total_comments += cc
        item = {
            "page_id": int(data["page_id"]),
            "title": data.get("title"),
            "published_at": data.get("published_at"),
            "comments_count": cc,
            "pages_count": pc,
            "file": path.name,
        }
        if data.get("recovered_from_pdf"):
            item["recovered_from_pdf"] = True
        entries.append(item)
    entries.sort(key=lambda x: x["page_id"])
    index = {
        "source_archive": "public",
        "articles_count": len(entries),
        "comments_count": total_comments,
        "multipage_articles": multipage,
        "articles_without_date": without_date,
        "articles": entries,
    }
    (ARTICLES / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def main() -> int:
    if not ORIG.exists():
        print("orig archive not found; using web archive only.", flush=True)
        return 0

    print("Scanning orig archive...", flush=True)
    all_files = [str(p) for p in ORIG.glob("index.html*")]
    article_files = []
    comment_files = []
    for path in all_files:
        q = query_of(path)
        if "page_id" not in q:
            continue
        keys = set(q)
        if keys <= {"page_id", "page"}:
            article_files.append(path)
        comment_files.append(path)

    print(
        f"orig files: {len(all_files)}, article candidates: {len(article_files)}, "
        f"comment candidates: {len(comment_files)}",
        flush=True,
    )

    ctx = mp.get_context("fork") if hasattr(os, "fork") else mp.get_context()
    workers = min(8, os.cpu_count() or 1)
    with ctx.Pool(processes=workers, maxtasksperchild=100) as pool:
        article_rows = list(
            pool.imap_unordered(parse_article, article_files, chunksize=4)
        )
    article_rows = [r for r in article_rows if r]

    by_pid: dict[int, dict[int, dict]] = defaultdict(dict)
    for row in article_rows:
        pid = row["pid"]
        page = row["page"]
        old = by_pid[pid].get(page)
        if old is None or len(row["content_text"]) > len(old["content_text"]):
            by_pid[pid][page] = row
    print(f"orig article page_ids: {len(by_pid)}", flush=True)

    target_pids = set(by_pid)
    with ctx.Pool(processes=workers, maxtasksperchild=100) as pool:
        comment_rows = list(
            pool.imap_unordered(parse_comments, comment_files, chunksize=8)
        )
    comments_by_pid: dict[int, dict[int, dict]] = defaultdict(dict)
    for pid, comments in comment_rows:
        if pid not in target_pids or not comments:
            continue
        comments_by_pid[pid] = choose_comments(comments)
    print(
        f"orig comments: {sum(len(v) for v in comments_by_pid.values())}",
        flush=True,
    )

    existing: dict[int, dict] = {}
    for path in ARTICLES.glob("*.json"):
        if path.name == "index.json":
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            existing[int(data["page_id"])] = data
        except Exception:
            pass

    updated = 0
    added = 0
    for pid, pages in sorted(by_pid.items()):
        selected = [pages[n] for n in sorted(pages)]
        if not selected:
            continue
        # Skip pages with no meaningful text (e.g. 36358).
        if len(selected[0]["content_text"].strip()) < 20 and not selected[0]["content_html"].strip():
            continue
        main = selected[0]
        old = existing.get(pid, {})
        old_meta = {
            "title": old.get("title"),
            "subtitle": old.get("subtitle"),
            "author": old.get("author"),
            "published_at": old.get("published_at"),
            "published_at_raw": old.get("published_at_raw"),
            "breadcrumbs": old.get("breadcrumbs"),
            "thumbnail": old.get("thumbnail"),
            "thumbnail_caption": old.get("thumbnail_caption"),
        }
        meta = {}
        for key in old_meta:
            meta[key] = main["meta"].get(key) or old_meta[key]
        title = meta.get("title") or old.get("title")
        if not title:
            continue
        breadcrumbs = meta.get("breadcrumbs") or []
        if breadcrumbs and breadcrumbs[-1] == title:
            pass
        elif title:
            breadcrumbs = breadcrumbs + [title]

        page_records = []
        for row in selected:
            page_records.append({
                "page": row["page"],
                "archived_at": file_meta(row["file"])["archived_at"],
                "wayback_url": None,
                "source_file": row["file"],
                "content_html": row["content_html"],
                "content_text": row["content_text"],
            })
        # Keep old extra pages if orig has fewer content pages.
        old_pages = old.get("pages") or []
        have_pages = {p["page"] for p in page_records}
        for p in old_pages:
            if p.get("page") not in have_pages:
                page_records.append(p)
        page_records.sort(key=lambda p: p["page"])
        full_html = "\n\n".join(p.get("content_html") or "" for p in page_records)
        full_text = "\n\n".join(p.get("content_text") or "" for p in page_records)

        merged_comments = {
            int(c["id"]): c for c in (old.get("comments") or []) if c.get("id") is not None
        }
        for cid, c in comments_by_pid.get(pid, {}).items():
            if cid not in merged_comments or len(c.get("content_text") or "") >= len(
                merged_comments[cid].get("content_text") or ""
            ):
                merged_comments[cid] = c
        comments = sorted(
            merged_comments.values(),
            key=lambda c: (c.get("published_at") or "", int(c["id"])),
        )

        article = {
            "page_id": pid,
            "url": f"https://генофонд.рф/?page_id={pid}",
            "title": title,
            "subtitle": meta.get("subtitle"),
            "author": meta.get("author"),
            "published_at": meta.get("published_at"),
            "published_at_raw": meta.get("published_at_raw"),
            "breadcrumbs": breadcrumbs,
            "thumbnail": meta.get("thumbnail"),
            "thumbnail_caption": meta.get("thumbnail_caption"),
            "source": {
                "file": main["file"],
                "wayback_url": None,
                "archived_at": file_meta(main["file"])["archived_at"],
                "format": "orig",
            },
            "pages_count": len(page_records),
            "content_html": full_html,
            "content_text": full_text,
            "comments_count": len(comments),
            "comments": comments,
        }
        if len(page_records) > 1:
            article["pages"] = page_records
        if old.get("restored_from_orig"):
            article["restored_from_orig"] = True
        if old.get("recovered_from_pdf"):
            # The HTML version is now available; no need for the PDF badge.
            article.pop("recovered_from_pdf", None)
            article.pop("pdf_pages", None)
        (ARTICLES / f"{pid}.json").write_text(
            json.dumps(article, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        if pid in existing:
            updated += 1
        else:
            added += 1

    update_index()
    print(f"orig merge done: updated {updated}, added {added}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
