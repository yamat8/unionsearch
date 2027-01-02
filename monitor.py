import os, re, json, sys
import requests
from bs4 import BeautifulSoup

BASE = "https://diskunion.net"
# GeneralFormats: 1=CD 2=レコード 3=映像 4=書籍 5=その他
# stock_condition: 9=中古在庫あり
# key: (表示名, 一覧URL, 絞り込み条件, 追加キーワード, 発売年の上限)
# 追加キーワードを複数並べると、それぞれで検索して合わせる（どれかに当たれば対象）。
# 発売年の上限を入れると、それより後に発売された盤は通知しない（発売日の表記がない盤は通知する）。
CATEGORIES = {
    "reggae": ("REGGAE", f"{BASE}/used/reggae/new_release", {
        "base_search[formats][GeneralFormats][]": ["2", "5"],
        "base_search[stock_condition][]": ["9"],
    }, ["original"], None),
    "noise_avant": ("NOISE/AVANT", f"{BASE}/used/noise_avant/new_release", {
        "base_search[formats][GeneralFormats][]": ["2", "4", "5"],
        "base_search[stock_condition][]": ["9"],
    }, ["original"], None),
    # diskunion にはワールド単独の分類がなく、ラテン・ブラジル・ワールドの部門にまとまっている。
    # 「オリジナル」か「original」の表記がある盤のうち、1998年までの発売か発売日の表記がないもの
    "world": ("WORLD", f"{BASE}/used/latin_brazil_world/new_release", {
        "base_search[formats][GeneralFormats][]": ["2", "5"],
        "base_search[stock_condition][]": ["9"],
    }, ["original", "オリジナル"], 1998),
}
# 3 = 中古新着順, 60件表示
PARAMS = {"base_search[orderby]": "3", "base_search[disp_number]": "60"}
SEEN_LIMIT = 1000
NTFY_TOPIC = os.environ.get("NTFY_TOPIC")

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/123.0 Safari/537.36")
}


def fetch(url, filters):
    r = requests.get(url, params={**PARAMS, **filters}, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.text


def text(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


DATE_RE = re.compile(r"(?:発売日\s*[:：]?\s*)?(\d{4})\s*年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?)?(?:頃|発売)?")


def release_year(li):
    """商品情報欄の発売日（「1978年」「2026年11月27日」など、/ で区切られた一欄）の年。無ければ空。"""
    for part in re.split(r"[/\n]", li.get_text("\n", strip=True)):
        m = DATE_RE.fullmatch(part.strip())
        if m:
            return m.group(1)
    return ""


def parse(html):
    """ページ上の順番どおりに中古在庫のリストを返す。"""
    soup = BeautifulSoup(html, "html.parser")
    items = []
    for li in soup.select("li.used-wide-product-item"):
        link = li.select_one(".product-name a[href]")
        if not link:
            continue
        href = link["href"]
        # 中古在庫ごとの固有ID（カート投入URL末尾）。無ければ商品コードで代用
        cart = li.select_one('[data-url*="/ajax/cart/up/"]')
        m = cart and re.search(r"/ajax/cart/up/(\d+)", cart["data-url"])
        sid = m.group(1) if m else "p" + href.rstrip("/").split("/")[-1]
        price = li.select_one(".price")
        price = re.search(r"¥\s*([\d,]+)", text(price)) if price else None
        items.append({
            "id": sid,
            "title": text(link),
            "artist": text(li.select_one(".product-artist")),
            "format": text(li.select_one(".product-type .txt")),
            "rank": text(li.select_one(".product-conditoin-rank span")),
            "price": price.group(1) if price else "",
            "year": release_year(li),
            "url": BASE + href if href.startswith("/") else href,
        })
    m = re.search(r"検索結果\(\s*<span>\s*([\d,]+)", html)
    count = int(m.group(1).replace(",", "")) if m else None
    return count, items


def state_file(key):
    return f"state_{key}.json"


def load_state(key):
    if os.path.exists(state_file(key)):
        with open(state_file(key), encoding="utf-8") as f:
            return json.load(f)
    return None


def save_state(key, count, seen, feeds):
    with open(state_file(key), "w", encoding="utf-8") as f:
        json.dump({"count": count, "feeds": feeds, "seen": seen[:SEEN_LIMIT]},
                  f, ensure_ascii=False, indent=2)


def fmt(it):
    who = f"{it['artist']} / " if it["artist"] else ""
    extra = " ".join(x for x in [
        it["format"], it.get("year") and f"{it['year']}年",
        it["rank"] and f"盤質{it['rank']}",
        it["price"] and f"¥{it['price']}"] if x)
    return f"・{who}{it['title']}  [{extra}]"


def notify(label, list_url, new_items):
    lines = [fmt(it) for it in new_items[:10]]
    if len(new_items) > 10:
        lines.append(f"…他 {len(new_items) - 10} 件")
    body = "\n".join(lines)
    click = new_items[0]["url"] if len(new_items) == 1 else list_url
    if not NTFY_TOPIC:
        print("NTFY_TOPIC undefined; skip notify:\n" + body)
        return
    requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=body.encode("utf-8"),
        headers={"Title": f"diskunion {label} new arrival ({len(new_items)})",
                 "Tags": "cd,bell", "Click": click},
        timeout=30,
    ).raise_for_status()


def too_new(it, max_year):
    return bool(max_year and it["year"] and int(it["year"]) > max_year)


def check(key, label, list_url, filters, keywords, max_year):
    prev = load_state(key)
    seen = prev.get("seen", []) if prev else []
    seen_set = set(seen)
    # 以前の state には feeds がない。そのときは最初のキーワードだけで見ていたとみなす
    done = set(prev.get("feeds", keywords[:1])) if prev else set()
    ids, new_items, counts = [], [], {}
    for kw in keywords:
        f = {**filters, "base_search[additional_keyword]": kw}
        count, items = parse(fetch(list_url, f))
        counts[kw] = count
        if not items and count != 0:
            raise RuntimeError(f"{key}: no items parsed for {kw!r}; check page structure.")
        page_ids = [it["id"] for it in items]
        ids += [i for i in page_ids if i not in ids]
        if kw not in done:
            # 初めて見るキーワードは、いま並んでいる分を記録するだけで通知しない
            n_old = sum(too_new(it, max_year) for it in items)
            print(f"[{key}] first run for {kw!r}; recorded {len(items)} items (total {count}, "
                  f"no year {sum(not it['year'] for it in items)}, after {max_year} {n_old}).")
            for it in items:
                print(("  x " if too_new(it, max_year) else "    ") + fmt(it)[1:])
            continue
        # 一覧末尾に押し出されて入ってきた既知でない古い在庫は無視するため、
        # 既知の在庫のうち最も下にあるものより上にある未知の在庫だけを新着とみなす
        last_known = max((i for i, s in enumerate(page_ids) if s in seen_set), default=len(page_ids))
        new_items += [it for it in items[:last_known]
                      if it["id"] not in seen_set and it["id"] not in {x["id"] for x in new_items}]
    total = counts[keywords[0]] if len(keywords) == 1 else counts
    save_state(key, total, ids + [s for s in seen if s not in set(ids)],
               sorted(done | set(keywords)))
    skipped = [it for it in new_items if too_new(it, max_year)]
    new_items = [it for it in new_items if not too_new(it, max_year)]
    if skipped:
        print(f"[{key}] skipped {len(skipped)} released after {max_year}:\n" + "\n".join(map(fmt, skipped)))
    if new_items:
        f = {**filters, "base_search[additional_keyword]": keywords[0]}
        page = requests.Request("GET", list_url, params={**PARAMS, **f}).prepare().url
        notify(label, page, new_items)
        print(f"[{key}] notified {len(new_items)}:\n" + "\n".join(map(fmt, new_items)))
    else:
        print(f"[{key}] no new items (total {prev.get('count') if prev else None} -> {total}).")


def main():
    failed = False
    for key, (label, url, filters, keywords, max_year) in CATEGORIES.items():
        try:
            check(key, label, url, filters, keywords, max_year)
        except Exception as e:
            print(f"[{key}] ERROR: {e}")
            failed = True
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
