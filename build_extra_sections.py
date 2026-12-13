#!/usr/bin/env python3
"""Build the restored extra sections of the site:

  * dictionary pages (one page per letter + term pages)
  * authors index and per-author article lists
  * questions and answers (4 listing pages + question pages)
  * static paginated table of contents
  * extra main-menu items

Run this after build_markdown_site.py, or let build_markdown_site.py call it.
"""

from __future__ import annotations

import html
import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path

import yaml

import build_markdown_site as bm

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"
EXTRA = ROOT / "extra_data"
ARTICLES_JSON = ROOT / "articles_json"


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def norm_name(value: str) -> str:
    value = bm.clean_ws(value).lower().replace("ё", "е")
    return re.sub(r"[^a-zа-я0-9]+", " ", value).strip()


PAGE_URL_RE = re.compile(
    r"https?://(?:xn--c1acc6aafa1c\.xn--p1ai|генофонд\.рф)/?[^\s<>\"')]*?[?&]page_id=(?P<pid>\d+)[^\s<>\"')]*",
    re.I,
)


def build_page_map(extra: dict, articles: dict[int, dict]) -> tuple[dict[int, str], dict[int, str]]:
    page_map: dict[int, str] = {pid: f"/articles/{pid}.html" for pid in articles}
    titles: dict[int, str] = {pid: bm.clean_ws(a.get("title")) for pid, a in articles.items()}

    # Match original category pages to generated category pages by full title.
    category_by_title = {}
    for path in (SITE / "categories").glob("*.md"):
        try:
            text = path.read_text(encoding="utf-8")
            front = yaml.safe_load(text.split("---\n", 2)[1])
            if front.get("full_title"):
                category_by_title[front["full_title"]] = front.get("permalink")
        except Exception:
            pass
    for item in extra.get("categories", {}).get("pages", []):
        url = category_by_title.get(item.get("full_title"))
        if url:
            pid = int(item["page_id"])
            page_map[pid] = url
            titles[pid] = item.get("title") or item.get("full_title")

    page_map[43] = "/dictionary/"
    titles[43] = "Словарик"
    page_map[45] = "/authors/"
    titles[45] = "Об авторах и экспертах"
    page_map[39] = "/qa/"
    titles[39] = "Вопросы и ответы"
    page_map[7564] = "/toc/"
    titles[7564] = "Оглавление"
    page_map[101] = "/"
    titles[101] = "Что нового на сайте"
    page_map[1072] = "/qa/"
    titles[1072] = "Тестовый вопрос эксперту"
    return page_map, titles


def linkify_plain(value: str, page_map: dict[int, str], titles: dict[int, str],
                  prefix: str = "../") -> str:
    """Escape plain text and turn internal page_id URLs into local links."""
    parts = []
    pos = 0
    for m in PAGE_URL_RE.finditer(value or ""):
        parts.append(html.escape((value or "")[pos:m.start()]))
        pid = int(m.group("pid"))
        if pid in page_map:
            url = prefix + page_map[pid].lstrip("/")
            title = titles.get(pid) or "страница"
            parts.append(f'<a href="{html.escape(url)}">{html.escape(title)}</a>')
        else:
            parts.append(html.escape(m.group(0)))
        pos = m.end()
    parts.append(html.escape((value or "")[pos:]))
    return "".join(parts)


def fix_original_links(page_map: dict[int, str], titles: dict[int, str]) -> None:
    """Replace remaining original-site page_id links in generated pages."""
    def rel_prefix(path: Path) -> str:
        try:
            depth = len(path.relative_to(SITE).parts) - 1
        except ValueError:
            return ""
        return "../" * depth

    def replace_url(match: re.Match, prefix: str) -> str:
        pid = int(match.group("pid"))
        if pid not in page_map:
            return match.group(0)
        return prefix + page_map[pid].lstrip("/")

    def process_markdown(text: str, prefix: str) -> str:
        # URLs inside Markdown links.
        def markdown_link(m):
            pid = int(m.group("pid"))
            if pid not in page_map:
                return m.group(0)
            return "](" + prefix + page_map[pid].lstrip("/") + ")"
        text = re.sub(
            r"\]\(" + PAGE_URL_RE.pattern + r"\)",
            markdown_link,
            text,
        )
        # Bare internal URLs.
        def bare(m):
            pid = int(m.group("pid"))
            if pid not in page_map:
                return m.group(0)
            url = prefix + page_map[pid].lstrip("/")
            return f"[{titles.get(pid, 'страница')}]({url})"
        text = re.sub(r"(?<!\]\()" + PAGE_URL_RE.pattern, bare, text)
        return text

    def process_html(text: str, prefix: str) -> str:
        def html_link(m):
            pid = int(m.group("pid"))
            if pid not in page_map:
                return m.group(0)
            return m.group(1) + prefix + page_map[pid].lstrip("/") + m.group(3)
        text = re.sub(
            r'(href=["\'])' + PAGE_URL_RE.pattern + r'(["\'])',
            html_link,
            text,
        )
        return text

    paths = []
    for sub in ("articles", "categories", "dictionary", "qa", "authors", "toc", "comments"):
        paths.extend((SITE / sub).glob("*"))
    paths.extend([SITE / "index.md", SITE / "about.md"])
    for path in paths:
        if not path.is_file() or path.suffix.lower() not in {".md", ".html"}:
            continue
        text = path.read_text(encoding="utf-8")
        prefix = rel_prefix(path)
        if path.suffix.lower() == ".md":
            parts = text.split("---\n", 2)
            if len(parts) == 3:
                text = "---\n" + parts[1] + "---\n" + process_markdown(parts[2], prefix)
            else:
                text = process_markdown(text, prefix)
        else:
            parts = text.split("---\n", 2)
            if len(parts) == 3:
                text = "---\n" + parts[1] + "---\n" + process_html(parts[2], prefix)
            else:
                text = process_html(text, prefix)
        path.write_text(text, encoding="utf-8")


def load_articles() -> dict[int, dict]:
    result = {}
    for path in ARTICLES_JSON.glob("*.json"):
        if path.name == "index.json":
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            result[int(data["page_id"])] = data
        except Exception:
            pass
    return result


def build_asset_map(extra_data, articles: dict) -> dict[str, str]:
    """Copy extra images into site/assets/images and return rel -> filename."""
    used: dict[str, str] = {}
    candidates: set[str] = set()

    def add_imgs(fragment: str) -> None:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(fragment or "", "lxml")
        for img in soup.find_all("img"):
            src = img.get("src") or ""
            if src:
                candidates.add(src)

    for term in extra_data["dictionary"]["terms"]:
        add_imgs(term.get("content_html", ""))
    for q in extra_data["qa"]["questions"]:
        add_imgs(q.get("question_html", ""))
        add_imgs(q.get("answer_html", ""))
    for author in extra_data["authors"]["authors"]:
        if author.get("image"):
            candidates.add(author["image"])

    url_to_local = bm.load_url_to_local_map()
    assets: dict[str, str] = {}
    for src in sorted(candidates):
        local = bm.resolve_reference(src, url_to_local, image_only=True)
        if not local:
            continue
        abs_path, rel = local
        name = "extra-" + bm.safe_asset_name(rel, used)
        dest = SITE / "assets" / "images" / name
        bm.copy_if_needed(abs_path, dest)
        assets[rel] = name
        assets[src] = name

    # Merge extra-section images into the asset map used by relativize_site.py.
    manifest_path = ROOT / "asset_map.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        manifest = {}
    manifest.setdefault("images", {}).update(assets)
    manifest.setdefault("files", {})
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return assets


def render_extra(fragment: str, title: str, page_id: int, article_pids: set[int],
                 dict_pids: set[int], local_pages: dict, assets: dict[str, str],
                 url_to_local: dict, *, from_dictionary: bool = False) -> str:
    synthetic = {
        "page_id": page_id,
        "title": title,
        "content_html": fragment or "",
    }
    md = bm.render_markdown(
        synthetic, local_pages, article_pids,
        assets, {}, url_to_local, Counter(),
    )

    def repl(match):
        pid = int(match.group(1))
        fragment_part = match.group(2) or ""
        if from_dictionary and pid in dict_pids:
            return f"]({pid}.html{fragment_part})"
        if pid in article_pids:
            return f"](../articles/{pid}.html{fragment_part})"
        if pid in dict_pids:
            return f"](../dictionary/{pid}.html{fragment_part})"
        return match.group(0)

    return re.sub(r"\]\((\d+)\.html(#[^)]*)?\)", repl, md)


def alpha_nav(letters: list[str], current: str, slugs: dict[str, str]) -> str:
    parts = []
    for letter in letters:
        url = "./" if letter == "А" else f"{slugs[letter]}.html"
        cls = ' class="current"' if letter == current else ""
        parts.append(f'<a{cls} href="{url}">{html.escape(letter)}</a>')
    return '<nav class="alphabet">' + " • ".join(parts) + "</nav>"


def build_dictionary(extra_data, articles, assets, local_pages, url_to_local) -> None:
    data = extra_data["dictionary"]
    terms = data["terms"]
    dict_pids = {int(t["page_id"]) for t in terms}
    article_pids = set(articles) | dict_pids
    by_letter: dict[str, list[dict]] = defaultdict(list)
    for term in terms:
        by_letter[term["letter"]].append(term)
    letters = sorted(by_letter)
    slugs: dict[str, str] = {}
    used_slugs: set[str] = set()
    for letter in letters:
        base = bm.slugify(letter)
        candidate = base
        n = 2
        while candidate in used_slugs:
            candidate = f"{base}-{n}"
            n += 1
        used_slugs.add(candidate)
        slugs[letter] = candidate
    out_dir = SITE / "dictionary"
    out_dir.mkdir(parents=True, exist_ok=True)

    for letter in letters:
        items = sorted(by_letter[letter], key=lambda x: x["title"].lower())
        title = f"Словарик — {letter}"
        permalink = "/dictionary/" if letter == "А" else f"/dictionary/{slugs[letter]}.html"
        crumbs = [{"title": "Словарик", "url": "/dictionary/"}]
        if letter == "А":
            crumbs = [{"title": "Словарик"}]
        else:
            crumbs.append({"title": f"Буква {letter}"})
        body_parts = []
        if letter == "А" and data.get("intro_html"):
            intro = render_extra(
                data["intro_html"], "Словарик", 43, article_pids, dict_pids,
                local_pages, assets, url_to_local, from_dictionary=True,
            )
            body_parts.append(intro.strip())
        body_parts.append(alpha_nav(letters, letter, slugs))
        body_parts.append(f"\n## {letter}\n")
        for term in items:
            body_parts.append(f"- [{term['title']}]({term['page_id']}.html)")
        front = {
            "layout": "page",
            "title": title,
            "permalink": permalink,
            "breadcrumbs": crumbs,
            "description": f"Словарь терминов: буква {letter}",
        }
        fn = out_dir / ("index.md" if letter == "А" else f"{slugs[letter]}.md")
        fn.write_text(bm.front_matter(front) + "\n".join(body_parts) + "\n", encoding="utf-8")

    for term in terms:
        pid = int(term["page_id"])
        letter = term["letter"]
        letter_url = "/dictionary/" if letter == "А" else f"/dictionary/{slugs[letter]}.html"
        md = render_extra(
            term.get("content_html", ""), term["title"], pid, article_pids, dict_pids,
            local_pages, assets, url_to_local, from_dictionary=True,
        )
        front = {
            "layout": "page",
            "title": term["title"],
            "permalink": f"/dictionary/{pid}.html",
            "breadcrumbs": [
                {"title": "Словарик", "url": "/dictionary/"},
                {"title": f"Буква {letter}", "url": letter_url},
                {"title": term["title"]},
            ],
        }
        (out_dir / f"{pid}.md").write_text(bm.front_matter(front) + md, encoding="utf-8")
    print(f"dictionary: {len(terms)} terms, {len(letters)} letter pages", flush=True)


def build_authors(extra_data, articles, assets, page_map, titles) -> None:
    authors = extra_data["authors"]["authors"]
    out_dir = SITE / "authors"
    out_dir.mkdir(parents=True, exist_ok=True)
    by_name = {}
    for a in authors:
        by_name[norm_name(a["name"])] = a
        if a.get("full_name"):
            by_name[norm_name(a["full_name"])] = a

    cards = []
    for a in authors:
        img = ""
        if a.get("image"):
            asset = assets.get(a["image"])
            if asset:
                img = f'<img class="author-photo" src="../assets/images/{asset}" alt="{html.escape(a["name"])}">'
        if a.get("bio_page_id"):
            name = f'<a href="../articles/{a["bio_page_id"]}.html">{html.escape(a["name"])}</a>'
        else:
            name = html.escape(a["name"])
        desc = linkify_plain(a.get("description") or "", page_map, titles)
        cards.append(
            f'<div class="author-card">'
            f'{img}'
            f'<h2>{name}</h2>'
            f'<p class="author-description">{desc}</p>'
            f'<p class="author-links"><a href="{a["slug"]}.html">Статьи автора ({len(a["article_ids"])})</a></p>'
            f'</div>'
        )
    index_html = (
        '<p class="lead">Авторы и эксперты сайта, а также авторы статей, '
        'представленных в архиве.</p>\n'
        '<div class="authors-grid">\n' + "\n".join(cards) + "\n</div>\n"
    )
    index_front = {
        "layout": "page",
        "title": "Об авторах и экспертах",
        "permalink": "/authors/",
        "breadcrumbs": [{"title": "Об авторах и экспертах"}],
        "description": "Авторы и эксперты сайта Генофонд.рф",
    }
    (out_dir / "index.html").write_text(
        bm.front_matter(index_front) + index_html, encoding="utf-8"
    )

    for a in authors:
        rows = []
        for pid in sorted(
            a["article_ids"],
            key=lambda p: (articles.get(p, {}).get("published_at") or "", p),
            reverse=True,
        ):
            art = articles.get(pid)
            if not art:
                continue
            date = art.get("published_at") or ""
            suffix = f' <span class="date">{html.escape(date)}</span>' if date else ""
            rows.append(
                f'<li><a href="../articles/{pid}.html">{html.escape(bm.clean_ws(art.get("title")))}</a>{suffix}</li>'
            )
        bio = ""
        if a.get("bio_page_id"):
            bio = f'<p><a href="../articles/{a["bio_page_id"]}.html">Страница автора</a></p>'
        desc = f'<p>{linkify_plain(a.get("description") or "", page_map, titles)}</p>' if a.get("description") else ""
        body = (
            f'<div class="author-page">'
            f'{bio}{desc}'
            f'<h2>Статьи</h2>'
            f'<ul>{"".join(rows) if rows else "<li>Статьи не найдены</li>"}</ul>'
            f'</div>'
        )
        front = {
            "layout": "page",
            "title": a["name"],
            "permalink": f"/authors/{a['slug']}.html",
            "breadcrumbs": [
                {"title": "Об авторах и экспертах", "url": "/authors/"},
                {"title": a["name"]},
            ],
        }
        (out_dir / f"{a['slug']}.html").write_text(
            bm.front_matter(front) + body, encoding="utf-8"
        )

    # Add a link to the generated article list on personal author pages.
    for a in authors:
        pid = a.get("bio_page_id")
        if not pid:
            continue
        path = SITE / "articles" / f"{pid}.md"
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        parts = text.split("---\n", 2)
        if len(parts) < 3:
            continue
        try:
            front = yaml.safe_load(parts[1]) or {}
        except Exception:
            continue
        front["author_list_url"] = f"/authors/{a['slug']}.html"
        front["author_name"] = a["name"]
        new = bm.front_matter(front) + parts[2]
        path.write_text(new, encoding="utf-8")
    print(f"authors: {len(authors)} authors", flush=True)


def build_qa(extra_data, articles, assets, local_pages, url_to_local) -> None:
    questions = extra_data["qa"]["questions"]
    article_pids = set(articles)
    dict_pids = {int(t["page_id"]) for t in extra_data["dictionary"]["terms"]}
    author_by_norm = {}
    for a in extra_data["authors"]["authors"]:
        author_by_norm[norm_name(a["name"])] = a
    out_dir = SITE / "qa"
    out_dir.mkdir(parents=True, exist_ok=True)

    def author_label(name: str) -> str:
        name = bm.clean_ws(name)
        a = author_by_norm.get(norm_name(name))
        if a:
            return f'<a href="../authors/{a["slug"]}.html">{html.escape(name)}</a>'
        return html.escape(name)

    rendered = []
    for q in questions:
        qmd = render_extra(
            q.get("question_html", ""), q["title"], 0, article_pids, dict_pids,
            local_pages, assets, url_to_local,
        )
        amd = render_extra(
            q.get("answer_html", ""), q.get("answer_title", ""), 0,
            article_pids, dict_pids, local_pages, assets, url_to_local,
        )
        rendered.append((q, qmd.strip(), amd.strip()))

    per_page = max(1, math.ceil(len(rendered) / 4))
    chunks = [rendered[i:i + per_page] for i in range(0, len(rendered), per_page)]
    pages_total = len(chunks)

    def item_md(q, qmd, amd, *, link_title=False) -> str:
        title = html.escape(q["title"])
        if link_title:
            title = f'<a href="{q["slug"]}.html">{title}</a>'
        parts = [f"## {title}"]
        if q.get("question_author"):
            parts.append(f"**Вопрос от:** {html.escape(q['question_author'])}")
        parts.append(qmd)
        if q.get("answer_title"):
            parts.append(f"### {html.escape(q['answer_title'])}")
        if q.get("answer_author"):
            parts.append(f"**Отвечает:** {author_label(q['answer_author'])}")
        parts.append(amd)
        parts.append("\n---\n")
        return "\n\n".join(p for p in parts if p)

    for page_no, chunk in enumerate(chunks, 1):
        title = "Вопросы и ответы"
        if pages_total > 1 and page_no > 1:
            title += f" — страница {page_no}"
        nav_parts = []
        if page_no > 1:
            prev = "./" if page_no == 2 else f"page-{page_no - 1}.html"
            nav_parts.append(f'<a href="{prev}">← Предыдущая</a>')
        nav_parts.append(f"<span>Страница {page_no} из {pages_total}</span>")
        if page_no < pages_total:
            nav_parts.append(f'<a href="page-{page_no + 1}.html">Следующая →</a>')
        nav_html = '<nav class="pagination">' + " ".join(nav_parts) + "</nav>"
        body = []
        if page_no == 1:
            body.append("Ответы экспертов сайта на вопросы читателей.")
        body.append(nav_html)
        body.extend(item_md(q, qmd, amd, link_title=True) for q, qmd, amd in chunk)
        body.append(nav_html)
        front = {
            "layout": "page",
            "title": title,
            "permalink": "/qa/" if page_no == 1 else f"/qa/page-{page_no}.html",
            "breadcrumbs": [{"title": "Вопросы и ответы"}],
            "description": "Вопросы читателей и ответы экспертов Генофонд.рф",
        }
        fn = out_dir / ("index.md" if page_no == 1 else f"page-{page_no}.md")
        fn.write_text(bm.front_matter(front) + "\n\n".join(body) + "\n", encoding="utf-8")

    for q, qmd, amd in rendered:
        body = [
            f"**Вопрос от:** {html.escape(q['question_author'])}" if q.get("question_author") else "",
            qmd,
        ]
        if q.get("answer_title"):
            body.append(f"## {html.escape(q['answer_title'])}")
        if q.get("answer_author"):
            body.append(f"**Отвечает:** {author_label(q['answer_author'])}")
        body.append(amd)
        body.append("[← Все вопросы и ответы](./)")
        front = {
            "layout": "page",
            "title": q["title"],
            "permalink": f"/qa/{q['slug']}.html",
            "breadcrumbs": [
                {"title": "Вопросы и ответы", "url": "/qa/"},
                {"title": q["title"]},
            ],
        }
        (out_dir / f"{q['slug']}.md").write_text(
            bm.front_matter(front) + "\n\n".join(x for x in body if x) + "\n",
            encoding="utf-8",
        )
    print(f"qa: {len(questions)} questions, {pages_total} listing pages", flush=True)


def build_toc(extra_data, articles, extra) -> None:
    rows = extra_data["toc"]["rows"]
    author_by_norm = {}
    for a in extra["authors"]["authors"]:
        author_by_norm[norm_name(a["name"])] = a
    category_by_title = {}
    for path in (SITE / "categories").glob("*.md"):
        try:
            text = path.read_text(encoding="utf-8")
            front = yaml.safe_load(text.split("---\n", 2)[1])
            if front.get("title"):
                category_by_title[front["title"]] = front.get("permalink")
        except Exception:
            pass
    out_dir = SITE / "toc"
    out_dir.mkdir(parents=True, exist_ok=True)
    chunks = [rows[i:i + 100] for i in range(0, len(rows), 100)]
    pages_total = len(chunks)

    def author_links(names):
        out = []
        for name in names or []:
            a = author_by_norm.get(norm_name(name))
            if a:
                out.append(f'<a href="../authors/{a["slug"]}.html">{html.escape(name)}</a>')
            else:
                out.append(html.escape(name))
        return ", ".join(out)

    for page_no, chunk in enumerate(chunks, 1):
        parts = ['<table class="toc-table">', '<thead><tr>'
                 '<th>№</th><th>Название</th><th>Автор</th>'
                 '<th>Раздел</th><th>Подраздел</th><th>Дата</th>'
                 '</tr></thead><tbody>']
        start = (page_no - 1) * 100
        for i, row in enumerate(chunk, start + 1):
            pid = row.get("post_id")
            title = html.escape(row.get("title") or "")
            if pid in articles:
                title = f'<a href="../articles/{pid}.html">{title}</a>'
            elif row.get("post_url"):
                title = f'<a href="{html.escape(row["post_url"])}">{title}</a>'
            s0 = html.escape(row.get("section_0_title") or "")
            s0_url = category_by_title.get(row.get("section_0_title"))
            if s0_url:
                s0_url = "../" + s0_url.lstrip("/")
                s0 = f'<a href="{html.escape(s0_url)}">{s0}</a>'
            s1 = html.escape(row.get("section_1_title") or "")
            s1_url = category_by_title.get(row.get("section_1_title"))
            if s1_url:
                s1_url = "../" + s1_url.lstrip("/")
                s1 = f'<a href="{html.escape(s1_url)}">{s1}</a>'
            parts.append(
                f"<tr><td>{i}</td><td>{title}</td>"
                f"<td>{author_links(row.get('author_names'))}</td>"
                f"<td>{s0}</td><td>{s1}</td>"
                f"<td>{html.escape(row.get('date') or '')}</td></tr>"
            )
        parts.append("</tbody></table>")
        nav = []
        if page_no > 1:
            prev = "./" if page_no == 2 else f"page-{page_no - 1}.html"
            nav.append(f'<a href="{prev}">← Предыдущая</a>')
        nav.append(f"Страница {page_no} из {pages_total}")
        if page_no < pages_total:
            nav.append(f'<a href="page-{page_no + 1}.html">Следующая →</a>')
        body = '<p class="toc-note">Статическая версия оглавления сайта.</p>'
        body += '<nav class="pagination">' + " ".join(nav) + "</nav>"
        body += "\n".join(parts)
        body += '<nav class="pagination">' + " ".join(nav) + "</nav>"
        front = {
            "layout": "page",
            "title": "Оглавление" + (f" — страница {page_no}" if pages_total > 1 else ""),
            "permalink": "/toc/" if page_no == 1 else f"/toc/page-{page_no}.html",
            "breadcrumbs": [{"title": "Оглавление"}],
        }
        fn = out_dir / ("index.html" if page_no == 1 else f"page-{page_no}.html")
        fn.write_text(bm.front_matter(front) + body, encoding="utf-8")
    print(f"toc: {len(rows)} rows, {pages_total} pages", flush=True)


def patch_navigation() -> None:
    path = SITE / "_data" / "navigation.yml"
    nav = yaml.safe_load(path.read_text(encoding="utf-8"))
    old_left = nav.get("left") or []
    categories = [
        item for item in old_left
        if item.get("title") not in {
            "О проекте", "Главная", "Вопросы и ответы", "Словарик",
            "Библиотека", "Об авторах и экспертах", "Оглавление", "О сайте",
        }
    ]
    left = [
        {"title": "О проекте", "url": "/articles/33.html"},
        {"title": "Главная", "url": "/"},
        *categories,
        {"title": "Вопросы и ответы", "url": "/qa/"},
        {"title": "Словарик", "url": "/dictionary/"},
        {"title": "Библиотека", "url": "/articles/41.html"},
        {"title": "Об авторах и экспертах", "url": "/authors/"},
        {"title": "Оглавление", "url": "/toc/"},
        {"title": "О сайте", "url": "/about.html"},
    ]
    nav["left"] = left
    path.write_text(
        yaml.safe_dump(nav, allow_unicode=True, sort_keys=False, width=120),
        encoding="utf-8",
    )


def append_css() -> None:
    path = SITE / "assets" / "css" / "style.css"
    css = path.read_text(encoding="utf-8")
    marker = "/* extra sections */"
    idx = css.find(marker)
    if idx >= 0:
        css = css[:idx].rstrip() + "\n"
    css += r"""

/* extra sections */
.alphabet {
  margin: 12px 0 22px;
  padding: 8px 10px;
  background: var(--beige);
  border: 1px solid var(--line);
  line-height: 1.9;
  font-size: 15px;
}
.alphabet a { text-decoration: none; padding: 0 2px; }
.alphabet a.current { font-weight: 700; color: #892000; }
.authors-grid { display: grid; grid-template-columns: 1fr; gap: 16px; }
.author-card {
  display: grid;
  grid-template-columns: 80px minmax(0, 1fr);
  grid-template-rows: auto auto auto;
  gap: 4px 12px;
  padding: 12px;
  background: #fdfaf6;
  border: 1px solid var(--line);
}
.author-photo { width: 80px; height: auto; grid-row: 1 / 4; }
.author-card h2 { margin: 0; font-size: 18px; color: var(--teal); font-family: "PT Sans", Arial, sans-serif; }
.author-description { margin: 0; font-size: 13px; color: #6e625a; overflow-wrap: anywhere; }
.author-links { margin: 0; font-size: 13px; }
.author-page h2 { color: var(--teal); font-family: "PT Sans", Arial, sans-serif; }
.author-list-link { margin: 10px 0 0; font-size: 14px; }
.qa-page h2, .qa-page h3 { color: var(--teal); font-family: "PT Sans", Arial, sans-serif; }
.toc-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.toc-table th, .toc-table td { padding: 5px 6px; border: 1px solid var(--line); vertical-align: top; }
.toc-table th { background: var(--beige); color: var(--teal); text-align: left; }
.toc-table tr:nth-child(even) { background: #fdfaf6; }
.toc-note { color: var(--muted); font-size: 13px; }
@media (max-width: 800px) { .authors-grid { grid-template-columns: 1fr; } }
"""
    path.write_text(css, encoding="utf-8")


def update_readme() -> None:
    path = SITE / "README.md"
    text = path.read_text(encoding="utf-8") if path.exists() else "# Сайт\n"
    # _site is Jekyll's generated preview output; it is not part of the archive.
    site_bytes = sum(
        p.stat().st_size
        for p in SITE.rglob("*")
        if p.is_file() and "_site" not in p.relative_to(SITE).parts
    )
    text = re.sub(
        r"около \*\*[\d.]+ ГБ\*\*",
        f"около **{site_bytes / (1024 ** 3):.1f} ГБ**",
        text,
        count=1,
    )
    category_count = len(list((SITE / "categories").glob("*.md")))
    text = re.sub(
        r"`categories/` — \d+ страниц",
        f"`categories/` — {category_count} страниц",
        text,
        count=1,
    )
    image_count = sum(
        1 for p in (SITE / "assets" / "images").rglob("*") if p.is_file()
    )
    file_count = sum(
        1 for p in (SITE / "assets" / "files").rglob("*") if p.is_file()
    )
    text = re.sub(
        r"`assets/images/` — \d+ изображений",
        f"`assets/images/` — {image_count} изображений",
        text,
        count=1,
    )
    text = re.sub(
        r"`assets/files/` — \d+ файлов",
        f"`assets/files/` — {file_count} файлов",
        text,
        count=1,
    )
    dictionary_count = len(load_json(EXTRA / "dictionary.json")["terms"])
    qa_count = len(load_json(EXTRA / "qa.json")["questions"])
    marker = "## Дополнительные восстановленные разделы"
    if marker not in text:
        text += f"""

{marker}

- `/articles/34352.html` — статья, добавленная из дополнительного архива.
- `/dictionary/` — Словарик: список по буквам алфавита и {dictionary_count} словарных статей.
- `/authors/` — Об авторах и экспертах: карточки авторов и списки их статей.
- `/qa/` — Вопросы и ответы: {qa_count} вопрос, 4 страницы списка и отдельные страницы вопросов.
- `/toc/` — Оглавление: статическая таблица на 1086 строк, разбитая на 11 страниц.
"""
    text = re.sub(
        r"`/articles/34352\.html` — .*",
        "`/articles/34352.html` — статья, добавленная из дополнительного архива.",
        text,
        count=1,
    )
    text = re.sub(
        r"`/dictionary/` — Словарик: список по буквам алфавита и \d+ словарных статей\.",
        f"`/dictionary/` — Словарик: список по буквам алфавита и {dictionary_count} словарных статей.",
        text,
        count=1,
    )
    text = re.sub(
        r"`/qa/` — Вопросы и ответы: \d+ вопрос, 4 страницы списка и отдельные страницы вопросов\.",
        f"`/qa/` — Вопросы и ответы: {qa_count} вопрос, 4 страницы списка и отдельные страницы вопросов.",
        text,
        count=1,
    )
    path.write_text(text, encoding="utf-8")


def patch_article_authors(extra, page_map) -> None:
    authors = extra["authors"]["authors"]
    by_name = {}
    for a in authors:
        by_name[norm_name(a["name"])] = a
        if a.get("full_name"):
            by_name[norm_name(a["full_name"])] = a

    for path in (SITE / "articles").glob("*.md"):
        text = path.read_text(encoding="utf-8")
        parts = text.split("---\n", 2)
        if len(parts) < 3:
            continue
        try:
            front = yaml.safe_load(parts[1]) or {}
        except Exception:
            continue
        author_value = front.get("author") or ""
        if not author_value:
            continue
        links = []
        for name in re.split(r"\s*[;,]\s*", author_value):
            name = bm.clean_ws(name)
            if not name:
                continue
            a = by_name.get(norm_name(name))
            if a:
                links.append({
                    "name": name,
                    "url": f"/authors/{a['slug']}.html",
                })
            else:
                links.append({"name": name})
        front["author_links"] = links
        path.write_text(bm.front_matter(front) + parts[2], encoding="utf-8")


def fix_portal_text() -> None:
    path = SITE / "articles" / "33.md"
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    text = text.replace(
        "**«Эксперты отвечают»**",
        "**«[Эксперты отвечают](../qa/)»**",
    )
    path.write_text(text, encoding="utf-8")


def remove_dictionary_category() -> None:
    """The dictionary is not a category any more."""
    category = SITE / "categories" / "slovarik.md"
    if category.exists():
        category.unlink()
    index = SITE / "index.md"
    if index.exists():
        text = index.read_text(encoding="utf-8")
        text = re.sub(
            r"\[Словарик\]\(categories/slovarik\.html\)(?: — \d+)?",
            "[Словарик](dictionary/)",
            text,
        )
        index.write_text(text, encoding="utf-8")
    article = SITE / "articles" / "9247.md"
    if not article.exists():
        return
    text = article.read_text(encoding="utf-8")
    parts = text.split("---\n", 2)
    if len(parts) < 3:
        return
    try:
        front = yaml.safe_load(parts[1]) or {}
    except Exception:
        return
    title = front.get("title") or "Культура подклошевых погребений"
    front["breadcrumbs"] = [
        {"title": "Словарик", "url": "/dictionary/"},
        {"title": title},
    ]
    article.write_text(bm.front_matter(front) + parts[2], encoding="utf-8")


def prune_assets() -> None:
    used: set[str] = set()
    pattern = re.compile(r"assets/(?:images|files)/([^)\"'\s]+)")
    paths = []
    for sub in ("articles", "categories", "dictionary", "authors", "qa", "toc", "comments"):
        paths.extend((SITE / sub).rglob("*"))
    paths.extend([SITE / "index.md", SITE / "about.md"])
    for path in paths:
        if not path.is_file() or path.suffix.lower() not in {".md", ".html", ".css"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:
            continue
        used.update(pattern.findall(text))
    # Keep every external dependency copied from public/_hosts, including the
    # ones that are not referenced by the generated pages.
    manifest = SITE / "_data" / "preserved_hosts.json"
    if manifest.is_file():
        try:
            preserved = json.loads(manifest.read_text(encoding="utf-8"))
        except Exception:
            preserved = {}
        for values in preserved.values():
            used.update(values or [])
    removed = 0
    for sub in ("images", "files"):
        directory = SITE / "assets" / sub
        if not directory.exists():
            continue
        for path in directory.iterdir():
            if path.is_file() and path.name not in used:
                path.unlink()
                removed += 1
    if removed:
        print(f"pruned {removed} unused asset files", flush=True)


def main() -> int:
    print("Building extra sections...", flush=True)
    extra = {
        "dictionary": load_json(EXTRA / "dictionary.json"),
        "authors": load_json(EXTRA / "authors.json"),
        "qa": load_json(EXTRA / "qa.json"),
        "toc": load_json(EXTRA / "toc.json"),
        "categories": load_json(EXTRA / "categories.json"),
    }
    articles = load_articles()
    local_pages = bm.load_local_page_map()
    url_to_local = bm.load_url_to_local_map()
    page_map, page_titles = build_page_map(extra, articles)
    assets = build_asset_map(extra, articles)
    build_dictionary(extra, articles, assets, local_pages, url_to_local)
    build_authors(extra, articles, assets, page_map, page_titles)
    build_qa(extra, articles, assets, local_pages, url_to_local)
    build_toc(extra, articles, extra)
    patch_article_authors(extra, page_map)
    patch_navigation()
    append_css()
    remove_dictionary_category()
    fix_original_links(page_map, page_titles)
    fix_portal_text()
    prune_assets()
    update_readme()
    print("Extra sections done.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
