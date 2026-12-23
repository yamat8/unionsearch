"""sheyeye のリストをヤフオク (Yahoo!オークション) の「レコード」カテゴリで検索する。

diskunion 検索 (sheyeye_union_search.py) と同じリストを使い、結果は別のフォルダに書く。
ヤフオクへの負荷を抑えるため、1回の実行ではアーティストを一部 (既定200組) だけ、
1回ずつ間隔をあけて検索し、何回かの実行でリスト全体を一周する
(しばらく確認していないアーティストから順に選ぶ)。

毎日の自動実行 (GitHub Actions から):
    python sheyeye_yahuoku_search.py daily --dir union_yahuoku --list union/sheyeye_list.json

    union_yahuoku/state.json        確認した日時、見つけた出品、新着の履歴
    union_yahuoku/latest.md         新着の履歴 (GitHub 上でそのまま読める)
    union_yahuoku/matches.md        いま出品中の一致 (リストのタイトルが入っている出品)
    union_yahuoku/matches.csv       同上 (CSV)
    union_yahuoku/same_artist.md    同じアーティストの別タイトル (初めて見つかった日の新しい順)
    union_yahuoku/same_artist.csv   同上 (CSV)
    union_yahuoku/summary.json      件数など

    新しく見つかった一致があれば ntfy (環境変数 NTFY_TOPIC) に「sheyeye×ヤフオク」として通知する。
    なければ「sheyeye×ヤフオク 検索完了」を送る。V.A. のタイトルは対象外。

検索は robots.txt で禁止されていない、キーワードだけの検索ページ
(/search/search/<キーワード>/<カテゴリ>) を使う。並び順・件数などの条件は付けない。
"""
import argparse
import csv
import datetime
import difflib
import json
import os
import re
import sys
import time
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

from sheyeye_union_search import (TITLE_STOP, _components, core_artist, is_cjk, is_va, load_list, md_cell,
                                  norm, ntfy, query_text, repo_url, self_titled, split_artist,
                                  strip_brackets, tight, title_variants, yen)

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
YA = "https://auctions.yahoo.co.jp"
RECORD_CAT = 22260          # 音楽 > レコード
PAGE_SIZE = 50              # 検索結果1ページの件数 (ページ送りはしない)
MAX_TITLES_BROAD = 3        # 出品が多すぎるアーティストで「名前+タイトル」検索するタイトル数
JST = ZoneInfo("Asia/Tokyo")
CONDITION = {"NEW": "未使用", "USED10": "未使用に近い", "USED20": "目立った傷や汚れなし",
             "USED40": "やや傷や汚れあり", "USED60": "傷や汚れあり", "USED80": "全体的に状態が悪い",
             "USED": "中古"}

session = requests.Session()
session.headers.update({
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
})


class Blocked(Exception):
    """ヤフオクへの問い合わせが続けて失敗した (止めて、次回に回す)"""


# ---------------------------------------------------------------- 取得
class YA_Search:
    def __init__(self, interval, budget):
        self.interval = interval
        self.budget = budget
        self.n_net = 0
        self.failed = 0
        self.fail_streak = 0
        self.outside = 0      # レコード以外のカテゴリの結果 (カテゴリ指定が効いているかの目安)
        self.cat = RECORD_CAT  # 検索 URL のカテゴリ。使えなければ 0 (すべて) にしてレコードだけ拾う
        self.last = 0.0

    def left(self):
        return self.budget - self.n_net

    def _get(self, kw):
        for attempt in range(3):
            url = f"{YA}/search/search/{quote(kw, safe='')}/{self.cat}"
            wait = self.interval - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            try:
                r = session.get(url, timeout=40)
                if r.status_code == 404 and self.cat != 0:
                    print(f"  category URL not found; searching all categories from now on", flush=True)
                    self.cat = 0
                    continue
                if r.status_code in (403, 429, 500, 502, 503, 504):
                    raise requests.HTTPError(f"HTTP {r.status_code}")
                r.raise_for_status()
                self.fail_streak = 0
                return r.text
            except Exception as e:  # noqa: BLE001
                print(f"  retry {attempt + 1}: {kw!r}: {e}", flush=True)
                time.sleep(20 * (attempt + 1))
        self.failed += 1
        self.fail_streak += 1
        if self.fail_streak >= 5:
            raise Blocked(f"{self.fail_streak} queries failed in a row")
        return None

    def search(self, kw):
        """(件数, レコードカテゴリの出品) を返す。失敗したら None。"""
        self.n_net += 1
        html = self._get(kw)
        if html is None:
            return None
        return self.parse(html)

    def parse(self, html):
        soup = BeautifulSoup(html, "html.parser")
        tag = soup.find("script", id="__NEXT_DATA__")
        if not tag or not tag.string:
            raise ValueError("no __NEXT_DATA__ in page")
        data = json.loads(tag.string)
        listing = data["props"]["pageProps"]["initialState"]["search"]["items"]["listing"]
        count = listing.get("totalResultsAvailable") or 0
        out = []
        for it in listing.get("items") or []:
            path = it.get("categoryPath") or []
            if not any(c.get("id") == RECORD_CAT for c in path):
                self.outside += 1
                continue
            out.append(item_record(it))
        return count, out


def item_record(it):
    aid = str(it["auctionId"])
    flea = bool(it.get("isFleamarketItem"))
    seller = it.get("seller") or {}
    kind = "フリマ" if flea else ("ストア" if seller.get("isStore") else "個人")
    url = (f"https://paypayfleamarket.yahoo.co.jp/item/{aid}" if flea else f"{YA}/jp/auction/{aid}")
    cats = [c.get("name", "") for c in (it.get("categoryPath") or [])]
    return {
        "id": aid, "title": re.sub(r"\s+", " ", it.get("title") or "").strip(),
        "price": it.get("price"), "buy": it.get("buyNowPrice") or None,
        "fixed": bool(it.get("isFixedPrice")), "bids": it.get("bidCount") or 0,
        "end": it.get("endTime") or "", "cond": CONDITION.get(it.get("itemCondition"), it.get("itemCondition") or ""),
        "seller": kind,
        "cat": " > ".join(cats[2:]) if len(cats) > 2 else "", "url": url,
    }


# ---------------------------------------------------------------- 照合
def artist_in(a, title):
    """出品タイトルにリストのアーティスト名が入っているか。"""
    nt, tt = norm(title), tight(title)
    for c in _components(a):
        tc = c.replace(" ", "")
        if any(is_cjk(ch) for ch in c):
            if len(tc) >= 2 and tc in tt:
                return True
            continue
        if len(c) >= 3 and re.search(r"(^| )" + re.escape(c) + r"( |$)", nt):
            return True
        if len(tc) >= 6 and tc in tt:
            return True
    return False


def _contains(v, nt, tt):
    tv = v.replace(" ", "")
    if not tv:
        return False
    cjk = any(is_cjk(ch) for ch in tv)
    if cjk:
        return len(tv) >= 2 and tv in tt
    if len(v.split()) == 1 and len(tv) < 6:
        # 短い1語のタイトルは単語として入っているときだけ
        return bool(re.search(r"(^| )" + re.escape(v) + r"( |$)", nt))
    return tv in tt


def title_judge(item, title):
    """一致度: '確実' / '要確認' / None (出品タイトルにアーティスト名が入っている前提)"""
    if self_titled(item):
        return None   # セルフタイトル作品はアーティスト名だけで当たってしまう
    nt, tt = norm(title), tight(title)
    sfull, sparts = title_variants(item["title"])
    if any(_contains(v, nt, tt) for v in sfull):
        return "確実"
    for v in sparts:
        tv = v.replace(" ", "")
        if len(tv) >= (4 if any(is_cjk(ch) for ch in tv) else 8) and _contains(v, nt, tt):
            return "要確認"
    # 主要な単語がほぼすべて入っている (綴りの小さな違いは許す)
    sig = [w for w in norm(strip_brackets(item["title"])).split() if w not in TITLE_STOP and len(w) >= 3]
    words = set(nt.split())
    if not sig or not words:
        return None

    def near(w):
        return w in words or any(len(x) >= 4 and difflib.SequenceMatcher(None, w, x).ratio() >= 0.85
                                 for x in words)
    hit = sum(near(w) for w in sig)
    if len(sig) == 1:
        return "要確認" if len(sig[0]) >= 6 and hit == 1 else None
    if hit == len(sig) or (len(sig) >= 3 and hit >= len(sig) - 1):
        return "要確認"
    return None


# ---------------------------------------------------------------- 検索
def search_artist(ya, a, titles):
    """1組のアーティストを検索して (一致 [(conf, list_title, item)], 同アーティスト [item], 情報) を返す。"""
    q = query_text(a)
    if len(q) < 2:
        return [], [], {"q": q, "count": 0, "skipped": True}
    res = ya.search(q)
    used = q
    if res is not None and res[0] == 0:
        comps = split_artist(a)
        q2 = query_text(comps[0]) if len(comps) > 1 else query_text(core_artist(a))
        if len(q2) >= 4 and q2 != q:
            res2 = ya.search(q2)
            if res2 is not None:
                res, used = res2, q2
    if res is None:
        return None
    count, items = res
    broad = count > PAGE_SIZE
    if broad:
        # 出品が多すぎる名前 (短い名前・有名な名前): 「名前 + タイトル」で探し直す
        core = query_text(core_artist(a))
        items = []
        for t in [t for t in titles if not self_titled(t)][:MAX_TITLES_BROAD]:
            qt = query_text(strip_brackets(t["title"])) or query_text(t["title"])
            if not qt or ya.left() <= 0:
                continue
            r = ya.search(f"{core} {qt}")
            if r is not None:
                items += r[1]
    matches, same, seen = [], [], set()
    for it in items:
        if it["id"] in seen or not artist_in(a, it["title"]):
            continue
        seen.add(it["id"])
        best = None
        for t in titles:
            conf = title_judge(t, it["title"])
            if conf == "確実":
                best = (conf, t)
                break
            if conf and not best:
                best = (conf, t)
        if best:
            matches.append((best[0], best[1], it))
        elif not broad:
            same.append(it)
    return matches, same, {"q": used, "count": count, "broad": broad}


# ---------------------------------------------------------------- 書き出し
def now_jst():
    return datetime.datetime.now(JST)


def end_dt(s):
    try:
        return datetime.datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def end_label(s):
    d = end_dt(s)
    return d.astimezone(JST).strftime("%m/%d %H:%M") if d else "—"


def price_label(v):
    if v.get("fixed"):
        return f"{yen(v.get('price'))}（定額）"
    s = f"{yen(v.get('price'))}（入札{v.get('bids', 0)}）"
    if v.get("buy"):
        s += f" 即決{yen(v['buy'])}"
    return s


def seller_label(v):
    return v.get("seller", "")


def active(v, now):
    d = end_dt(v.get("end"))
    return not v.get("gone") and (d is None or d > now)


MATCH_HEAD = ["初出", "確度", "リストのアーティスト", "リストのタイトル", "sheyeye URL", "ヤフオクの出品タイトル",
              "現在価格(円)", "即決(円)", "定額", "入札", "終了", "状態", "出品者", "カテゴリ", "ヤフオク URL",
              "確認日"]


def write_outputs(d, state, today, info):
    now = now_jst()
    items = [v for v in state["items"].values() if active(v, now)]
    items.sort(key=lambda v: (v["first"], v["a"].lower()), reverse=True)
    same = [v for v in state["same"].values() if active(v, now)]
    same.sort(key=lambda v: (v["first"], v["a"].lower()), reverse=True)

    with open(os.path.join(d, "matches.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(MATCH_HEAD)
        for v in items:
            w.writerow([v["first"], v["c"], v["a"], v["t"], f"https://www.sheyeye.com/?pid={v['sp']}", v["title"],
                        v["price"], v.get("buy") or "", "定額" if v.get("fixed") else "", v.get("bids", 0),
                        end_label(v["end"]), v["cond"], seller_label(v), v["cat"], v["url"], v["last"]])
    with open(os.path.join(d, "same_artist.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["初出", "リストのアーティスト", "ヤフオクの出品タイトル", "現在価格(円)", "即決(円)", "定額", "入札",
                    "終了", "状態", "出品者", "カテゴリ", "ヤフオク URL", "確認日"])
        for v in same:
            w.writerow([v["first"], v["a"], v["title"], v["price"], v.get("buy") or "",
                        "定額" if v.get("fixed") else "", v.get("bids", 0), end_label(v["end"]), v["cond"],
                        seller_label(v), v["cat"], v["url"], v["last"]])

    n_art, n_done = info["artists_total"], info["artists_checked_ever"]
    cycle = (f"リストの {n_art:,}組のうち {n_done:,}組を確認済み" if n_done < n_art
             else f"リストの {n_art:,}組をひととおり確認済み")
    nav = "[新着の履歴](latest.md) ・ [一致の一覧](matches.md) ・ [同じアーティストの別タイトル](same_artist.md) ・ [CSV](matches.csv)"
    note = (f"{today} 時点。ヤフオクの「レコード」カテゴリで、sheyeye リストのアーティスト名を少しずつ検索しています"
            f"（1回 {info['batch']}組、毎日13時・21時ごろ。{cycle}）。価格・入札数はそのアーティストを最後に確認したときのものです。")

    lines = [f"# sheyeye × ヤフオク いま出品中の一致（{len(items)}点）", "", note, "", nav, "",
             "| 初出 | 確度 | リストの名前 | ヤフオクの出品 | 価格 | 終了 | 状態・出品者 |",
             "|---|---|---|---|---|---|---|"]
    for v in items:
        lines.append(f"| {v['first']} | {v['c']} | **{md_cell(v['a'])}**<br>{md_cell(v['t'])} | "
                     f"[{md_cell(v['title'])}]({v['url']}) | {md_cell(price_label(v))} | {end_label(v['end'])} | "
                     f"{md_cell(v['cond'] or '—')}<br>{md_cell(seller_label(v))} |")
    if not items:
        lines.append("| — | — | まだありません | | | | |")
    with open(os.path.join(d, "matches.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    n_same_new = sum(v["first"] == today for v in same)
    lines = [f"# sheyeye × ヤフオク 同じアーティストの別タイトル（{len(same):,}点）", "",
             note + f" sheyeye リストのアーティストの、リストにないタイトルの出品。初めて見つかった日の新しい順"
             f"（今日の新着 {n_same_new}点）。", "", nav]
    day = None
    for v in same:
        if v["first"] != day:
            day = v["first"]
            cnt = sum(1 for x in same if x["first"] == day)
            lines += ["", f"## {day}（{cnt}点）", ""]
        lines.append(f"- **{md_cell(v['a'])}** — [{md_cell(v['title'])}]({v['url']}) "
                     f"{md_cell(price_label(v))} 終了{end_label(v['end'])} {md_cell(v['cond'] or '')}・"
                     f"{md_cell(seller_label(v))}")
    with open(os.path.join(d, "same_artist.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    hist = state.get("history", [])
    lines = ["# sheyeye × ヤフオク 新着の履歴", "", note, "",
             f"いま出品中の一致 {len(items)}点 → [一覧](matches.md) ・ "
             f"同じアーティストの別タイトル {len(same):,}点（今日の新着 {n_same_new}点）→ [新着順の一覧](same_artist.md)",
             ""]
    if not hist:
        lines.append("まだ新着はありません。")
    day = None
    for e in hist:
        if e["date"] != day:
            day = e["date"]
            lines += ["", f"## {day}", ""]
        chk = "（要確認）" if e["c"] == "要確認" else ""
        lines.append(f"- **{md_cell(e['a'])}** / {md_cell(e['t'])} — [{md_cell(e['title'])}]({e['url']}) "
                     f"{md_cell(price_label(e))} 終了{end_label(e['end'])} {md_cell(seller_label(e))}{chk}")
    with open(os.path.join(d, "latest.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return len(items), len(same), n_same_new


def notify(d, events, info):
    tail = f"今回 {info['checked']}組を検索（{info['artists_checked_ever']:,}/{info['artists_total']:,}組 確認済み）"
    if info.get("stopped"):
        tail += "\n※ ヤフオクへの問い合わせが続けて失敗したため、途中で止めました（残りは次回）"
    if not events:
        lines = [f"新着なし。いま出品中の一致 {info['active']}点", tail]
        if info.get("same_new"):
            lines.insert(1, f"同じアーティストの別タイトル 新着 {info['same_new']}点")
        ntfy("sheyeye×ヤフオク 検索完了", "\n".join(lines), repo_url(f"{d}/latest.md"),
             ["hammer", "white_check_mark"])
        return
    body, more = [], 0
    for e in events:
        chk = "・要確認" if e["c"] == "要確認" else ""
        item = (f"・{e['a']} / {e['t']}\n  {price_label(e)} 終了{end_label(e['end'])}（{e['seller']}{chk}）\n  {e['url']}")
        if len("\n".join(body + [item]).encode("utf-8")) > 3200:
            more += 1
        else:
            body.append(item)
    if more:
        body.append(f"…ほか {more}点（リンク先の履歴を見てください）")
    if info.get("same_new"):
        body.append(f"同じアーティストの別タイトル 新着 {info['same_new']}点")
    body.append(tail)
    click = events[0]["url"] if len(events) == 1 else repo_url(f"{d}/latest.md")
    ntfy(f"sheyeye×ヤフオク 新着 {len(events)}点", "\n".join(body), click, ["hammer", "bell"])


# ---------------------------------------------------------------- 毎日の実行
def cmd_daily(args):
    d = args.dir
    os.makedirs(d, exist_ok=True)
    state_path = os.path.join(d, "state.json")
    state = {"checked": {}, "items": {}, "same": {}, "history": [], "last_run": None}
    if os.path.exists(state_path):
        with open(state_path, encoding="utf-8") as f:
            state.update(json.load(f))
    now = now_jst()
    today = args.today or now.date().isoformat()
    stamp = now.strftime("%Y-%m-%d %H:%M")

    # リストをアーティストごとにまとめる (V.A. は除く)。リストは新しい順なので、その順を保つ
    lst = load_list(args.list)
    by_artist, order = {}, []
    for x in lst:
        if is_va(x["artist"]):
            continue
        a = x["artist"]
        if a not in by_artist:
            by_artist[a] = {}
            order.append(a)
        by_artist[a].setdefault(norm(x["title"]), {**x, "pids": []})["pids"].append(x["pid"])
    checked = state["checked"]
    pos = {a: i for i, a in enumerate(order)}
    todo = sorted(order, key=lambda a: (checked.get(a, ""), pos[a]))[:args.batch]
    print(f"list: {len(lst)} items, {len(order)} artists; this run: {len(todo)} artists", flush=True)

    ya = YA_Search(args.interval, args.budget)
    if args.html_dir:   # (テスト用) 保存したページを使う
        ya = FakeSearch(args.html_dir)
    done, events, stopped = [], [], False
    found_ids, same_ids = set(), set()
    t0 = time.time()
    try:
        for i, a in enumerate(todo, 1):
            if ya.left() <= 0:
                break
            titles = list(by_artist[a].values())
            r = search_artist(ya, a, titles)
            if r is None:
                continue   # 失敗: 確認済みにしない (次回また選ばれる)
            matches, same, _ = r
            done.append(a)
            checked[a] = stamp
            for conf, t, it in matches:
                found_ids.add(it["id"])
                old = state["items"].get(it["id"])
                rec = {**it, "c": conf, "a": a, "t": t["title"], "sp": t["pids"][0],
                       "first": old["first"] if old and not old.get("gone") else today, "last": today}
                if not old or old.get("gone"):
                    events.append({**rec, "date": today})
                state["items"][it["id"]] = rec
            for it in same:
                if it["id"] in state["items"] and not state["items"][it["id"]].get("gone"):
                    continue
                same_ids.add(it["id"])
                old = state["same"].get(it["id"])
                state["same"][it["id"]] = {**it, "a": a,
                                           "first": old["first"] if old and not old.get("gone") else today,
                                           "last": today}
            if i % 25 == 0 or i == len(todo):
                print(f"artist {i}/{len(todo)} net={ya.n_net} failed={ya.failed} {time.time() - t0:.0f}s",
                      flush=True)
    except Blocked as e:
        print(f"STOPPED: {e}", flush=True)
        stopped = True

    # 今回確認したアーティストの出品で、見つからなかったもの (終了・取り消し) を外す
    done_set = set(done)
    for key, ids in (("items", found_ids), ("same", same_ids)):
        for aid, v in state[key].items():
            if v["a"] in done_set and aid not in ids and not v.get("gone"):
                v["gone"] = today
    cutoff = (datetime.date.fromisoformat(today) - datetime.timedelta(days=120)).isoformat()
    for key in ("items", "same"):
        state[key] = {k: v for k, v in state[key].items() if active(v, now) or v["last"] >= cutoff}
    state["checked"] = {a: v for a, v in checked.items() if a in by_artist}
    state["history"] = (events + state.get("history", []))[:300]
    state["last_run"] = stamp

    info = {"date": today, "run": stamp, "batch": args.batch, "checked": len(done),
            "artists_total": len(order), "artists_checked_ever": len(state["checked"]),
            "requests": ya.n_net, "failed": ya.failed, "outside_record_category": ya.outside,
            "search_category": ya.cat,
            "events": len(events), "stopped": stopped}
    n_active, n_same, n_same_new = write_outputs(d, state, today, info)
    info.update({"active": n_active, "same_artist": n_same, "same_new": n_same_new})
    with open(os.path.join(d, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=1)
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    if not args.no_notify:
        notify(d, events, info)
    print(json.dumps(info, ensure_ascii=False))
    for e in events:
        print("EVENT", e["c"], e["a"], "/", e["t"], "=>", e["title"], e["url"])
    return 0


class FakeSearch(YA_Search):
    """(テスト用) キーワード → 保存した HTML。ないキーワードは0件。"""

    def __init__(self, html_dir):
        super().__init__(0, 10 ** 9)
        self.pages = {}
        idx = os.path.join(html_dir, "index.json")
        with open(idx, encoding="utf-8") as f:
            for kw, fn in json.load(f).items():
                with open(os.path.join(html_dir, fn), encoding="utf-8") as g:
                    self.pages[kw] = g.read()

    def search(self, kw):
        self.n_net += 1
        html = self.pages.get(kw)
        if html is None:
            return 0, []
        return self.parse(html)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("daily", help="毎日の自動実行")
    d.add_argument("--dir", default="union_yahuoku")
    d.add_argument("--list", default="union/sheyeye_list.json", help="sheyeye リスト (diskunion 検索と共用)")
    d.add_argument("--batch", type=int, default=200, help="1回に検索するアーティスト数")
    d.add_argument("--interval", type=float, default=5.0, help="問い合わせの間隔 (秒)")
    d.add_argument("--budget", type=int, default=300, help="1回の問い合わせ回数の上限")
    d.add_argument("--no-notify", action="store_true")
    d.add_argument("--today", default=None, help="(テスト用) 日付 YYYY-MM-DD")
    d.add_argument("--html-dir", default=None, help="(テスト用) 保存した検索結果ページを使う")
    args = ap.parse_args()
    return cmd_daily(args)


if __name__ == "__main__":
    sys.exit(main())
