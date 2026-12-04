#!/usr/bin/env python3
"""Recover articles that exist only as PDF versions in the archive.

Some saved files in ./public are not HTML but PDFs.  They begin with the
usual Wayback comment and have get_pdf=1 in the original URL.  Their bytes
were accidentally passed through a UTF-8/CP1252 text layer by the downloader,
so they are repaired before text extraction.

The script:
  * finds all PDF captures with get_pdf=1;
  * compares their page_id with the extracted HTML articles in articles_json;
  * repairs the PDFs and extracts text with pdftotext;
  * extracts illustrations with pdfimages;
  * writes recovered article JSON files into articles_json;
  * writes a report and reference copies into recovered_pdf/.
"""

from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from PIL import Image

ROOT = Path(__file__).resolve().parent
PUBLIC = ROOT / "public"
ARTICLES_JSON = ROOT / "articles_json"
RECOVERED = ROOT / "recovered_pdf"
PDF_DIR = RECOVERED / "pdf"
TEXT_DIR = RECOVERED / "text"
IMAGE_DIR = RECOVERED / "images"

HEADER_RE = re.compile(r"<!--\s*Archived from Wayback Machine:\s*(\S+)\s*-->")
WB_RE = re.compile(r"^https?://web\.archive\.org/web/(\d{14})(?:[a-z_]*)?/(.*)$", re.I)

# Metadata for the PDF-only page_ids found in this archive.  The title is not
# present in PDF metadata, so it is taken from the first line(s) of the text.
PDF_META: dict[int, dict] = {
    8745: {
        "title": "Философский семинар «Институт человека»: Как трактуют генетику политика и история",
        "title_lines": 2,
    },
    9646: {
        "title": "Геномное разнообразие человечества",
        "title_lines": 1,
        "author": "Надежда Маркина",
        "subtitle": "Секвенирование 300 геномов сложилось в мозаику глобального геномного разнообразия",
    },
    10451: {
        "title": "Останки неандертальцев определили по белкам",
        "title_lines": 1,
    },
    28604: {
        "title": "Интервью О.П.Балановского телеканалу «Дождь» (о проблеме изучения и вывоза генетических образцов).",
        "title_lines": 2,
    },
    28656: {
        "title": "«Эхо Москвы» о безопасности сбора биологических материалов, и зачем это нужно",
        "title_lines": 2,
    },
    30923: {
        "title": "Генетики разбирались с цветом волос у британцев",
        "title_lines": 1,
        "author": "Надежда Маркина",
    },
    31242: {
        "title": "Найдены фрагменты черепа денисовского человека",
        "title_lines": 1,
    },
    31686: {
        "title": "Генетическая история домашних свиней",
        "title_lines": 1,
    },
    32404: {
        "title": "Неандертальцы умели плести веревки",
        "title_lines": 1,
    },
    33993: {
        "title": "Популяционная история северного региона Восточной Азии",
        "title_lines": 1,
        "author": "Надежда Маркина",
    },
    34196: {
        "title": "Нашли 13 геномных локусов, связанных с COVID-19",
        "title_lines": 1,
        "author": "Надежда Маркина",
    },
    34396: {
        "title": "Генетическая история популяций Хорватии",
        "title_lines": 1,
        "author": "Надежда Маркина",
    },
    35882: {
        "title": "Якутская ветвь Y-хромосомы на филогенетическом дереве",
        "title_lines": 1,
    },
    36116: {
        "title": "Новые детали к геномному ландшафту Африки",
        "title_lines": 1,
        "author": "Надежда Маркина",
    },
    # 36358 is present, but the PDF contains only the heading "Медицинская
    # генетика"; it is a section page, not a recoverable article.
}


def build_reverse_encoding() -> dict[str, int]:
    """Reverse the downloader's accidental CP1252/UTF-8 text conversion."""
    rev = {chr(b): b for b in range(256)}
    for b in range(256):
        try:
            rev[bytes([b]).decode("cp1252")] = b
        except UnicodeDecodeError:
            pass
    return rev


REV = build_reverse_encoding()


def repair_pdf(raw: bytes, dst: Path) -> bool:
    start = raw.find(b"%PDF-")
    if start < 0:
        return False
    text = raw[start:].decode("utf-8", errors="strict")
    out = bytearray()
    for ch in text:
        if ch in REV:
            out.append(REV[ch])
        else:
            out.extend(ch.encode("utf-8"))
    dst.write_bytes(bytes(out))
    return True


def parse_capture(fn: Path, head: bytes) -> dict | None:
    m = HEADER_RE.search(head.decode("utf-8", "ignore"))
    if not m:
        return None
    wm = WB_RE.match(m.group(1))
    if not wm:
        return None
    timestamp, original = wm.group(1), wm.group(2)
    parsed = urlparse(original)
    query = parse_qs(parsed.query, keep_blank_values=True)
    raw_pid = query.get("page_id", [None])[0]
    if raw_pid is None:
        m2 = re.search(r"(?i)page[_ ]?id=(\d+)", unquote(parsed.query))
        raw_pid = m2.group(1) if m2 else None
    pid = int(raw_pid) if raw_pid and raw_pid.isdigit() else None
    return {
        "file": fn.name,
        "timestamp": timestamp,
        "original": original,
        "wayback_url": m.group(1),
        "page_id": pid,
        "query": query,
        "is_pdf": b"%PDF-" in head[:2048],
    }


def scan_pdf_captures() -> dict[int, list[dict]]:
    captures: dict[int, list[dict]] = defaultdict(list)
    for fn in PUBLIC.glob("*.html"):
        try:
            with open(fn, "rb") as f:
                head = f.read(4096)
        except OSError:
            continue
        if b"%PDF-" not in head[:2048]:
            continue
        info = parse_capture(fn, head)
        if not info or not info["page_id"]:
            continue
        captures[info["page_id"]].append(info)
    return captures


def scan_page_files(pid: int) -> list[dict]:
    """Find non-PDF HTML/feed captures for a page_id, for the report."""
    rows: list[dict] = []
    for fn in PUBLIC.glob("*.html"):
        try:
            with open(fn, "rb") as f:
                head = f.read(4096)
        except OSError:
            continue
        if b"%PDF-" in head[:2048]:
            continue
        info = parse_capture(fn, head)
        if not info or info["page_id"] != pid:
            continue
        with open(fn, "r", encoding="utf-8", errors="ignore") as f:
            pg = f.read()
        title = None
        m = re.search(r"<title[^>]*>(.*?)</title>", pg, re.I | re.S)
        if m:
            title = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()
        has_article = 'id="article-content"' in pg
        if has_article and len(pg) > 0:
            kind = "html"
        elif title and "Срок регистрации домена истек" in title:
            kind = "expired-domain"
        elif "feed" in info["query"]:
            kind = "feed"
        else:
            kind = "html-no-content"
        rows.append({
            "file": info["file"],
            "timestamp": info["timestamp"],
            "kind": kind,
            "has_article_content": has_article,
            "title": title,
        })
    return rows


def pdf_pages(pdf: Path) -> int | None:
    try:
        out = subprocess.run(
            ["pdfinfo", str(pdf)], capture_output=True, text=True, check=False
        ).stdout
        m = re.search(r"^Pages:\s+(\d+)", out, re.M)
        return int(m.group(1)) if m else None
    except OSError:
        return None


def pdf_text(pdf: Path) -> str:
    try:
        out = subprocess.run(
            ["pdftotext", "-layout", "-enc", "UTF-8", str(pdf), "-"],
            capture_output=True, check=False,
        ).stdout
        return out.decode("utf-8", "ignore")
    except OSError:
        return ""


def extract_images(pdf: Path, out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*"):
        if old.is_file():
            old.unlink()
    prefix = out_dir / "img"
    try:
        subprocess.run(
            ["pdfimages", "-png", "-p", str(pdf), str(prefix)],
            capture_output=True, check=False,
        )
    except OSError:
        return []
    result: list[Path] = []
    for path in sorted(out_dir.glob("img-*.png")):
        try:
            with Image.open(path) as im:
                width, height = im.size
            if width < 80 or height < 80 or path.stat().st_size < 3000:
                path.unlink()
                continue
        except Exception:
            path.unlink()
            continue
        result.append(path)
    return result


def clean_text(raw: str, title: str, title_lines: int) -> tuple[str, list[str]]:
    raw = raw.replace("\f", "\n")
    lines = [line.rstrip() for line in raw.splitlines()]
    lines = [line for line in lines if "Powered by TCPDF" not in line]

    # Drop leading blank lines, then the title lines.
    while lines and not lines[0].strip():
        lines.pop(0)
    lines = lines[title_lines:]

    # Split into paragraphs at blank lines.  Join wrapped lines with spaces,
    # handling simple PDF hyphenation.
    paragraphs: list[str] = []
    current: list[str] = []
    for line in lines:
        line = line.strip()
        if not line:
            if current:
                paragraphs.append(join_lines(current))
                current = []
            continue
        current.append(line)
    if current:
        paragraphs.append(join_lines(current))

    paragraphs = [p for p in paragraphs if p and p != title]
    text = "\n\n".join(paragraphs).strip() + "\n"
    return text, paragraphs


def join_lines(lines: list[str]) -> str:
    out = ""
    for line in lines:
        line = line.strip().replace("\u00ad", "")
        if not line:
            continue
        if not out:
            out = line
        elif out.endswith("-") and len(out) > 1:
            # PDF line-break hyphen: remove it for lower-case continuations,
            # keep it for compound-looking continuations.
            if line[0].islower():
                out = out[:-1] + line
            else:
                out = out + line
        else:
            out = out + " " + line
    return re.sub(r"[ \t]+", " ", out).strip()


def paragraphs_to_html(paragraphs: list[str], image_paths: list[Path], pid: int) -> str:
    parts = [f"<p>{html.escape(p)}</p>" for p in paragraphs]
    if image_paths:
        parts.append("<p><em>Иллюстрации из PDF-версии:</em></p>")
        for i, path in enumerate(image_paths, 1):
            rel = f"images/{pid}/{path.name}"
            parts.append(
                f'<p><img src="{rel}" alt="Иллюстрация {i} из PDF" '
                f'loading="lazy"></p>'
            )
    return "\n".join(parts)


def update_index() -> None:
    entries = []
    total_comments = 0
    multipage = 0
    without_date = 0
    for path in sorted(ARTICLES_JSON.glob("*.json")):
        if path.name == "index.json":
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        pages_count = int(data.get("pages_count") or 1)
        if pages_count > 1:
            multipage += 1
        if not data.get("published_at"):
            without_date += 1
        comments = int(data.get("comments_count") or 0)
        total_comments += comments
        item = {
            "page_id": int(data["page_id"]),
            "title": data.get("title"),
            "published_at": data.get("published_at"),
            "comments_count": comments,
            "pages_count": pages_count,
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
    (ARTICLES_JSON / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def main() -> int:
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    TEXT_DIR.mkdir(parents=True, exist_ok=True)
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)

    existing_html: set[int] = set()
    for path in ARTICLES_JSON.glob("*.json"):
        if path.name == "index.json":
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            # Previously recovered PDF articles do not count as HTML variants.
            if not data.get("recovered_from_pdf"):
                existing_html.add(int(data["page_id"]))
        except Exception:
            pass

    captures = scan_pdf_captures()
    missing = sorted(pid for pid in captures if pid not in existing_html)
    print(f"PDF captures: {sum(len(v) for v in captures.values())}, "
          f"unique page_ids: {len(captures)}")
    print(f"page_ids missing from articles_json: {len(missing)}: {missing}")

    report = []
    recovered_count = 0
    image_count = 0
    for pid in missing:
        latest = max(captures[pid], key=lambda x: x["timestamp"])
        pdf_path = PDF_DIR / f"{pid}.pdf"
        raw = (PUBLIC / latest["file"]).read_bytes()
        if not repair_pdf(raw, pdf_path):
            report.append({
                "page_id": pid,
                "status": "failed",
                "reason": "could not repair PDF",
                "pdf_file": latest["file"],
                "wayback_url": latest["wayback_url"],
                "html_variants": scan_page_files(pid),
            })
            continue

        pages = pdf_pages(pdf_path)
        raw_text = pdf_text(pdf_path)
        (TEXT_DIR / f"{pid}.raw.txt").write_text(raw_text, encoding="utf-8")

        meta = PDF_META.get(pid, {})
        title = meta.get("title") or ""
        if not title:
            first = [l.strip() for l in raw_text.splitlines() if l.strip()]
            title = first[0] if first else f"Материал {pid}"
        text, paragraphs = clean_text(
            raw_text, title, int(meta.get("title_lines", 1))
        )
        subtitle = meta.get("subtitle")
        if subtitle:
            # Do not repeat the subtitle as the first body paragraph.
            paragraphs = [p for p in paragraphs if p != subtitle]
            text = "\n\n".join(paragraphs).strip() + "\n"
        (TEXT_DIR / f"{pid}.txt").write_text(text, encoding="utf-8")

        images = extract_images(pdf_path, IMAGE_DIR / str(pid))
        image_count += len(images)

        if len(text.strip()) < 50:
            report.append({
                "page_id": pid,
                "title": title,
                "status": "skipped-empty",
                "reason": "PDF contains no substantial article text (only a heading)",
                "pdf_file": latest["file"],
                "wayback_url": latest["wayback_url"],
                "pdf_pages": pages,
                "text_chars": len(text.strip()),
                "images": len(images),
                "html_variants": scan_page_files(pid),
            })
            continue

        article = {
            "page_id": pid,
            "url": f"https://генофонд.рф/?page_id={pid}",
            "title": title,
            "subtitle": meta.get("subtitle"),
            "author": meta.get("author"),
            "published_at": None,
            "published_at_raw": None,
            "breadcrumbs": ["Восстановлено из PDF", title],
            "thumbnail": None,
            "thumbnail_caption": None,
            "source": {
                "file": latest["file"],
                "wayback_url": latest["wayback_url"],
                "archived_at": (
                    f"{latest['timestamp'][0:4]}-{latest['timestamp'][4:6]}-"
                    f"{latest['timestamp'][6:8]}T{latest['timestamp'][8:10]}:"
                    f"{latest['timestamp'][10:12]}:{latest['timestamp'][12:14]}Z"
                ),
                "format": "pdf",
                "pdf_url": latest["original"],
            },
            "recovered_from_pdf": True,
            "pdf_pages": pages,
            "pages_count": 1,
            "content_html": paragraphs_to_html(paragraphs, images, pid),
            "content_text": text,
            "comments_count": 0,
            "comments": [],
        }
        (ARTICLES_JSON / f"{pid}.json").write_text(
            json.dumps(article, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        recovered_count += 1
        report.append({
            "page_id": pid,
            "title": title,
            "status": "recovered",
            "pdf_file": latest["file"],
            "wayback_url": latest["wayback_url"],
            "pdf_pages": pages,
            "text_chars": len(text.strip()),
            "images": len(images),
            "html_variants": scan_page_files(pid),
        })

    update_index()

    report_data = {
        "pdf_files_with_get_pdf": sum(len(v) for v in captures.values()),
        "pdf_unique_page_ids": len(captures),
        "missing_from_html_articles": missing,
        "recovered_articles": recovered_count,
        "recovered_images": image_count,
        "items": report,
    }
    (RECOVERED / "report.json").write_text(
        json.dumps(report_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    lines = [
        "# Восстановление материалов из PDF",
        "",
        f"- PDF-файлов с `get_pdf=1`: **{report_data['pdf_files_with_get_pdf']}**",
        f"- Уникальных `page_id` среди них: **{report_data['pdf_unique_page_ids']}**",
        f"- `page_id`, отсутствовавших в HTML-статьях: **{len(missing)}**",
        f"- Восстановлено текстов: **{recovered_count}**",
        f"- Извлечено иллюстраций: **{image_count}**",
        "",
        "## Найденные PDF-only page_id",
        "",
        "| page_id | Статус | Заголовок | PDF | Страниц | Текст | Иллюстраций |",
        "|---:|---|---|---|---:|---:|---:|",
    ]
    for item in report:
        title = item.get("title") or ""
        lines.append(
            f"| {item['page_id']} | {item['status']} | {title.replace('|', '/')} | "
            f"`{item['pdf_file']}` | {item.get('pdf_pages') or ''} | "
            f"{item.get('text_chars') or 0} | {item.get('images') or 0} |"
        )
    lines.extend([
        "",
        "Восстановленные статьи добавлены в `articles_json/` и в статический "
        "сайт `site/` в категорию «Восстановлено из PDF».",
    ])
    (RECOVERED / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(
        f"Recovered {recovered_count} articles and {image_count} images. "
        f"Report: {RECOVERED / 'report.md'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
