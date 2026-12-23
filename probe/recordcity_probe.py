"""recordcity.jp を GitHub Actions から読めるか確かめる使い捨ての確認スクリプト。

取得したページを probe/out/ に保存し、要点を probe/out/summary.json に書く。
リクエストは十数回、間隔をあけて送る。
"""
import json
import os
import re
import time
from urllib.parse import urljoin, urlencode

import requests
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/123.0 Safari/537.36")
BASE = "https://www.recordcity.jp"
CAT = BASE + "/ja/catalog"
OUT = "probe/out"
os.makedirs(OUT, exist_ok=True)

s = requests.Session()
s.headers.update({"User-Agent": UA, "Accept-Language": "ja,en;q=0.8"})
summary = []
n = 0


def fetch(name, url, params=None, save=True):
    global n
    n += 1
    time.sleep(2)
    rec = {"name": name, "url": url, "params": params}
    try:
        r = s.get(url, params=params, timeout=40)
        rec.update(status=r.status_code, final_url=r.url, length=len(r.content),
                   encoding=r.encoding, apparent=r.apparent_encoding,
                   headers={k: v for k, v in r.headers.items()
                            if k.lower() in ("server", "content-type", "cf-ray", "x-cache",
                                             "via", "x-powered-by", "cache-control")},
                   cookies=list(s.cookies.keys()))
        if r.encoding and r.encoding.lower() == "iso-8859-1":
            r.encoding = r.apparent_encoding
        text = r.text
        if save:
            fn = f"{OUT}/{n:02d}_{name}.html"
            with open(fn, "w", encoding="utf-8") as f:
                f.write(text)
            rec["file"] = fn
        soup = BeautifulSoup(text, "html.parser")
        rec["title"] = soup.title.get_text(strip=True) if soup.title else None
        rec["forms"] = [{"action": f.get("action"), "method": f.get("method"),
                         "inputs": [(i.get("name"), i.get("type"), i.get("value"))
                                    for i in f.find_all(["input", "select"]) if i.get("name")]}
                        for f in soup.find_all("form")][:8]
        rec["challenge"] = bool(re.search(r"cf-chl|captcha|Just a moment|Access Denied|akamai",
                                          text, re.I))
        rec["n_item_links"] = len(set(a["href"] for a in soup.find_all("a", href=True)
                                      if re.search(r"/(item|product|detail|goods)", a["href"])))
        summary.append(rec)
        return r, soup
    except Exception as e:  # noqa: BLE001
        rec["error"] = repr(e)
        summary.append(rec)
        return None, None


def save_summary():
    with open(f"{OUT}/summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)


fetch("robots", BASE + "/robots.txt")
_, home = fetch("home", BASE + "/")
fetch("cat_used_lp_rock_recent", CAT, {"condition": "used", "narrow_down_2": "4",
                                       "narrow_down_3": "19", "recent": "1"})
fetch("artist_kana", CAT, {"artist": "スリーピー・ジョン・エスティス"})
fetch("artist_en", CAT, {"artist": "Sleepy John Estes"})
fetch("artist_en_coltrane", CAT, {"artist": "John Coltrane", "condition": "used"})
fetch("artist_kana_coltrane", CAT, {"artist": "ジョン・コルトレーン", "condition": "used"})

# トップページの検索フォームを探して英語のキーワードで検索する
kw_done = False
if home is not None:
    for f in home.find_all("form"):
        txt = [i for i in f.find_all("input") if i.get("name") and
               (i.get("type") in (None, "text", "search"))]
        if not txt:
            continue
        action = urljoin(BASE + "/", f.get("action") or "/ja/catalog")
        params = {i.get("name"): i.get("value") or "" for i in f.find_all("input")
                  if i.get("name") and i.get("type") == "hidden"}
        params[txt[0].get("name")] = "Sleepy John Estes"
        fetch("form_kw_sleepy", action, params)
        params[txt[0].get("name")] = "Coltrane"
        r, soup = fetch("form_kw_coltrane", action, params)
        kw_done = True
        # 結果の1件目の商品ページと2ページ目
        if soup is not None:
            links = [a["href"] for a in soup.find_all("a", href=True)
                     if re.search(r"/(item|product|detail|goods)", a["href"])]
            if links:
                fetch("item_page", urljoin(BASE + "/", links[0]))
            pg = [a["href"] for a in soup.find_all("a", href=True) if "page=2" in a["href"]]
            if pg:
                fetch("form_kw_coltrane_p2", urljoin(BASE + "/", pg[0]))
        break
if not kw_done:
    for key in ("keyword", "q", "word"):
        fetch(f"guess_{key}", CAT, {key: "Coltrane"})

save_summary()
for rec in summary:
    print(json.dumps({k: rec.get(k) for k in ("name", "status", "final_url", "length", "title",
                                              "challenge", "n_item_links", "error")},
                     ensure_ascii=False))
