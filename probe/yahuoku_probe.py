"""ヤフオクのキーワード検索を GitHub Actions から読めるか確かめる使い捨ての確認スクリプト。

robots.txt で禁止されていない、キーワードだけの検索 (/search/search?p=...) を
5回だけ、間隔をあけて送る。取得したページを probe/out_yahuoku/ に保存し、
要点を summary.json に書く。
"""
import json
import os
import re
import time

import requests
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
SEARCH = "https://auctions.yahoo.co.jp/search/search"
OUT = "probe/out_yahuoku"
KEYWORDS = ["Meredith Monk", "メレディス・モンク", "Egberto Gismonti",
            "Conrad Schnitzler", "宮下伸"]
os.makedirs(OUT, exist_ok=True)

s = requests.Session()
s.headers.update({
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
})
summary = []
for i, kw in enumerate(KEYWORDS, 1):
    time.sleep(5)
    rec = {"keyword": kw}
    try:
        r = s.get(SEARCH, params={"p": kw}, timeout=40)
        html = r.text
        fn = f"{OUT}/{i:02d}.html"
        with open(fn, "w", encoding="utf-8") as f:
            f.write(html)
        soup = BeautifulSoup(html, "html.parser")
        rec.update(
            status=r.status_code, final_url=r.url, length=len(html), file=fn,
            headers={k: v for k, v in r.headers.items()
                     if k.lower() in ("server", "content-type", "x-cache", "via", "cache-control")},
            title=soup.title.get_text(strip=True) if soup.title else None,
            challenge=bool(re.search(r"captcha|Access Denied|unusual traffic|ロボット",
                                     html, re.I)),
            n_item_links=len(set(a["href"] for a in soup.find_all("a", href=True)
                                 if re.search(r"/jp/auction/[a-z]?\d+", a["href"]))),
            has_next_data=bool(soup.find("script", id="__NEXT_DATA__")),
            count_text=[t.strip() for t in soup.find_all(string=re.compile(r"\d[\d,]*件"))][:5],
        )
    except Exception as e:  # noqa: BLE001
        rec["error"] = repr(e)
    summary.append(rec)
    print(json.dumps({k: rec.get(k) for k in ("keyword", "status", "length", "title",
                                              "challenge", "n_item_links", "error")},
                     ensure_ascii=False))

with open(f"{OUT}/summary.json", "w", encoding="utf-8") as f:
    json.dump(summary, f, ensure_ascii=False, indent=1)
