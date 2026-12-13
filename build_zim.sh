#!/bin/bash
set -euo pipefail

# Для zim картинка должна иметь размер 48x48, поэтому картинка размера 16x16 не подходит
#cp public/favicon.png site/_site
convert public/static/favicon_192x192.png -resize 48x48 site/_site/favicon.png

# Переписываем внутренние ссылки в относительные файловые пути.  Это нужно
# для kiwix-serve, Android и других читалок ZIM.  Ссылки с data-no-relativize
# (например, «Оригинальная страница») остаются абсолютными.
python3 relativize_site.py site/_site

# redirects.tsv больше не нужен: relativize_site.py переписывает ссылки на
# директории в явные .../index.html.  Поэтому подойдёт и zimwriterfs из
# zim-tools 3.1.0; ZIMWRITERFS можно переопределить при необходимости.
ZIMWRITERFS="${ZIMWRITERFS:-zimwriterfs}"

# zimwriterfs отказывается перезаписывать существующий файл
rm -f genofond.zim

$ZIMWRITERFS \
  --welcome=index.html \
  --illustration=favicon.png \
  --language=rus \
  --title="Генофонд.рф" \
  --description="Синтез наук об этногенезе" \
  --creator="ShurShur" \
  --publisher="Генофонд.рф" \
  site/_site/ \
  genofond.zim
