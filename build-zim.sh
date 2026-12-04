#!/bin/bash

cp public/favicon.png site/_site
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
