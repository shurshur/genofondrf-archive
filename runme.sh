#!/bin/bash

# Скачивание файлов сайат из архива Wayback Machine web.archive.org в каталог public/
# У меня заняло около 60 часов
webarchive-downloader-rust генофонд.рф

# Поиск и извлечение уникальных статей, результат записывается в articles_json/
python extract_articles.py

# Восстановление некоторых статей из их pdf-версий в recovered_pdf/ и в articles_json/
python recover_pdf_articles.py

# Если есть свежая копия оригинального сайта в orig/, объединить её с веб-архивом.
# Без orig/ скрипт ничего не делает и используется только веб-архив.
python merge_orig_articles.py

# Восстановление дополнительных данных и создание дополнительных секций:
# словарика, оглавления, вопросов-ответов, страниц авторов - в каталог extra_data
python prepare_extra_sections.py

# Создание статического jekyll-совместимого сайта в site
# Добавляет картинки, медиафайлы и документы, а также создаёт страницы комментариев
# Этот скрипт также вызывает build_extra_sections.py, поэтому отдельно его запускать не нужно
python build_markdown_site.py

# Проверка проблемных мест Markdown-конвертации (отчёт markdown_issues_report.txt)
python check_markdown_issues.py || true

# Генерация сайта с помощью jekyll
cd site
jekyll b
cd ..

# Сборка zim-файла genofond.zim
bash build_zim.sh
