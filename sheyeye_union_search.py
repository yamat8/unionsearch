"""sheyeye の新入荷リスト全件を diskunion の「レコード・中古在庫あり」で検索する。

使い方:
    python sheyeye_union_search.py OUTDIR [--cache DIR] [--prev prev_ids.json] [--workers 4]

OUTDIR に以下を書き出す:
    sheyeye_list.json   sheyeye から取得した全商品 (pid, artist, title)
    matches.json        リストのタイトルと一致した diskunion 中古レコード
    matches.csv         同上 (CSV)
    same_artist.csv     同じアーティストの別タイトルの中古レコード
    summary.json        件数など

--prev に前回の diskunion 商品ID一覧 (JSON 配列) を渡すと、
今回はじめて見つかったものに new=true が付き、消えたものが summary に入る。
"""
import argparse
import concurrent.futures as cf
import csv
import difflib
import hashlib
import json
import os
import re
import sys
import threading
import time
import unicodedata

import requests
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/123.0 Safari/537.36")
SHEYEYE_LIST = "https://www.sheyeye.com/?mode=cate&cbid=561707&csid=0&sort=n"
SHEYEYE_ITEM = "https://www.sheyeye.com/?pid="
DU_SEARCH = "https://diskunion.net/search/product"
DU = "https://diskunion.net"
DU_PAGE = 60          # diskunion の1ページ最大件数
ARTIST_MAX_PAGES = 10  # アーティスト検索で読む最大ページ数 (600件)
TITLE_MAX_PAGES = 3

VA_NAMES = {"va", "v a", "various", "various artists", "unknown artist", "unknown",
            "omnibus", "オムニバス"}
TITLE_STOP = {"the", "and", "of", "de", "des", "du", "la", "le", "les", "el", "los", "las",
              "del", "della", "di", "da", "der", "die", "das", "und", "et", "for", "von",
              "vol", "no", "part", "with", "from", "music", "musique", "musik"}

session = requests.Session()
session.headers["User-Agent"] = UA
_lock = threading.Lock()


# ---------------------------------------------------------------- 文字列処理
FOLD = str.maketrans({"ø": "o", "Ø": "O", "æ": "ae", "Æ": "AE", "ß": "ss", "œ": "oe",
                      "Œ": "OE", "ł": "l", "Ł": "L", "đ": "d", "Đ": "D", "ı": "i",
                      "²": "2", "³": "3", "’": "'", "‘": "'", "“": '"', "”": '"',
                      "‎": "", "‏": "", "･": "・"})


def fold(s):
    """アクセント記号を落とす (日本語はそのまま)。"""
    s = unicodedata.normalize("NFKC", (s or "").translate(FOLD))
    out = []
    for ch in unicodedata.normalize("NFKD", s):
        if unicodedata.combining(ch) and ch not in "゙゚":
            continue
        out.append(ch)
    return unicodedata.normalize("NFKC", "".join(out))


def is_cjk(ch):
    o = ord(ch)
    return (0x3040 <= o <= 0x30ff or 0x3400 <= o <= 0x9fff or 0xf900 <= o <= 0xfaff
            or 0xff66 <= o <= 0xff9f)


def norm(s):
    """比較用: 小文字・記号除去・& → and・先頭の the を落とす。"""
    s = fold(s).lower().replace("&", " and ")
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"_", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"^(the|a) ", "", s)
    return s


def tight(s):
    return norm(s).replace(" ", "")


def query_text(s):
    """diskunion の検索語: 記号を空白に、アクセントを落とす。"""
    s = fold(s)
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"_", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def strip_brackets(s):
    s = re.sub(r"\s*[\(\[【（][^\)\]】）]*[\)\]】）]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def title_variants(t):
    """(完全一致として扱う候補, 部分として扱う候補)"""
    full = {norm(t), norm(strip_brackets(t))}
    parts = set()
    for piece in re.split(r"\s+[-–—:/]\s+|\s*/\s*|\s*:\s+", t):
        for p in (piece, strip_brackets(piece)):
            n = norm(p)
            if n:
                parts.add(n)
    full.discard("")
    return full, parts - full


def du_title_variants(t):
    """diskunion 側のタイトル: 「英題 / 邦題」や (LP) などの付記を外す。"""
    full = {norm(t), norm(strip_brackets(t))}
    for piece in re.split(r"\s*/\s*", t):
        full.add(norm(piece))
        full.add(norm(strip_brackets(piece)))
    full = {re.sub(r"\s*\b(lp|2lp|3lp|12|7)\b\s*$", "", x).strip() for x in full}
    full.discard("")
    return full


def _split_names(p):
    segs = set()
    for x in re.split(r"\s*(?:/|&|,|\+|\band\b|\bwith\b|\bfeat\.?)\s*", p, flags=re.I):
        n = norm(strip_brackets(x))
        if n:
            segs.add(n)
            stripped = ENSEMBLE_TAIL.sub("", n).strip()
            if stripped:
                segs.add(stripped)
    return segs


def _segments(da):
    """diskunion のアーティスト表記を名前ごとに分ける。
    (本体の名前, 括弧内の名前) を返す。括弧内は「(GER)」「(TRAX)」のような注記も多い。"""
    main = _split_names(da) | _split_names(strip_brackets(da))
    inner = set()
    for p in re.findall(r"[\(\[（]([^\)\]）]+)[\)\]）]", da):
        inner |= _split_names(p)
    return main, inner - main


def _components(sa):
    comps = {sa, core_artist(sa)}
    for c in split_artist(sa):
        comps.add(c)
        comps.add(ENSEMBLE_TAIL.sub("", c).strip())
    return {n for n in (norm(strip_brackets(c)) for c in comps) if n}


def artist_match(sa, da, fuzzy=True):
    """リストのアーティストと diskunion のアーティストが同一人物/グループらしいか。
    名前ごとに、完全一致・語順どおりの包含 (2語以上)・20文字での途中切れを見る。
    fuzzy=True なら軽い綴り違い (類似度0.8以上) も認める (タイトルも一致するとき用)。"""
    main, inner = _segments(da)
    tda = tight(da)
    truncated = len(strip_brackets(da.split(" / ")[0]).strip()) in (19, 20, 21)
    for c in _components(sa):
        tc = c.replace(" ", "")
        if any(is_cjk(ch) for ch in c):
            if len(tc) >= 2 and tc in tda:
                return True
            continue
        # 括弧内の名前は2語以上の名前のときだけ照合する
        for s in main | (inner if len(c.split()) >= 2 else set()):
            if c == s or tc == s.replace(" ", ""):
                return True
            if len(c.split()) >= 2 and re.search(r"(^| )" + re.escape(c) + r"( |$)", s):
                return True
            if truncated and len(s) >= 8 and c.startswith(s):
                return True
            if fuzzy and len(c) >= 6 and len(s) >= 6 and difflib.SequenceMatcher(None, c, s).ratio() >= 0.8:
                return True
    return False


def same_artist_ok(sa, da):
    return artist_match(sa, da, fuzzy=False)


def is_va(a):
    return norm(a) in VA_NAMES or not norm(a)


def split_artist(a):
    parts = re.split(r"\s+(?:\+|&|/|with|feat\.?|featuring|and|und|et|y|e)\s+|\s*,\s*|\s*/\s*", a,
                     flags=re.I)
    return [p.strip() for p in parts if p.strip()]


ENSEMBLE_TAIL = re.compile(
    r"(\s+(big band|band|trio|quartet|quartett|quintet|quintett|sextet|septet|octet|seven|"
    r"group|groupe|orchestra|orchestre|ensemble|unit|cie|company))+$", re.I)


def core_artist(a):
    """先頭のアーティストから末尾の編成名 (Trio, Big Band 等) を外したもの。"""
    comps = split_artist(a)
    first = comps[0] if comps else a
    return ENSEMBLE_TAIL.sub("", first).strip() or first


def self_titled(t):
    return norm(t["title"]) == norm(t["artist"]) or norm(t["title"]) == norm(core_artist(t["artist"]))


# ---------------------------------------------------------------- 取得
def get(url, params=None, encoding=None):
    for attempt in range(5):
        try:
            r = session.get(url, params=params, timeout=40)
            if r.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r.content.decode(encoding, errors="replace") if encoding else r.text
        except Exception as e:  # noqa: BLE001
            wait = 5 * (attempt + 1)
            print(f"  retry {attempt + 1} in {wait}s: {e}", flush=True)
            time.sleep(wait)
    raise RuntimeError(f"failed: {url} {params}")


def fetch_sheyeye():
    items, order, page, maxpage = {}, [], 1, None
    while True:
        url = SHEYEYE_LIST + (f"&page={page}" if page > 1 else "")
        html = get(url, encoding="euc-jp")
        if maxpage is None:
            pages = [int(x) for x in re.findall(r"cbid=561707&csid=0&sort=n&page=(\d+)", html)]
            maxpage = max(pages) if pages else 1
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.select('a[href*="pid="]'):
            m = re.search(r"[?&]pid=(\d+)", a.get("href", ""))
            txt = a.get_text(" ", strip=True)
            if not m or not txt:
                continue
            pid = m.group(1)
            if pid not in items:
                items[pid] = txt
                order.append(pid)
            elif len(txt) > len(items[pid]):
                items[pid] = txt
        print(f"sheyeye page {page}/{maxpage}: {len(order)} items", flush=True)
        if page >= maxpage:
            break
        page += 1
        time.sleep(1.0)
    out = []
    for pid in order:
        txt = re.sub(r"\s+", " ", items[pid].replace("‎", "")).strip()
        m = re.match(r"^(.*?)\s+:\s+(.*)$", txt) or re.match(r"^([^:]{2,}?):\s+(.*)$", txt)
        artist, title = (m.group(1).strip(), m.group(2).strip()) if m else ("", txt)
        out.append({"pid": pid, "artist": artist, "title": title, "text": txt})
    return out


def parse_du(html):
    soup = BeautifulSoup(html, "html.parser")
    m = re.search(r"検索結果\(\s*<span>\s*([\d,]+)", html)
    count = int(m.group(1).replace(",", "")) if m else 0
    res = []
    for li in soup.select("li.wide-product-item"):
        link = li.select_one(".product-name a[href]")
        used = li.select_one(".old-product-info a.stock-info[href]")
        if not link or not used:
            continue
        code = re.search(r"/detail/(\d+)", link["href"])
        code = code.group(1) if code else link["href"].rstrip("/").split("/")[-1]
        price = li.select_one(".old-price")
        price = int(re.sub(r"\D", "", price.get_text())) if price and re.search(r"\d", price.get_text()) else None
        cnt = li.select_one(".stock-cnt")
        cnt = int(re.sub(r"\D", "", cnt.get_text())) if cnt and re.search(r"\d", cnt.get_text()) else None
        ranks = [x.get_text(strip=True) for x in li.select(".product-conditoin-rank li")]
        info_li = li.select_one(".produt-sell-infos li")
        info = re.sub(r"\s+", " ", info_li.get_text(" ", strip=True)) if info_li else ""
        label_a = info_li.select_one('a[href*="/label/"]') if info_li else None
        parts = [p.strip() for p in info.split(" / ") if p.strip()]
        label = label_a.get_text(strip=True) if label_a else ""
        if label and parts and parts[0] == label:
            parts = parts[1:]
        country = fmt = date = cat = ""
        rest = []
        for p in parts:
            if p == code:
                continue
            if not country and re.fullmatch(r"IMPORT|JPN|JAPAN|国内|輸入", p):
                country = p
            elif not fmt and re.search(r"LP|レコード|inch|EP|12\"|7\"|10\"|SP", p):
                fmt = p
            elif not date and re.search(r"\d{4}年", p):
                date = p
            else:
                rest.append(p)
        cat = rest[0] if rest else ""
        year = re.search(r"(\d{4})年", date)
        res.append({
            "code": code,
            "title": re.sub(r"\s+", " ", link.get_text(" ", strip=True)),
            "artist": re.sub(r"\s+", " ", (li.select_one(".product-artist") or link).get_text(" ", strip=True))
            if li.select_one(".product-artist") else "",
            "genre": (li.select_one(".product-category").get_text(" ", strip=True)
                      if li.select_one(".product-category") else ""),
            "label": label, "country": country, "format": fmt, "cat": cat,
            "year": year.group(1) if year else "",
            "price": price, "stock": cnt, "ranks": ranks,
            "url": DU + used["href"] if used["href"].startswith("/") else used["href"],
        })
    return count, res


class DU_Search:
    def __init__(self, cache_dir):
        self.cache_dir = cache_dir
        os.makedirs(cache_dir, exist_ok=True)
        self.n_net = 0

    def page(self, kw, pageno=1):
        key = hashlib.sha1(f"{kw}\t{pageno}".encode()).hexdigest()
        path = os.path.join(self.cache_dir, key + ".json")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            return d["count"], d["items"]
        params = {"base_search[keyword_search]": kw,
                  "base_search[formats][GeneralFormats][]": "2",   # レコード
                  "base_search[stock_condition][]": "9",           # 中古在庫あり
                  "base_search[disp_number]": str(DU_PAGE)}
        if pageno > 1:
            params["pageno"] = str(pageno)
        count, items = parse_du(get(DU_SEARCH, params))
        with _lock:
            self.n_net += 1
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"kw": kw, "page": pageno, "count": count, "items": items}, f, ensure_ascii=False)
        return count, items

    def all(self, kw, max_pages):
        count, items = self.page(kw)
        pages = min(max_pages, (count + DU_PAGE - 1) // DU_PAGE)
        for p in range(2, pages + 1):
            items += self.page(kw, p)[1]
        return count, items


# ---------------------------------------------------------------- 照合
def judge(item, cand, va=False):
    """一致度: '確実' / '要確認' / None"""
    if va:
        if not re.search(r"\bv\s*a\b|various|omnibus|オムニバス|compilation", norm(cand["artist"]) + " "
                         + cand["artist"].lower()):
            return None
    elif not artist_match(item["artist"], cand["artist"]):
        return None
    sfull, sparts = title_variants(item["title"])
    dfull = du_title_variants(cand["title"])
    if sfull & dfull:
        return "確実"
    if va or self_titled(item):
        # セルフタイトル作品は部分一致だと別作品を拾いやすい
        return None
    st = {x.replace(" ", "") for x in sfull | sparts}
    dt = {x.replace(" ", "") for x in dfull}
    if st & dt:
        return "要確認"
    raw = cand["title"].strip()
    # 旧データは20文字で切れている
    if len(raw) in (19, 20, 21):
        dn = tight(raw)
        if len(dn) >= 8 and any(x.startswith(dn) for x in st):
            return "要確認"
    for s in st:
        for d in dt:
            short, long_ = (s, d) if len(s) <= len(d) else (d, s)
            cjk = any(is_cjk(c) for c in short)
            if len(short) >= (5 if cjk else 10) and short in long_:
                return "要確認"
    # 主要な単語 (2語以上) がすべて diskunion 側のタイトルにある
    sig = {w for w in norm(strip_brackets(item["title"])).split() if w not in TITLE_STOP and len(w) >= 3}
    dwords = set(norm(cand["title"]).split())
    if len(sig) >= 2 and sig <= dwords:
        return "要確認"
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("outdir")
    ap.add_argument("--cache", default=None)
    ap.add_argument("--prev", default=None)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--sheyeye-json", default=None, help="取得済みの sheyeye リストを使う")
    args = ap.parse_args()
    os.makedirs(args.outdir, exist_ok=True)
    du = DU_Search(args.cache or os.path.join(args.outdir, "cache"))

    # 1) sheyeye リスト
    if args.sheyeye_json:
        with open(args.sheyeye_json, encoding="utf-8") as f:
            raw = json.load(f)
        lst = []
        for x in raw:
            txt = re.sub(r"\s+", " ", x["text"].replace("‎", "")).strip()
            m = re.match(r"^(.*?)\s+:\s+(.*)$", txt) or re.match(r"^([^:]{2,}?):\s+(.*)$", txt)
            a, t = (m.group(1).strip(), m.group(2).strip()) if m else ("", txt)
            lst.append({"pid": x["pid"], "artist": a, "title": t, "text": txt})
    else:
        lst = fetch_sheyeye()
    with open(os.path.join(args.outdir, "sheyeye_list.json"), "w", encoding="utf-8") as f:
        json.dump(lst, f, ensure_ascii=False, indent=0)
    # 同じ (artist, title) はまとめる
    uniq = {}
    for x in lst:
        k = (norm(x["artist"]), norm(x["title"]))
        uniq.setdefault(k, {**x, "pids": []})["pids"].append(x["pid"])
    titles = list(uniq.values())
    named = [t for t in titles if not is_va(t["artist"])]
    va = [t for t in titles if is_va(t["artist"])]
    print(f"sheyeye: {len(lst)} items, {len(titles)} titles ({len(named)} named, {len(va)} V.A.)", flush=True)

    # 2) アーティスト検索
    artists = sorted({t["artist"] for t in named})
    art_res = {}

    def do_artist(a):
        q = query_text(a)
        used_q, count, items = q, 0, []
        if q:
            count, items = du.page(q)
            if count == 0:
                comps = split_artist(a)
                if len(comps) > 1:
                    q2 = query_text(comps[0])
                    if len(q2) >= 4:
                        used_q = q2
                        count, items = du.page(q2)
            if count == 0:
                q3 = query_text(core_artist(a))
                if len(q3) >= 4 and q3 not in (q, used_q):
                    used_q = q3
                    count, items = du.page(q3)
            if 0 < count <= ARTIST_MAX_PAGES * DU_PAGE and count > len(items):
                count, items = du.all(used_q, ARTIST_MAX_PAGES)
        return a, used_q, count, items

    t0 = time.time()
    with cf.ThreadPoolExecutor(args.workers) as ex:
        for i, (a, q, count, items) in enumerate(ex.map(do_artist, artists), 1):
            art_res[a] = {"q": q, "count": count, "items": items,
                          "broad": count > ARTIST_MAX_PAGES * DU_PAGE}
            if i % 50 == 0 or i == len(artists):
                print(f"artist {i}/{len(artists)} net={du.n_net} {time.time() - t0:.0f}s", flush=True)

    # 3) 照合 (アーティスト検索結果)
    matches = {}  # (title key) -> list of (conf, cand)

    def add(t, conf, cand, how):
        k = (norm(t["artist"]), norm(t["title"]))
        lst_ = matches.setdefault(k, [])
        if all(c["code"] != cand["code"] for _, c, _ in lst_):
            lst_.append((conf, cand, how))

    for t in named:
        r = art_res[t["artist"]]
        if r["broad"]:
            continue
        for cand in r["items"]:
            conf = judge(t, cand)
            if conf:
                add(t, conf, cand, "artist")

    # 4) タイトル検索 (未一致のもの / V.A.)
    todo = [t for t in named if (norm(t["artist"]), norm(t["title"])) not in matches] + va

    def title_queries(t):
        """短いタイトルは「タイトル + アーティスト」を先に、だめならタイトルだけで。"""
        q = query_text(strip_brackets(t["title"])) or query_text(t["title"])
        if not q:
            return []
        if is_va(t["artist"]):
            return [q]
        if len(q.split()) < 2 or len(q) < 8:
            core = query_text(core_artist(t["artist"]))
            qs = [f"{q} {core}"] if core else []
            return qs + ([q] if len(q) >= 4 else [])
        return [q]

    def do_title(t):
        va_ = is_va(t["artist"])
        found = []
        for q in title_queries(t):
            count, items = du.all(q, TITLE_MAX_PAGES)
            for cand in items:
                conf = judge(t, cand, va=va_)
                if conf:
                    found.append((conf, cand))
            if found:
                break
        return t, found

    t0 = time.time()
    with cf.ThreadPoolExecutor(args.workers) as ex:
        for i, (t, found) in enumerate(ex.map(do_title, todo), 1):
            for conf, cand in found:
                add(t, conf, cand, "title")
            if i % 100 == 0 or i == len(todo):
                print(f"title {i}/{len(todo)} net={du.n_net} {time.time() - t0:.0f}s", flush=True)

    # 5) 出力
    prev = set()
    if args.prev and os.path.exists(args.prev):
        with open(args.prev, encoding="utf-8") as f:
            prev = set(json.load(f))
    rows = []
    for t in titles:
        k = (norm(t["artist"]), norm(t["title"]))
        for conf, c, how in matches.get(k, []):
            code = c["url"].rstrip("/").split("/")[-1]
            rows.append({
                "c": conf, "va": is_va(t["artist"]), "a": t["artist"], "t": t["title"],
                "sp": t["pids"][0], "da": c["artist"], "dt": c["title"], "p": c["price"],
                "n": c["stock"], "g": " ".join(c["ranks"]), "lb": c["label"], "co": c["country"],
                "fm": c["format"], "cat": c["cat"], "y": c["year"], "ge": c["genre"],
                "u": c["url"], "id": code, "new": bool(prev) and code not in prev, "how": how,
            })
    matched_codes = {r["id"] for r in rows}
    same = {}
    for a, r in art_res.items():
        if r["broad"]:
            continue
        for c in r["items"]:
            code = c["url"].rstrip("/").split("/")[-1]
            if code in matched_codes or not same_artist_ok(a, c["artist"]):
                continue
            same.setdefault(code, {"list_artist": a, **c})
    fields = ["c", "a", "t", "sp", "da", "dt", "p", "n", "g", "lb", "co", "fm", "cat", "y", "ge", "u", "new", "va"]
    with open(os.path.join(args.outdir, "matches.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=0)
    with open(os.path.join(args.outdir, "matches.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["確度", "リストのアーティスト", "リストのタイトル", "sheyeye URL", "diskunion アーティスト",
                    "diskunion タイトル", "中古最安(円)", "在庫", "盤質", "レーベル", "国", "形態", "品番", "年",
                    "ジャンル", "diskunion URL", "前回から新規", "V.A."])
        for r in rows:
            w.writerow([r["c"], r["a"], r["t"], SHEYEYE_ITEM + r["sp"], r["da"], r["dt"], r["p"], r["n"],
                        r["g"], r["lb"], r["co"], r["fm"], r["cat"], r["y"], r["ge"], r["u"],
                        "新規" if r["new"] else "", "V.A." if r["va"] else ""])
    with open(os.path.join(args.outdir, "same_artist.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["リストのアーティスト", "diskunion アーティスト", "diskunion タイトル", "中古最安(円)", "在庫",
                    "盤質", "レーベル", "国", "形態", "品番", "年", "ジャンル", "diskunion URL"])
        for c in sorted(same.values(), key=lambda c: (c["list_artist"].lower(), c["title"])):
            w.writerow([c["list_artist"], c["artist"], c["title"], c["price"], c["stock"], " ".join(c["ranks"]),
                        c["label"], c["country"], c["format"], c["cat"], c["year"], c["genre"], c["url"]])
    gone = sorted(prev - matched_codes) if prev else []
    summary = {
        "sheyeye_items": len(lst), "titles": len(titles), "named_titles": len(named), "va_titles": len(va),
        "matched_titles": len({(r["a"], r["t"]) for r in rows}),
        "matched_titles_named": len({(r["a"], r["t"]) for r in rows if not r["va"]}),
        "rows": len(rows), "sure": sum(r["c"] == "確実" for r in rows),
        "check": sum(r["c"] == "要確認" for r in rows), "new_rows": sum(r["new"] for r in rows),
        "same_artist_rows": len(same), "gone_prev_ids": gone, "du_requests": du.n_net,
        "broad_artists": [a for a, r in art_res.items() if r["broad"]],
    }
    with open(os.path.join(args.outdir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in summary.items() if k not in ("gone_prev_ids", "broad_artists")},
                     ensure_ascii=False))
    print("gone:", len(gone), "broad:", summary["broad_artists"][:20])


if __name__ == "__main__":
    sys.exit(main())
