#!/bin/bash
set -euo pipefail

# Для zim картинка должна иметь размер 48x48, поэтому картинка размера 16x16 не подходит
#cp public/favicon.png site/_site
convert public/static/favicon_192x192.png -resize 48x48 site/_site/favicon.png

# Создадим файл редиректов, чтобы ссылки типа /toc/ корректно работали
cd site/_site
find . -mindepth 2 -name "index.html" | sed 's|^\./||' | \
  awk -F'/index.html' '{print $1"/\tIndex\t"$1"/index.html\n"$1"\tIndex\t"$1"/index.html"}' > ../../redirects.tsv
cd ../..

# zimwriterfs из состава zim-tools 3.1.0 в Ubuntu 22.04 имеет баг с обработкой redirects.tsv,
# который исправили # только в версии 3.3.0. Чтобы решить эту проблему, нужна версия не ниже
# 3.3.0, путь к которой можно указать в переменной ZIMWRITERFS
ZIMWRITERFS="${ZIMWRITERFS:-zimwriterfs}"

$ZIMWRITERFS \
  --welcome=index.html \
  --illustration=favicon.png \
  --language=rus \
  --title="Генофонд.рф" \
  --description="Синтез наук об этногенезе" \
  --creator="ShurShur" \
  --publisher="Генофонд.рф" \
  -r redirects.tsv \
  site/_site/ \
  genofond.zim
