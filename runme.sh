#!/bin/bash

# Скачивание файлов сайат из архива Wayback Machine web.archive.org в каталог public/
# У меня заняло около 60 часов
webarchive-downloader-rust генофонд.рф

# Поиск и извлечение уникальных статей, результат записывается в articles_json/
python extract_articles.py

# Восстановление некоторых статей из их pdf-версий в recovered_pdf/ и в articles_json/
python recover_pdf_articles.py

# Создание статического jekyll-совместимого сайта в site
# Добавляет картинки, медиафайлы и документы, а также создаёт страницы комментариев
python build_markdown_site.py

# Генерация сайта с помощью jekyll
cd site
jekyll b
cd ..

# Сборка zim-файла genofond.zim
bash build_zim.sh
