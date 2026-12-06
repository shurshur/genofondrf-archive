#!/bin/bash

# Для zim картинка должна иметь размер 48x48, поэтому картинка размера 16x16 не подходит
#cp public/favicon.png site/_site
convert public/static/favicon_192x192.png -resize 48x48 site/_site/favicon.png

zimwriterfs \
  --welcome=index.html \
  --illustration=favicon.png \
  --language=rus \
  --title="Генофонд.рф" \
  --description="Синтез наук об этногенезе" \
  --creator="ShurShur" \
  --publisher="Генофонд.рф" \
  site/_site/ \
  genofond.zim
