#!/usr/bin/env python3
"""Prepare data for extra site sections.

Reads the older wayback_machine_downloader archive in ./all and the current
archive in ./public, and produces extra_data/*.json for:

  * page_id=34352 article
  * dictionary ("Словарик")
  * authors ("Об авторах и экспертах")
  * questions and answers
  * table of contents (page_id=7564)

Images referenced by these extra pages are copied into ./restored/images/.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup

import build_markdown_site as bm

ROOT = Path(__file__).resolve().parent
PUBLIC = ROOT / "public"
ALL = ROOT / "all"
ORIG = ROOT / "orig" / "xn--c1acc6aafa1c.xn--p1ai"
ARTICLES = ROOT / "articles_json"
RESTORED = ROOT / "restored"
EXTRA = ROOT / "extra_data"

HEADER_RE = re.compile(r"<!--\s*Archived from Wayback Machine:\s*(\S+)\s*-->")
WB_RE = re.compile(r"^https?://web\.archive\.org/web/(\d{14})(?:[a-z_]*)?/(.*)$", re.I)
PAGE_DIR_RE = re.compile(r"^\?page_id=(\d+)$")
GARBAGE_TITLES = ("Сергей Редин", "Срок регистрации домена истек")


def clean(value: str | None) -> str:
    return re.sub(r"\s+", " ", (value or "").replace("\xa0", " ")).strip()


def safe_name(name: str, used: dict[str, str], key: str) -> str:
    base = unquote(Path(name).name)
    stem, ext = os.path.splitext(base)
    stem = bm.slugify(stem, 90) or "image"
    ext = re.sub(r"[^A-Za-z0-9.]+", "", ext.lower())
    candidate = stem + ext
    if candidate in used and used[candidate] != key:
        h = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
        candidate = f"{stem}-{h}{ext}"
    used[candidate] = key
    return candidate


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def scan_public() -> dict[int, list[dict]]:
    result: dict[int, list[dict]] = defaultdict(list)
    for fn in PUBLIC.glob("*.html"):
        try:
            with open(fn, "rb") as f:
                head = f.read(4096)
        except OSError:
            continue
        if b"%PDF-" in head[:2048]:
            continue
        m = HEADER_RE.search(head.decode("utf-8", "ignore"))
        if not m:
            continue
        wm = WB_RE.match(m.group(1))
        if not wm:
            continue
        q = parse_qs(urlparse(wm.group(2)).query, keep_blank_values=True)
        raw = q.get("page_id", [None])[0]
        if not raw or not raw.isdigit():
            continue
        pid = int(raw)
        if any(k in q for k in ("feed", "cpage", "all_comments", "get_pdf", "redirect_to")):
            continue
        result[pid].append({
            "file": fn,
            "timestamp": wm.group(1),
            "query": q,
            "source": "public",
        })
    return result


def scan_all() -> dict[int, list[dict]]:
    result: dict[int, list[dict]] = defaultdict(list)
    base = ALL / "websites" / "генофонд.рф"
    if not base.exists():
        return result
    for dirpath, dirnames, filenames in os.walk(base):
        d = Path(dirpath)
        m = PAGE_DIR_RE.match(d.name)
        if not m or "index.html" not in filenames:
            continue
        idx = d / "index.html"
        if not idx.is_file():
            continue
        pid = int(m.group(1))
        result[pid].append({
            "file": idx,
            "timestamp": d.parent.name,
            "source": "all",
        })
    return result


def scan_orig() -> dict[int, list[dict]]:
    result: dict[int, list[dict]] = defaultdict(list)
    if not ORIG.exists():
        return result
    for fn in ORIG.glob("index.html*"):
        qs = str(fn).split("index.html", 1)[1]
        if not qs.startswith("?"):
            continue
        q = parse_qs(qs[1:], keep_blank_values=True)
        raw = q.get("page_id", [None])[0]
        if not raw or not raw.isdigit():
            continue
        try:
            ts = str(int(fn.stat().st_mtime))
        except OSError:
            ts = "0"
        result[int(raw)].append({
            "file": fn,
            "timestamp": ts,
            "query": q,
            "source": "orig",
        })
    return result


def source_of(path: Path) -> str:
    try:
        path.relative_to(ORIG)
        return "orig"
    except ValueError:
        pass
    try:
        path.relative_to(ALL)
        return "all"
    except ValueError:
        pass
    return "public"


def page_title(soup: BeautifulSoup) -> str:
    return clean(soup.title.get_text(" ", strip=True)) if soup.title else ""


def is_good_page(soup: BeautifulSoup) -> bool:
    title = page_title(soup)
    return bool(title) and not any(x in title for x in GARBAGE_TITLES)


def page_main_html(soup: BeautifulSoup, keep_h2: bool = False) -> str:
    main = soup.find("div", id="page-main-content")
    if main is None:
        return ""
    parts = []
    started = keep_h2
    for child in main.children:
        if getattr(child, "name", None) is None:
            continue
        if not started:
            if child.name == "h2":
                started = True
            continue
        if child.name in ("script", "style", "noscript"):
            continue
        if child.get("id") in ("comments", "respond"):
            break
        classes = child.get("class") or []
        if "dp_breadcrumb_main" in classes:
            continue
        if "similar-articles" in classes or "simlist" in classes:
            continue
        if "navigation-links" in classes or "page-links" in classes:
            continue
        if child.name == "hr":
            continue
        parts.append(str(child))
    return "".join(parts).strip()


def resolve_source_image(src: str, page_file: Path, source: str) -> Path | None:
    src = html.unescape(src or "").strip()
    if not src or src.startswith(("data:", "#")):
        return None
    if src.startswith(("http://", "https://")):
        o = urlparse(src)
        host = (o.hostname or "").lower()
        if not any(x in host for x in ("xn--c1acc6aafa1c", "генофонд")):
            return None
        path = unquote(o.path).lstrip("/")
    else:
        path = unquote(src.split("#", 1)[0].split("?", 1)[0]).lstrip("./")
    candidates = []
    if source == "all":
        candidates.append(page_file.parent / path)
    elif source == "orig":
        candidates.append(ORIG / path)
        candidates.append(page_file.parent / path)
        candidates.append(PUBLIC / path)
    else:
        candidates.append(PUBLIC / path)
        candidates.append(page_file.parent / path)
    candidates.append(ROOT / path)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def rewrite_images(content_html: str, page_file: Path, source: str,
                   group: str, used: dict[str, str]) -> str:
    soup = BeautifulSoup(content_html, "lxml")
    out_dir = RESTORED / "images" / group
    out_dir.mkdir(parents=True, exist_ok=True)
    for img in soup.find_all("img"):
        src = img.get("src") or ""
        src_file = resolve_source_image(src, page_file, source)
        if src_file is None:
            continue
        name = safe_name(src_file.name, used, f"{group}/{src_file}")
        dest = out_dir / name
        if not dest.exists() or dest.stat().st_size != src_file.stat().st_size:
            dest.write_bytes(src_file.read_bytes())
        img["src"] = f"images/{group}/{name}"
    for tag in soup.find_all(["html", "body"]):
        tag.unwrap()
    return str(soup)


def extract_article_34352() -> dict:
    orig_page = ORIG / "index.html?page_id=34352"
    if orig_page.exists():
        page_file = orig_page
        source_format = "orig"
        wayback_url = None
    else:
        page_file = ALL / "websites" / "генофонд.рф" / "20241204091326" / "?page_id=34352" / "index.html"
        source_format = "all"
        wayback_url = "https://web.archive.org/web/20241204091326/https://xn--c1acc6aafa1c.xn--p1ai/?page_id=34352"
    soup = BeautifulSoup(page_file.read_text(encoding="utf-8", errors="ignore"), "lxml")
    main = soup.find("div", id="page-main-content")
    ac = soup.find("div", id="article-content")
    if not ac:
        raise RuntimeError("34352 article-content not found")
    title = clean(main.find("h2", recursive=False).get_text(" ", strip=True))
    date_el = main.find("p", class_="post-date", recursive=False)
    date_raw = clean(date_el.get_text(" ", strip=True)) if date_el else ""
    date = None
    m = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", date_raw)
    if m:
        date = f"{int(m.group(3)):04d}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    bc = []
    bcd = main.find("div", class_="dp_breadcrumb_main")
    if bcd:
        bc = [clean(x) for x in bcd.stripped_strings if clean(x) not in ("/", "›", "»")]
    if bc and bc[0].lower().startswith("генофонд"):
        bc = bc[1:]
    if not bc or bc[-1] != title:
        bc = bc + [title]
    for tag in ac.find_all(["script", "style"]):
        tag.decompose()
    content_html = ac.decode_contents().strip()
    content_text = bm.node_text(ac) if hasattr(bm, "node_text") else ac.get_text("\n", strip=True)
    subtitle = ""
    author = ""
    for child in main.children:
        if getattr(child, "name", None) is None:
            continue
        if child is ac:
            break
        cls = child.get("class") or []
        if "subtitle" in cls:
            subtitle = clean(child.get_text(" ", strip=True))
        elif child.name == "div" and not cls:
            txt = clean(child.get_text(" ", strip=True))
            if txt:
                author = txt
    return {
        "page_id": 34352,
        "url": "https://генофонд.рф/?page_id=34352",
        "title": title,
        "subtitle": subtitle or None,
        "author": author or None,
        "published_at": date,
        "published_at_raw": date_raw or None,
        "breadcrumbs": bc,
        "thumbnail": None,
        "thumbnail_caption": None,
        "source": {
            "file": str(page_file.relative_to(ROOT)),
            "wayback_url": wayback_url,
            "archived_at": (
                datetime.fromtimestamp(page_file.stat().st_mtime, tz=timezone.utc)
                .isoformat().replace("+00:00", "Z")
                if source_format == "orig"
                else "2024-12-04T09:13:26Z"
            ),
            "format": source_format,
        },
        "pages_count": 1,
        "content_html": content_html,
        "content_text": content_text,
        "comments_count": 0,
        "comments": [],
    }


def prepare_dictionary(public_map: dict, all_map: dict, orig_map: dict) -> dict:
    index_file = PUBLIC / "index__q_5ccdeefce8ae1d34.html"
    soup = BeautifulSoup(index_file.read_text(encoding="utf-8", errors="ignore"), "lxml")
    table = soup.find("div", class_="sltable")
    if table is None:
        raise RuntimeError("dictionary table not found")
    # Local filename -> page_id for public files
    file_pid = {}
    for pid, rows in public_map.items():
        for row in rows:
            file_pid[row["file"].name] = pid
    terms = []
    seen = set()
    for a in table.find_all("a"):
        title = clean(a.get_text(" ", strip=True))
        href = a.get("href", "")
        pid = file_pid.get(os.path.basename(href.split("#")[0].split("?")[0]))
        if not title or not pid or pid in seen:
            continue
        seen.add(pid)
        terms.append((pid, title))
    used_images: dict[str, str] = {}
    entries = []
    for pid, title in terms:
        candidates = []
        for row in orig_map.get(pid, []):
            if set(row.get("query", {})) <= {"page_id"}:
                candidates.append(("99999999999999", row["file"], row["source"]))
        for row in public_map.get(pid, []):
            candidates.append((row["timestamp"], row["file"], row["source"]))
        for row in all_map.get(pid, []):
            candidates.append((row["timestamp"], row["file"], row["source"]))
        candidates.sort(reverse=True, key=lambda x: x[0])
        chosen = None
        for _, path, source in candidates:
            try:
                s = BeautifulSoup(path.read_text(encoding="utf-8", errors="ignore"), "lxml")
            except Exception:
                continue
            if not is_good_page(s):
                continue
            content = page_main_html(s)
            if len(clean(BeautifulSoup(content, "lxml").get_text(" ", strip=True))) < 10:
                continue
            chosen = (path, source, content)
            break
        if chosen is None:
            continue
        path, source, content = chosen
        content = rewrite_images(content, path, source, f"dictionary/{pid}", used_images)
        entries.append({
            "page_id": pid,
            "title": title,
            "letter": title[0].upper() if title else "?",
            "content_html": content,
            "source_file": str(path.relative_to(ROOT)),
        })
    # Intro text from the dictionary index
    intro_parts = []
    main = soup.find("div", id="page-main-content")
    if main:
        for child in main.children:
            if getattr(child, "name", None) == "p":
                txt = clean(child.get_text(" ", strip=True))
                if txt:
                    intro_parts.append(str(child))
    return {"intro_html": "".join(intro_parts), "terms": entries}


def prepare_authors(public_map: dict, articles: dict) -> dict:
    orig_page = ORIG / "index.html?page_id=45"
    page_file = orig_page if orig_page.exists() else PUBLIC / "index__q_5ccdecfce8ae19ce.html"
    soup = BeautifulSoup(page_file.read_text(encoding="utf-8", errors="ignore"), "lxml")
    file_pid = {}
    for pid, rows in public_map.items():
        for row in rows:
            file_pid[row["file"].name] = pid

    authors = {}
    order = []
    used_images: dict[str, str] = {}

    def norm(name: str) -> str:
        name = clean(name).lower().replace("ё", "е")
        return re.sub(r"[^a-zа-я0-9]+", " ", name).strip()

    def add_author(name, *, bio_pid=None, description="", image=None, full_name="", aliases=None):
        name = clean(name)
        if not name:
            return None
        key = norm(name)
        if key not in authors:
            authors[key] = {
                "slug": bm.slugify(name, 80),
                "name": name,
                "full_name": clean(full_name),
                "description": clean(description),
                "image": image,
                "bio_page_id": bio_pid,
                "aliases": set([key] + [norm(x) for x in (aliases or []) if x]),
                "article_ids": set(),
            }
            order.append(key)
        entry = authors[key]
        if bio_pid and not entry["bio_page_id"]:
            entry["bio_page_id"] = bio_pid
        if description and not entry["description"]:
            entry["description"] = clean(description)
        if image and not entry["image"]:
            entry["image"] = image
        if full_name and not entry["full_name"]:
            entry["full_name"] = clean(full_name)
        for a in aliases or []:
            if a:
                entry["aliases"].add(norm(a))
        return entry

    cards = []
    for table in soup.select("#authors-page table.pagelist"):
        h2 = table.find("h2")
        if not h2:
            continue
        link = h2.find("a")
        name = clean(h2.get_text(" ", strip=True))
        bio_pid = None
        if link:
            href = link.get("href", "")
            bio_pid = file_pid.get(os.path.basename(href.split("#")[0].split("?")[0]))
            if bio_pid is None:
                m = re.search(r"[?&]page_id=(\d+)", href)
                if m:
                    bio_pid = int(m.group(1))
        img = table.find("img")
        image = None
        if img and img.get("src"):
            src_file = resolve_source_image(img.get("src"), page_file, source_of(page_file))
            if src_file:
                nm = safe_name(src_file.name, used_images, f"authors/{name}")
                dest = RESTORED / "images" / "authors" / nm
                dest.parent.mkdir(parents=True, exist_ok=True)
                if not dest.exists() or dest.stat().st_size != src_file.stat().st_size:
                    dest.write_bytes(src_file.read_bytes())
                image = f"images/authors/{nm}"
        desc = ""
        p = table.find("p")
        if p:
            desc = clean(p.get_text(" ", strip=True))
        full_name = desc.split(".")[0] if desc else ""
        entry = add_author(name, bio_pid=bio_pid, description=desc, image=image, full_name=full_name)
        if entry:
            cards.append({
                "slug": entry["slug"],
                "name": entry["name"],
                "description": entry["description"],
                "image": entry["image"],
                "bio_page_id": entry["bio_page_id"],
            })

    # Author bio pages already extracted as articles
    for pid, article in articles.items():
        bc = [clean(x) for x in (article.get("breadcrumbs") or [])]
        if bc and bc[0] == "Об авторах и экспертах":
            name = article.get("title") or ""
            add_author(name, bio_pid=pid, description=article.get("content_text") or "")

    # Authors from article metadata
    def split_authors(value: str) -> list[str]:
        if not value:
            return []
        parts = re.split(r"\s*[;,]\s*", value)
        return [clean(p) for p in parts if clean(p)]

    for pid, article in articles.items():
        for name in split_authors(article.get("author") or ""):
            entry = add_author(name)
            if entry:
                entry["article_ids"].add(pid)

    # Match article author strings to aliases
    for pid, article in articles.items():
        for name in split_authors(article.get("author") or ""):
            key = norm(name)
            for entry in authors.values():
                if key in entry["aliases"]:
                    entry["article_ids"].add(pid)
                    break

    result = []
    for key in order:
        e = authors[key]
        result.append({
            "slug": e["slug"],
            "name": e["name"],
            "full_name": e["full_name"],
            "description": e["description"],
            "image": e["image"],
            "bio_page_id": e["bio_page_id"],
            "article_ids": sorted(e["article_ids"]),
        })
    return {"authors": result, "cards": cards}


def node_html_between(nodes) -> str:
    return "".join(str(n) for n in nodes).strip()


def prepare_qa(public_map: dict, all_map: dict, articles: dict) -> dict:
    # Collect latest page for every ?question= slug
    pat = re.compile(r"<!--\s*Archived from Wayback Machine:\s*(\S+)\s*-->")
    rows = []
    for fn in PUBLIC.glob("*.html"):
        try:
            with open(fn, "rb") as f:
                head = f.read(4096)
        except OSError:
            continue
        m = pat.search(head.decode("utf-8", "ignore"))
        if not m:
            continue
        wm = WB_RE.match(m.group(1))
        if not wm:
            continue
        q = parse_qs(urlparse(wm.group(2)).query, keep_blank_values=True)
        if "question" not in q:
            continue
        slug = q["question"][0]
        rows.append((wm.group(1), slug, fn))
    if ORIG.exists():
        for fn in ORIG.glob("index.html?question=*"):
            q = parse_qs(str(fn).split("?", 1)[1], keep_blank_values=True)
            if "question" in q:
                rows.append(("99999999999999", q["question"][0], fn))
    latest = {}
    for ts, slug, fn in rows:
        if slug not in latest or ts > latest[slug][0]:
            latest[slug] = (ts, fn)
    # Keep list-page order where possible
    list_order = []
    list_files = [PUBLIC / "index__q_22a1b3faaf912073.html"]
    if ORIG.exists():
        list_files.insert(0, ORIG / "index.html?post_type=question")
    for fn in list_files:
        if not fn.is_file():
            continue
        s = BeautifulSoup(fn.read_text(encoding="utf-8", errors="ignore"), "lxml")
        for a in s.select("table.expert-questions h3 a"):
            href = a.get("href", "")
            q = parse_qs(urlparse(href).query, keep_blank_values=True)
            if "question" in q:
                list_order.append(q["question"][0])
                continue
            target = PUBLIC / os.path.basename(href)
            # resolve target slug from its own header
            if target.is_file():
                try:
                    h = target.read_text(encoding="utf-8", errors="ignore")[:2000]
                    m = pat.search(h)
                    if m:
                        wm = WB_RE.match(m.group(1))
                        q = parse_qs(urlparse(wm.group(2)).query, keep_blank_values=True)
                        if "question" in q:
                            list_order.append(q["question"][0])
                except Exception:
                    pass
    order_index = {slug: i for i, slug in enumerate(list_order)}
    used_images: dict[str, str] = {}
    questions = []
    seen_titles = set()
    for slug, (ts, fn) in sorted(latest.items()):
        try:
            soup = BeautifulSoup(fn.read_text(encoding="utf-8", errors="ignore"), "lxml")
        except Exception:
            continue
        main = soup.find("div", id="page-main-content")
        if not main:
            continue
        h2 = main.find("h2", recursive=False)
        title = clean(h2.get_text(" ", strip=True)) if h2 else page_title(soup)
        title_key = bm.slugify(title, 120)
        if title_key in seen_titles:
            continue
        seen_titles.add(title_key)
        qauthor = ""
        qa = main.find("p", class_="question-author")
        if qa:
            name = qa.find("span", class_="name")
            qauthor = clean(name.get_text(" ", strip=True)) if name else ""
        answer_div = main.find("div", class_="answer")
        answer_title = ""
        answer_author = ""
        answer_nodes = []
        question_nodes = []
        if answer_div:
            ah = answer_div.find("h2")
            answer_title = clean(ah.get_text(" ", strip=True)) if ah else ""
            aa = answer_div.find("p", class_="author")
            if aa:
                name = aa.find("span", class_="name")
                answer_author = clean(name.get_text(" ", strip=True)) if name else clean(aa.get_text(" ", strip=True))
            started_answer = False
            for ch in answer_div.children:
                if getattr(ch, "name", None) is None:
                    continue
                if ch is ah:
                    started_answer = True
                    continue
                if not started_answer:
                    continue
                if ch is aa:
                    continue
                if ch.name in ("script", "style", "noscript"):
                    continue
                answer_nodes.append(ch)
            # Question body: nodes between question author and answer div
            started = False
            for ch in main.children:
                if getattr(ch, "name", None) is None:
                    continue
                if ch is h2:
                    started = True
                    continue
                if not started:
                    continue
                if ch is qa:
                    continue
                if ch is answer_div or ch == answer_div.parent:
                    break
                if ch.name in ("script", "style", "noscript"):
                    continue
                if ch.get("id") in ("comments", "respond"):
                    break
                question_nodes.append(ch)
        else:
            started = False
            for ch in main.children:
                if getattr(ch, "name", None) is None:
                    continue
                if ch is h2:
                    started = True
                    continue
                if not started:
                    continue
                if ch is qa:
                    continue
                if ch.name in ("script", "style", "noscript"):
                    continue
                if ch.get("id") in ("comments", "respond"):
                    break
                question_nodes.append(ch)
        question_html = node_html_between(question_nodes)
        answer_html = node_html_between(answer_nodes)
        group = f"qa/{slug}"
        src_kind = source_of(fn)
        question_html = rewrite_images(question_html, fn, src_kind, group, used_images)
        answer_html = rewrite_images(answer_html, fn, src_kind, group, used_images)
        questions.append({
            "slug": slug,
            "title": title,
            "question_author": qauthor,
            "question_html": question_html,
            "answer_title": answer_title,
            "answer_author": answer_author,
            "answer_html": answer_html,
            "order": order_index.get(slug, 10000 + len(questions)),
            "source_file": str(fn.relative_to(ROOT)),
        })
    questions.sort(key=lambda x: (x["order"], x["title"]))
    return {"questions": questions}


def prepare_categories(public_map: dict, all_map: dict) -> dict:
    entries = {}
    for pid, rows in public_map.items():
        if not rows:
            continue
        row = max(rows, key=lambda r: r["timestamp"])
        try:
            soup = BeautifulSoup(row["file"].read_text(encoding="utf-8", errors="ignore"), "lxml")
        except Exception:
            continue
        main = soup.find("div", id="page-main-content")
        if main is None or main.find("div", id="article-content") is not None:
            continue
        if main.find("table", class_="pagelist") is None:
            continue
        title = page_title(soup).replace(" | Генофонд РФ", "")
        bcd = main.find("div", class_="dp_breadcrumb_main")
        bc = [clean(x) for x in bcd.stripped_strings if clean(x) not in ("/", "›", "»")] if bcd else []
        if bc and bc[0].lower().startswith("генофонд"):
            bc = bc[1:]
        full_title = " / ".join(bc) if bc else title
        entries[pid] = {
            "page_id": pid,
            "title": title,
            "breadcrumbs": bc,
            "full_title": full_title,
            "source_file": str(row["file"].relative_to(ROOT)),
        }
    return {"pages": list(entries.values())}


def prepare_toc(articles: dict) -> dict:
    orig_fn = ORIG / "index.html?page_id=7564"
    fn = orig_fn if orig_fn.exists() else PUBLIC / "index__q_f1babe385f153f37.html"
    pg = fn.read_text(encoding="utf-8", errors="ignore")
    m = re.search(r"\$scope\.contents\s*=\s*JSON\.parse\('(.*?)'\)", pg, re.S)
    if not m:
        raise RuntimeError("TOC JSON not found")
    raw = m.group(1).encode("utf-8").decode("unicode_escape")
    rows = json.loads(raw)
    return {"rows": rows}


def update_articles_index() -> None:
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
    write_json(ARTICLES / "index.json", index)


def main() -> int:
    RESTORED.mkdir(parents=True, exist_ok=True)
    EXTRA.mkdir(parents=True, exist_ok=True)
    print("Scanning public and all archives...", flush=True)
    public_map = scan_public()
    all_map = scan_all()
    orig_map = scan_orig()
    print(
        f"public pids {len(public_map)}, all pids {len(all_map)}, "
        f"orig pids {len(orig_map)}",
        flush=True,
    )

    articles = {}
    for path in ARTICLES.glob("*.json"):
        if path.name == "index.json":
            continue
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            articles[int(d["page_id"])] = d
        except Exception:
            pass

    print("Preparing page 34352...", flush=True)
    a34352 = extract_article_34352()
    write_json(ARTICLES / "34352.json", a34352)
    articles[34352] = a34352

    print("Preparing dictionary...", flush=True)
    dictionary = prepare_dictionary(public_map, all_map, orig_map)
    print("dictionary terms", len(dictionary["terms"]), flush=True)
    write_json(EXTRA / "dictionary.json", dictionary)

    print("Preparing authors...", flush=True)
    authors = prepare_authors(public_map, articles)
    print("authors", len(authors["authors"]), flush=True)
    write_json(EXTRA / "authors.json", authors)

    print("Preparing category page map...", flush=True)
    categories = prepare_categories(public_map, all_map)
    print("category pages", len(categories["pages"]), flush=True)
    write_json(EXTRA / "categories.json", categories)

    print("Preparing questions and answers...", flush=True)
    qa = prepare_qa(public_map, all_map, articles)
    print("questions", len(qa["questions"]), flush=True)
    write_json(EXTRA / "qa.json", qa)

    print("Preparing table of contents...", flush=True)
    toc = prepare_toc(articles)
    print("toc rows", len(toc["rows"]), flush=True)
    write_json(EXTRA / "toc.json", toc)

    update_articles_index()
    print("Done.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
