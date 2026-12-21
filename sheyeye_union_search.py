"""sheyeye の新入荷リストを diskunion の「レコード・中古在庫あり」で検索する。

毎日の自動実行 (GitHub Actions から):
    python sheyeye_union_search.py daily --dir union

    union/sheyeye_list.json  検索するリスト (月に一度 sheyeye の新入荷を足す)
    union/state.json         これまでに見つけた diskunion 中古盤と在庫数、新着の履歴
    union/latest.md          新着の履歴 (GitHub 上でそのまま読める)
    union/matches.md         いま販売中の一致盤の一覧
    union/matches.csv        同上 (CSV)
    union/matches.json       同上 (JSON)
    union/same_artist.md     同じアーティストの別タイトルの中古盤 (初めて見つかった日の新しい順)
    union/same_artist.csv    同上 (CSV)
    union/summary.json       件数など

    新しく見つかった盤や在庫が増えた盤があれば ntfy (環境変数 NTFY_TOPIC) に通知する。
    なければ「検索完了（新着なし）」を通知するので、毎回かならず1通は届く。
    その日すでに実行済みなら何もしない (--force で再実行)。

手動で一度だけ検索する:
    python sheyeye_union_search.py search OUTDIR [--cache DIR] [--prev prev_ids.json] [--sheyeye-json FILE]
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
        self.failed = 0
        self.keys = set()

    def page(self, kw, pageno=1):
        key = hashlib.sha1(f"{kw}\t{pageno}".encode()).hexdigest()
        with _lock:
            self.keys.add(key)
        path = os.path.join(self.cache_dir, key + ".json")
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
                return d["count"], d["items"]
            except (OSError, ValueError, KeyError):
                pass  # 壊れたキャッシュは使わずに取り直す
        params = {"base_search[keyword_search]": kw,
                  "base_search[formats][GeneralFormats][]": "2",   # レコード
                  "base_search[stock_condition][]": "9",           # 中古在庫あり
                  "base_search[disp_number]": str(DU_PAGE)}
        if pageno > 1:
            params["pageno"] = str(pageno)
        try:
            count, items = parse_du(get(DU_SEARCH, params))
        except Exception as e:  # noqa: BLE001
            with _lock:
                self.failed += 1
            print(f"  FAILED {kw!r} p{pageno}: {e}", flush=True)
            return 0, []
        with _lock:
            self.n_net += 1
        # 同じ検索語を別スレッドが同時に引くことがあるので、書きかけのファイルを
        # 読まれないよう一時ファイルに書いてから置き換える
        tmp = f"{path}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"kw": kw, "page": pageno, "count": count, "items": items}, f, ensure_ascii=False)
        os.replace(tmp, path)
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


def parse_list_text(txt):
    txt = re.sub(r"\s+", " ", txt.replace("‎", "")).strip()
    m = re.match(r"^(.*?)\s+:\s+(.*)$", txt) or re.match(r"^([^:]{2,}?):\s+(.*)$", txt)
    a, t = (m.group(1).strip(), m.group(2).strip()) if m else ("", txt)
    return {"artist": a, "title": t, "text": txt}


def load_list(path):
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    return [{"pid": x["pid"], **parse_list_text(x["text"])} for x in raw]


def update_list(lst, max_pages=50):
    """sheyeye の新入荷を新しい順に読み、リストに無い商品を先頭に足す。
    1ページ (20点) 丸ごと既知になったところで止める。"""
    known = {x["pid"] for x in lst}
    added, page = [], 1
    while page <= max_pages:
        url = SHEYEYE_LIST + (f"&page={page}" if page > 1 else "")
        html = get(url, encoding="euc-jp")
        soup = BeautifulSoup(html, "html.parser")
        found = {}
        for a in soup.select('a[href*="pid="]'):
            m = re.search(r"[?&]pid=(\d+)", a.get("href", ""))
            txt = a.get_text(" ", strip=True)
            if m and txt and len(txt) > len(found.get(m.group(1), "")):
                found[m.group(1)] = txt
        fresh = [(pid, txt) for pid, txt in found.items() if pid not in known]
        for pid, txt in fresh:
            known.add(pid)
            added.append({"pid": pid, **parse_list_text(txt)})
        print(f"sheyeye page {page}: {len(found)} items, {len(fresh)} new", flush=True)
        if not found or not fresh:
            break
        page += 1
        time.sleep(1.0)
    return added + lst


def run_search(lst, du, workers):
    """リスト全体を検索して (rows, same, info) を返す。"""
    uniq = {}
    for x in lst:
        k = (norm(x["artist"]), norm(x["title"]))
        uniq.setdefault(k, {**x, "pids": []})["pids"].append(x["pid"])
    titles = list(uniq.values())
    named = [t for t in titles if not is_va(t["artist"])]
    va = [t for t in titles if is_va(t["artist"])]
    print(f"list: {len(lst)} items, {len(titles)} titles ({len(named)} named, {len(va)} V.A.)", flush=True)

    # 1) アーティスト検索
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
    with cf.ThreadPoolExecutor(workers) as ex:
        for i, (a, q, count, items) in enumerate(ex.map(do_artist, artists), 1):
            art_res[a] = {"q": q, "count": count, "items": items,
                          "broad": count > ARTIST_MAX_PAGES * DU_PAGE}
            if i % 200 == 0 or i == len(artists):
                print(f"artist {i}/{len(artists)} net={du.n_net} failed={du.failed} {time.time() - t0:.0f}s",
                      flush=True)

    # 2) 照合 (アーティスト検索結果)
    matches = {}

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

    # 3) タイトル検索 (未一致のもの / V.A.)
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
    with cf.ThreadPoolExecutor(workers) as ex:
        for i, (t, found) in enumerate(ex.map(do_title, todo), 1):
            for conf, cand in found:
                add(t, conf, cand, "title")
            if i % 500 == 0 or i == len(todo):
                print(f"title {i}/{len(todo)} net={du.n_net} failed={du.failed} {time.time() - t0:.0f}s",
                      flush=True)

    # 4) 結果
    rows = []
    for t in titles:
        k = (norm(t["artist"]), norm(t["title"]))
        for conf, c, how in matches.get(k, []):
            rows.append({
                "c": conf, "va": is_va(t["artist"]), "a": t["artist"], "t": t["title"],
                "sp": t["pids"][0], "da": c["artist"], "dt": c["title"], "p": c["price"],
                "n": c["stock"], "g": " ".join(c["ranks"]), "lb": c["label"], "co": c["country"],
                "fm": c["format"], "cat": c["cat"], "y": c["year"], "ge": c["genre"],
                "u": c["url"], "id": c["url"].rstrip("/").split("/")[-1], "how": how,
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
    info = {
        "list_items": len(lst), "titles": len(titles), "named_titles": len(named), "va_titles": len(va),
        "matched_titles": len({(r["a"], r["t"]) for r in rows}),
        "matched_titles_named": len({(r["a"], r["t"]) for r in rows if not r["va"]}),
        "rows": len(rows), "sure": sum(r["c"] == "確実" for r in rows),
        "check": sum(r["c"] == "要確認" for r in rows), "same_artist_rows": len(same),
        "du_requests": du.n_net, "du_queries": len(du.keys), "du_failed": du.failed,
        "broad_artists": [a for a, r in art_res.items() if r["broad"]],
    }
    return rows, same, info


# ---------------------------------------------------------------- 書き出し
MATCH_HEAD = ["確度", "リストのアーティスト", "リストのタイトル", "sheyeye URL", "diskunion アーティスト",
              "diskunion タイトル", "中古最安(円)", "在庫", "盤質", "レーベル", "国", "形態", "品番", "年",
              "ジャンル", "diskunion URL", "V.A."]


def match_csv_row(r):
    return [r["c"], r["a"], r["t"], SHEYEYE_ITEM + r["sp"], r["da"], r["dt"], r["p"], r["n"],
            r["g"], r["lb"], r["co"], r["fm"], r["cat"], r["y"], r["ge"], r["u"], "V.A." if r["va"] else ""]


def sorted_same(same, same_first=None):
    """同じアーティストの別タイトルを (code, 盤) で返す。same_first があれば初出の新しい順。"""
    items = sorted(same.items(), key=lambda kv: (kv[1]["list_artist"].lower(), kv[1]["title"]))
    if same_first is not None:
        items.sort(key=lambda kv: same_first.get(kv[0], ""), reverse=True)
    return items


def write_tables(outdir, rows, same, extra_cols=None, same_first=None):
    with open(os.path.join(outdir, "matches.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=0)
    with open(os.path.join(outdir, "matches.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(MATCH_HEAD + [h for h, _ in (extra_cols or [])])
        for r in rows:
            w.writerow(match_csv_row(r) + [fn(r) for _, fn in (extra_cols or [])])
    with open(os.path.join(outdir, "same_artist.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        head = ["リストのアーティスト", "diskunion アーティスト", "diskunion タイトル", "中古最安(円)", "在庫",
                "盤質", "レーベル", "国", "形態", "品番", "年", "ジャンル", "diskunion URL"]
        w.writerow((["初出"] if same_first is not None else []) + head)
        for code, c in sorted_same(same, same_first):
            row = [c["list_artist"], c["artist"], c["title"], c["price"], c["stock"], " ".join(c["ranks"]),
                   c["label"], c["country"], c["format"], c["cat"], c["year"], c["genre"], c["url"]]
            w.writerow(([same_first.get(code, "")] if same_first is not None else []) + row)


def write_same_markdown(d, same, same_first, today, baseline=None):
    """同じアーティストの別タイトルを、初出の日ごとに新しい順で並べる。
    baseline: 最初に記録を始めた日 (その日の分は「それ以前から在庫があったもの」を含む)"""
    items = sorted_same(same, same_first)
    n_new = sum(same_first.get(code) == today for code, _ in items)
    lines = [f"# sheyeye × diskunion 同じアーティストの別タイトル（{len(items):,}点）", "",
             f"{today} 時点。sheyeye リストのアーティストの、リストにないタイトルで diskunion に中古在庫があるもの。"
             f"初めて見つかった日の新しい順（今回の新着 {n_new}点）。", "",
             "[新着の履歴](latest.md) ・ [一致盤の一覧](matches.md) ・ [CSV](same_artist.csv)"]
    day = None
    for code, c in items:
        first = same_first.get(code, "") or "日付なし"
        if first != day:
            day = first
            cnt = sum(1 for k, _ in items if (same_first.get(k, "") or "日付なし") == day)
            label = f"{day} 以前から" if day == baseline else day
            lines += ["", f"## {label}（{cnt}点）", ""]
        meta = " / ".join(x for x in (c["format"], c["label"], c["country"], c["year"]) if x)
        lines.append(f"- **{md_cell(c['list_artist'])}** — [{md_cell(c['title'])}]({c['url']})"
                     f"（{md_cell(c['artist'])}）{md_cell(meta)} 盤質{md_cell(' '.join(c['ranks']) or '—')} "
                     f"{yen(c['price'])}より 在庫{c['stock'] or 1}点")
    with open(os.path.join(d, "same_artist.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return n_new


def md_cell(s):
    return str(s if s is not None else "").replace("|", "／").replace("\n", " ")


def yen(p):
    return f"¥{p:,}" if isinstance(p, int) else "—"


def event_line(e):
    kind = "新規" if e["kind"] == "new" else f"在庫+{e['plus']}"
    chk = "・要確認" if e["c"] == "要確認" else ""
    return (f"- **{md_cell(e['a'])}** / {md_cell(e['t'])} — [{md_cell(e['dt'])}]({e['u']}) "
            f"盤質{md_cell(e['g'] or '—')} {yen(e['p'])}より 在庫{e['n']}点（{kind}{chk}）")


def write_markdown(d, rows, state, info, today, added, n_same_new=None):
    codes = state["codes"]
    first = lambda r: codes.get(r["id"], {}).get("first", "")
    rs = sorted(sorted(rows, key=lambda r: r["a"].lower()), key=first, reverse=True)
    lines = [f"# sheyeye × diskunion いま販売中の中古盤（{len(rows)}点）", "",
             f"{today} 時点。sheyeye リスト {info['list_items']:,}点（V.A.を除く {info['named_titles']:,}タイトル）のうち "
             f"{info['matched_titles_named']}タイトルが diskunion で中古販売中です。"
             f"確実 {info['sure']}点・要確認 {info['check']}点。新しく見つかった順。", "",
             "[新着の履歴](latest.md) ・ [CSV](matches.csv) ・ "
             "[同じアーティストの別タイトル（新着順）](same_artist.md)", "",
             "| 初出 | 確度 | リストの名前 | diskunionの表記 | 盤質 | 在庫 | 中古価格 |",
             "|---|---|---|---|---|---|---|"]
    for r in rs:
        lines.append(f"| {first(r)} | {r['c']} | **{md_cell(r['a'])}**<br>{md_cell(r['t'])} | "
                     f"[{md_cell(r['dt'])}]({r['u']})<br>{md_cell(r['da'])} | {md_cell(r['g'] or '—')} | "
                     f"{r['n']}点 | {yen(r['p'])}より |")
    with open(os.path.join(d, "matches.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    hist = state.get("history", [])
    lines = ["# sheyeye × diskunion 新着の履歴", "",
             f"最終実行: {today}（毎日13時・21時ごろ）。いま販売中 {len(rows)}点 → [一覧](matches.md)", ""]
    if n_same_new is not None:
        lines += [f"同じアーティストの別タイトル: 今回の新着 {n_same_new}点 → [新着順の一覧](same_artist.md)", ""]
    if added:
        lines += [f"{today}: sheyeye リストに {len(added)}点を追加しました。", ""]
    if not hist:
        lines.append("まだ新着はありません。")
    day = None
    for e in hist:
        if e["date"] != day:
            day = e["date"]
            lines += ["", f"## {day}", ""]
        lines.append(event_line(e))
    with open(os.path.join(d, "latest.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def ntfy(title, message, click=None, tags=None):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        print(f"NTFY_TOPIC undefined; skip notify:\n{title}\n{message}")
        return
    payload = {"topic": topic, "title": title, "message": message, "tags": tags or []}
    if click:
        payload["click"] = click
    requests.post("https://ntfy.sh/", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                  headers={"Content-Type": "application/json"}, timeout=30).raise_for_status()


def repo_url(path):
    server, repo = os.environ.get("GITHUB_SERVER_URL"), os.environ.get("GITHUB_REPOSITORY")
    ref = os.environ.get("GITHUB_REF_NAME") or "main"
    return f"{server}/{repo}/blob/{ref}/{path}" if server and repo else None


def notify(events, added, d, info=None):
    # 毎回かならず1通は届くようにする: 新着があればその通知が完了の合図、なければ「完了」を送る
    if not events and not added:
        info = info or {}
        lines = [f"新着なし。いま販売中 {info.get('rows', '?')}点"
                 f"（確実{info.get('sure', '?')}・要確認{info.get('check', '?')}）"]
        if info.get("same_artist_new"):
            lines.append(f"同じアーティストの別タイトル 新着 {info['same_artist_new']}点")
        if info.get("partial"):
            lines.append(f"※ diskunion への問い合わせが一部失敗（{info.get('du_failed', '?')}件）")
        ntfy("sheyeye×union 検索完了", "\n".join(lines), repo_url(f"{d}/latest.md"), ["white_check_mark"])
        return
    if events:
        body, more = [], 0
        for e in events:
            kind = "新規" if e["kind"] == "new" else f"在庫+{e['plus']}"
            chk = "・要確認" if e["c"] == "要確認" else ""
            item = (f"・{e['a']} / {e['t']}\n  {e['g'] or '—'} {yen(e['p'])} 在庫{e['n']}点（{kind}{chk}）\n  {e['u']}")
            if len("\n".join(body + [item]).encode("utf-8")) > 3300:
                more += 1
            else:
                body.append(item)
        if more:
            body.append(f"…ほか {more}点（リンク先の履歴を見てください）")
        click = events[0]["u"] if len(events) == 1 else repo_url(f"{d}/latest.md")
        ntfy(f"sheyeye×union 新着 {len(events)}点", "\n".join(body), click, ["cd", "bell"])
    if added:
        names = "\n".join(f"・{x['text']}" for x in added[:15])
        if len(added) > 15:
            names += f"\n…ほか {len(added) - 15}点"
        ntfy(f"sheyeyeリストに {len(added)}点を追加", names, repo_url(f"{d}/latest.md"), ["memo"])


def jst_today():
    from zoneinfo import ZoneInfo
    import datetime
    return datetime.datetime.now(ZoneInfo("Asia/Tokyo")).date().isoformat()


def cmd_daily(args):
    d = args.dir
    list_path, state_path = os.path.join(d, "sheyeye_list.json"), os.path.join(d, "state.json")
    state = {"last_run": None, "list_updated": None, "codes": {}, "history": []}
    if os.path.exists(state_path):
        with open(state_path, encoding="utf-8") as f:
            state.update(json.load(f))
    today = args.today or jst_today()
    if state.get("last_run") == today and not args.force:
        print(f"already ran on {today}; nothing to do.")
        return 0

    lst = load_list(list_path)
    added = []
    if args.update_list == "yes" or (args.update_list == "auto" and state.get("list_updated") != today[:7]):
        new_lst = update_list(lst)
        added = new_lst[:len(new_lst) - len(lst)]
        lst = new_lst
        with open(list_path, "w", encoding="utf-8") as f:
            json.dump([{"pid": x["pid"], "text": x["text"]} for x in lst], f, ensure_ascii=False, indent=0)
        state["list_updated"] = today[:7]
        print(f"list updated: +{len(added)}", flush=True)

    import tempfile
    du = DU_Search(args.cache or tempfile.mkdtemp(prefix="du-cache-"))
    rows, same, info = run_search(lst, du, args.workers)
    if du.failed > max(30, len(du.keys) // 50):
        print(f"too many failed requests ({du.failed}/{len(du.keys)}); state not updated.")
        return 1
    partial = du.failed > 0

    # 前回との差分: 新しく出た盤、在庫が増えた盤
    codes, events, now = state["codes"], [], {}
    for r in rows:
        now.setdefault(r["id"], r)
    for code, r in now.items():
        n = r["n"] or 1
        old = codes.get(code)
        oldn = old["n"] if old else 0
        if n > oldn:
            events.append({**{k: r[k] for k in ("a", "t", "da", "dt", "p", "n", "g", "c", "u", "id")},
                           "n": n, "plus": n - oldn, "kind": "new" if oldn == 0 else "more", "date": today})
        codes[code] = {"n": n, "first": old["first"] if old and oldn > 0 else today, "last": today,
                       "a": r["a"], "t": r["t"], "p": r["p"], "c": r["c"]}
    if not partial:
        for code, v in codes.items():
            if code not in now and v["n"] > 0:
                v["n"], v["gone"] = 0, today
    import datetime
    cutoff = (datetime.date.fromisoformat(today) - datetime.timedelta(days=400)).isoformat()
    state["codes"] = {k: v for k, v in codes.items() if v["n"] > 0 or v["last"] >= cutoff}
    state["history"] = (events + state.get("history", []))[:300]
    state["last_run"] = today

    # 同じアーティストの別タイトル: 初めて見つかった日 (売り切れて再び出たらその日) を記録する
    if "same" not in state:
        state["same_baseline"] = today
    sstate = state.get("same", {})
    for code, c in same.items():
        old = sstate.get(code)
        first = old["first"] if old and old.get("n", 0) > 0 else today
        sstate[code] = {"n": c["stock"] or 1, "first": first, "last": today}
    if not partial:
        for code, v in sstate.items():
            if code not in same and v["n"] > 0:
                v["n"], v["gone"] = 0, today
    state["same"] = {k: v for k, v in sstate.items() if v["n"] > 0 or v["last"] >= cutoff}
    same_first = {k: v["first"] for k, v in state["same"].items()}

    write_tables(d, rows, same, [("初出", lambda r: state["codes"].get(r["id"], {}).get("first", ""))],
                 same_first=same_first)
    n_same_new = write_same_markdown(d, same, same_first, today, state.get("same_baseline"))
    write_markdown(d, rows, state, info, today, added, n_same_new)
    info.update({"date": today, "events": len(events), "list_added": len(added), "partial": partial,
                 "same_artist_new": n_same_new})
    with open(os.path.join(d, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=1)
    if not args.no_notify:
        notify(events, added, d, info)
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in info.items() if k != "broad_artists"}, ensure_ascii=False))
    for e in events:
        print("EVENT", e["kind"], e["a"], "/", e["t"], "=>", e["dt"], e["u"])
    return 0


def cmd_search(args):
    os.makedirs(args.outdir, exist_ok=True)
    du = DU_Search(args.cache or os.path.join(args.outdir, "cache"))
    lst = load_list(args.sheyeye_json) if args.sheyeye_json else fetch_sheyeye()
    with open(os.path.join(args.outdir, "sheyeye_list.json"), "w", encoding="utf-8") as f:
        json.dump(lst, f, ensure_ascii=False, indent=0)
    rows, same, info = run_search(lst, du, args.workers)
    prev = set()
    if args.prev and os.path.exists(args.prev):
        with open(args.prev, encoding="utf-8") as f:
            prev = set(json.load(f))
    for r in rows:
        r["new"] = bool(prev) and r["id"] not in prev
    write_tables(args.outdir, rows, same, [("前回から新規", lambda r: "新規" if r["new"] else "")])
    matched = {r["id"] for r in rows}
    info.update({"new_rows": sum(r["new"] for r in rows), "gone_prev_ids": sorted(prev - matched) if prev else []})
    with open(os.path.join(args.outdir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in info.items() if k not in ("gone_prev_ids", "broad_artists")},
                     ensure_ascii=False))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("daily", help="毎日の自動実行")
    d.add_argument("--dir", default="union")
    d.add_argument("--workers", type=int, default=3)
    d.add_argument("--update-list", choices=["auto", "yes", "no"], default="auto",
                   help="auto: その月にまだ更新していなければ sheyeye の新入荷をリストに足す")
    d.add_argument("--force", action="store_true", help="今日すでに実行済みでも実行する")
    d.add_argument("--no-notify", action="store_true")
    d.add_argument("--cache", default=None, help="(テスト用) 検索結果のキャッシュ")
    d.add_argument("--today", default=None, help="(テスト用) 日付 YYYY-MM-DD")
    s = sub.add_parser("search", help="一度だけ全件検索する")
    s.add_argument("outdir")
    s.add_argument("--cache", default=None)
    s.add_argument("--prev", default=None)
    s.add_argument("--workers", type=int, default=4)
    s.add_argument("--sheyeye-json", default=None, help="取得済みの sheyeye リストを使う")
    args = ap.parse_args()
    return cmd_daily(args) if args.cmd == "daily" else cmd_search(args)


if __name__ == "__main__":
    sys.exit(main())
