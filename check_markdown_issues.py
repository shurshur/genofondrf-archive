#!/usr/bin/env python3
"""Check generated Markdown for known HTML -> Markdown conversion issues.

The checker renders ``site/articles/*.md`` with kramdown (the same renderer
Jekyll uses) and compares the result with the original article HTML from
``articles_json``.  It reports:

  * literal ``**`` left in the rendered text;
  * ordered lists whose ``start`` attribute was lost;
  * paragraphs starting with ``1.``/``2.`` that became list items;
  * changes in nested-list structure;
  * significant loss of visible text.

Usage:

    python3 check_markdown_issues.py

The report is written to ``markdown_issues_report.txt``; a machine-readable
version is written to ``markdown_issues.json``.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
ARTICLES_JSON = ROOT / "articles_json"
ARTICLES_MD = ROOT / "site" / "articles"
REPORT = ROOT / "markdown_issues_report.txt"
JSON_REPORT = ROOT / "markdown_issues.json"

RUBY_SCRIPT = r'''
require "kramdown"
require "json"

data = JSON.parse(STDIN.read)
out = data.map do |doc|
  begin
    html = Kramdown::Document.new(doc["md"], input: "GFM").to_html
  rescue => e
    html = ""
  end
  { "id" => doc["id"], "html" => html }
end
puts JSON.generate(out)
'''


def visible_text(html: str) -> str:
    soup = BeautifulSoup(html or "", "lxml")
    for tag in soup.find_all(
        ["script", "style", "audio", "video", "source", "object", "embed"]
    ):
        tag.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()


def literal_double_stars(html: str) -> int:
    soup = BeautifulSoup(html or "", "lxml")
    for tag in soup.find_all(["code", "pre", "script", "style"]):
        tag.decompose()
    return soup.get_text(" ", strip=True).count("**")


def ol_starts(html: str) -> Counter:
    soup = BeautifulSoup(html or "", "lxml")
    result: Counter = Counter()
    for ordered_list in soup.find_all("ol"):
        raw_start = ordered_list.get("start")
        if raw_start is None:
            continue
        try:
            result[int(str(raw_start).strip())] += 1
        except ValueError:
            continue
    return result


def nested_ol_count(html: str) -> int:
    soup = BeautifulSoup(html or "", "lxml")
    return sum(1 for ol in soup.find_all("ol") if ol.find_parent("li"))


def number_key(text: str) -> str | None:
    match = re.match(r"^\s*(\d+)\.\s*(.{0,40})", text)
    if not match:
        return None
    rest = re.sub(r"\s+", "", match.group(2))
    if not rest:
        return None
    return match.group(1) + ":" + rest[:18]


def raw_numbered_paragraphs(html: str) -> list[str]:
    soup = BeautifulSoup(html or "", "lxml")
    result = []
    for paragraph in soup.find_all("p"):
        if paragraph.find_parent(["li", "ol", "ul"]):
            continue
        text = re.sub(r"\s+", " ", paragraph.get_text(" ", strip=True)).strip()
        if re.match(r"^\d+\.(?!\s)", text):
            result.append(text[:100])
    return result


def rendered_list_items(html: str) -> dict[str, str]:
    soup = BeautifulSoup(html or "", "lxml")
    result = {}
    for item in soup.find_all("li"):
        text = re.sub(r"\s+", " ", item.get_text(" ", strip=True)).strip()
        key = number_key(text)
        if key and key not in result:
            result[key] = text[:100]
    return result


def render_batch(documents: list[dict]) -> list[dict]:
    try:
        result = subprocess.run(
            ["ruby", "-e", RUBY_SCRIPT],
            input=json.dumps(documents, ensure_ascii=False),
            text=True,
            capture_output=True,
            check=True,
        )
    except FileNotFoundError:
        print("ruby is required to render kramdown", file=sys.stderr)
        raise SystemExit(2)
    except subprocess.CalledProcessError as exc:
        print(f"kramdown rendering failed: {exc.stderr}", file=sys.stderr)
        raise SystemExit(2)
    return json.loads(result.stdout)


def main() -> int:
    if not ARTICLES_JSON.is_dir() or not ARTICLES_MD.is_dir():
        print("articles_json/ or site/articles/ not found", file=sys.stderr)
        return 2

    documents = []
    raw_by_id = {}
    for path in sorted(ARTICLES_JSON.glob("*.json")):
        if path.name == "index.json":
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        page_id = int(data["page_id"])
        md_path = ARTICLES_MD / f"{page_id}.md"
        if not md_path.is_file():
            continue
        text = md_path.read_text(encoding="utf-8")
        parts = text.split("---\n", 2)
        body = parts[2] if len(parts) == 3 else text
        documents.append({"id": page_id, "md": body})
        raw_by_id[page_id] = data.get("content_html") or ""

    rendered_by_id = {}
    batch_size = 100
    for index in range(0, len(documents), batch_size):
        batch = documents[index:index + batch_size]
        for item in render_batch(batch):
            rendered_by_id[int(item["id"])] = item["html"]

    issues = []
    for doc in documents:
        page_id = int(doc["id"])
        raw_html = raw_by_id.get(page_id, "")
        rendered_html = rendered_by_id.get(page_id, "")
        reasons = []

        raw_stars = literal_double_stars(raw_html)
        rendered_stars = literal_double_stars(rendered_html)
        extra_stars = rendered_stars - raw_stars
        if extra_stars > 0:
            reasons.append(
                "literal '**' in rendered text "
                f"({rendered_stars}, raw had {raw_stars})"
            )

        raw_starts = ol_starts(raw_html)
        rendered_starts = ol_starts(rendered_html)
        missing = []
        for start, count in raw_starts.items():
            if start == 1:
                continue
            if rendered_starts.get(start, 0) < count:
                missing.append(start)
        if missing:
            reasons.append(
                "ordered list start lost: "
                f"raw={dict(raw_starts)} rendered={dict(rendered_starts)}"
            )

        raw_nested = nested_ol_count(raw_html)
        rendered_nested = nested_ol_count(rendered_html)
        if raw_nested != rendered_nested:
            reasons.append(f"nested <ol> changed: {raw_nested} -> {rendered_nested}")

        list_items = rendered_list_items(rendered_html)
        for paragraph in raw_numbered_paragraphs(raw_html):
            key = number_key(paragraph)
            if key and key in list_items:
                reasons.append(f"paragraph became list item: {paragraph[:80]!r}")
                break

        raw_text = visible_text(raw_html)
        rendered_text = visible_text(rendered_html)
        lost = len(raw_text) - len(rendered_text)
        if lost > max(80, int(len(raw_text) * 0.02)):
            reasons.append(
                f"visible text loss: {len(raw_text)} -> {len(rendered_text)} ({lost})"
            )

        if reasons:
            issues.append({"page_id": page_id, "reasons": reasons})

    lines = [
        "Markdown issue report",
        f"articles checked: {len(documents)}",
        f"articles with issues: {len(issues)}",
        "",
    ]
    for item in issues:
        lines.append(f"{item['page_id']}: " + "; ".join(item["reasons"]))
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    JSON_REPORT.write_text(
        json.dumps(issues, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print(f"checked {len(documents)} articles, issues in {len(issues)}")
    for item in issues[:40]:
        print(f"  {item['page_id']}: " + "; ".join(item["reasons"]))
    if len(issues) > 40:
        print(f"  ... and {len(issues) - 40} more")
    print(f"report: {REPORT}")
    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
