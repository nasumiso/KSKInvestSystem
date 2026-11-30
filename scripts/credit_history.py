"""銘柄ごとの信用残の推移 (issue #612)。

kabutan の信用残推移 (日次: 2026-09-25 からの買残・売残の株数と金額、週次: 株数) を、
取ったままの値 (分割未調整) で code_rank_data/credit_kabutan/{code_s}.json に一度だけ残す。
2026-11-20 以降の日次は、JPX の全銘柄の保存分 (code_rank_data/credit_by_issue/、#613) が正本。
分割の換算と買い方の評価損益率は、読み出すときに計算する (保存した値は書き換えない)。

使い方 (scripts/ から):
  python credit_history.py show 285A [週数]     週ごとの表を出す
  python credit_history.py backfill [CODE ...]  kabutan の過去分を取る (省くとポートフォリオの未取得の銘柄)
"""

import argparse
import glob
import gzip
import json
import os
import re
import sys
import time
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

import requests

import ks_util
from ks_util import log_print, log_warning

KABUTAN_DIR = os.path.join("code_rank_data", "credit_kabutan")
JPX_DIR = os.path.join("code_rank_data", "credit_by_issue")  # shintakane.CREDIT_BY_ISSUE_DIR と同じ
KABUTAN_URL = "https://kabutan.jp/stock/kabuka?code=%s&margin_balances=1&ashi=%s&page=%d"
DAILY_COLUMNS = ["date", "close", "change_pct", "sell_shares", "sell_amount",
                 "buy_shares", "buy_amount", "ratio"]
WEEKLY_COLUMNS = ["date", "close", "change_pct", "vwap", "volume",
                  "sell_shares", "buy_shares", "ratio"]
WEEKLY_DAYS = 730  # 週次は2年分まで取る
MAX_PAGES = 20  # ページ送りが止まらないときの安全弁
FETCH_INTERVAL_SEC = 0.5
FETCH_RETRY = 3
BATCH_LIMIT = 50  # 日次バッチで1回に取る銘柄数の上限
WEEKDAYS_JA = "月火水木金土日"

_TABLE_RE = re.compile(r'<table class="stock_kabuka_dwm">(.*?)</table>', re.S)
_ROW_RE = re.compile(r'<tr>\s*<th scope="row"><time datetime="(\d{4}-\d{2}-\d{2})">.*?</th>(.*?)</tr>', re.S)
_TD_RE = re.compile(r"<td>(.*?)</td>", re.S)


# ===========================================
# kabutan の取得と保存

def parse_margin_table(html: str) -> List[list]:
    """kabutan の信用残推移ページから、表の行を [日付, 数値...] のリストで返す。

    見出しに「買い残」がある表だけを読む (同じ形の株価の表や、ページ上部の現在値の行を拾わない)。
    「－」など数値でないセルは None。表が無いページ (最後のページの先) は空リスト。
    """
    for table in _TABLE_RE.findall(html or ""):
        head = table.split("</thead>", 1)[0]
        if "買い残" not in head:
            continue
        rows = []
        for day, cells in _ROW_RE.findall(table):
            values = [re.sub(r"<[^>]+>", "", c).strip().replace(",", "") for c in _TD_RE.findall(cells)]
            rows.append([day] + [_num(v) for v in values])
        return rows
    return []


def _num(s: str) -> Optional[float]:
    try:
        v = float(s)
    except ValueError:
        return None
    return v if "." in s else int(v)


def _get(url: str) -> str:
    """kabutan のページを取る。何度か失敗したら例外 (その銘柄は次の実行に回す)。

    ks_util.http_get_html は成功したページを必ずファイルに書くので使わない。
    """
    for count in range(FETCH_RETRY):
        try:
            res = requests.get(url, headers={"User-Agent": ks_util.USER_AGENT_CHROME}, timeout=10)
            if res.status_code == 200:
                return res.text
            err = f"HTTP {res.status_code}"
        except requests.RequestException as e:
            err = repr(e)
        time.sleep(count + 1)
    raise RuntimeError(f"取得失敗 ({err}): {url}")


def _fetch_pages(code_s: str, ashi: str, oldest: Optional[str] = None) -> List[list]:
    """1ページ目から、表の行が無くなるか、oldest より古い行が出るまで取る。"""
    rows: List[list] = []
    for page in range(1, MAX_PAGES + 1):
        page_rows = parse_margin_table(_get(KABUTAN_URL % (code_s, ashi, page)))
        time.sleep(FETCH_INTERVAL_SEC)
        if not page_rows:
            break
        rows.extend(page_rows)
        if oldest and page_rows[-1][0] < oldest:
            break
    return rows


def fetch_kabutan(code_s: str, today: Optional[date] = None) -> Dict[str, Any]:
    """kabutan の日次と週次の信用残を、表のまま (分割未調整) 返す。"""
    today = today or date.today()
    return {
        "code_s": code_s,
        "fetched": today.isoformat(),  # kabutan の終値・売買高は、この日の時点で分割調整されている
        "daily": {"columns": DAILY_COLUMNS, "rows": _fetch_pages(code_s, "day")},
        "weekly": {"columns": WEEKLY_COLUMNS,
                   "rows": _fetch_pages(code_s, "wek", (today - timedelta(days=WEEKLY_DAYS)).isoformat())},
    }


def kabutan_path(code_s: str) -> str:
    return os.path.join(ks_util.DATA_DIR, KABUTAN_DIR, f"{code_s}.json")


def backfill(codes: Optional[List[str]] = None, limit: Optional[int] = None) -> int:
    """kabutan の過去分が無い銘柄について取って保存し、保存した銘柄数を返す。

    codes を省くとポートフォリオの全銘柄 (除外を除く)。書くのは一度だけで、ファイルがあれば取りに行かない。
    日次・週次とも全ページ取れたときだけ書く。失敗した銘柄は log_warning で残して次の実行に回す。
    """
    if codes is None:
        import portfolio_shelve as ps
        codes = [r["code_s"] for r in ps.list_records(include_excluded=False)]
    todo = [c for c in codes if not os.path.exists(kabutan_path(c))]
    if limit is not None:
        todo = todo[:limit]
    if not todo:
        return 0
    log_print(f"----> 信用残の過去分 (kabutan) を取得: {len(todo)}銘柄")
    saved = 0
    for code_s in todo:
        try:
            data = fetch_kabutan(code_s)
        except Exception as e:  # noqa: BLE001 - 1銘柄の失敗で全体を止めない
            log_warning(f"[credit_history] {code_s} の取得失敗のためスキップ: {e}")
            continue
        path = kabutan_path(code_s)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
        saved += 1
        ks_util.log_debug(f"[credit_history] {code_s} 日次{len(data['daily']['rows'])}行 "
                          f"週次{len(data['weekly']['rows'])}行")
    log_print(f"<---- 信用残の過去分 (kabutan) {saved}/{len(todo)}銘柄を保存")
    return saved


# ===========================================
# 読み出し (分割の換算と評価損益率)

def load_kabutan(code_s: str) -> Optional[Dict[str, Any]]:
    path = kabutan_path(code_s)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_jpx_daily(code_s: str) -> Dict[str, list]:
    """JPX 日次の保存分 (#613) から、その銘柄の {日付: [買残株数, 買残金額, 売残株数, 売残金額]} を返す。"""
    out = {}
    for path in sorted(glob.glob(os.path.join(ks_util.DATA_DIR, JPX_DIR, "*.json.gz"))):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            payload = json.load(f)
        values = payload["issues"].get(code_s)
        if values and values[0] is not None:
            out[payload["date"]] = values
    return out


def weekly_rows(kabutan: Dict[str, Any], jpx_daily: Dict[str, list], closes: Dict[str, float],
                splits: List[Tuple[str, float]]) -> List[Dict[str, Any]]:
    """週ごとの信用残を古い順に返す。株数は分割を換算した値 (いまの株数の基準)。

    1. 日ごとの値: その日の JPX 日次があればそれ、無ければ kabutan 日次
    2. 週 (ISO 週) ごとに、その週で最後の日次の値。日次が無い週は kabutan 週次 (株数だけ)
    3. 株数に、その日より後の分割の比率を掛ける (分割日の当日の行は分割後の株数。キオクシア 2026-09-29 で確認)
    4. 評価損益率 = 買残株数 × 終値 ÷ 買残金額 − 1 (終値は分割調整済み・配当調整なし)。金額か終値が無ければ None
    """
    def by_name(table):
        cols = table["columns"]
        return {r[0]: dict(zip(cols, r)) for r in table["rows"]}

    daily = by_name(kabutan["daily"]) if kabutan else {}
    for day, (buy_s, buy_a, sell_s, sell_a) in jpx_daily.items():
        daily[day] = {"buy_shares": buy_s, "buy_amount": buy_a, "sell_shares": sell_s, "sell_amount": sell_a}
    weekly = by_name(kabutan["weekly"]) if kabutan else {}

    weeks: Dict[tuple, Dict[str, Any]] = {}
    for source in (weekly, daily):  # 日次を後に入れて、同じ週は日次を優先する
        for day in sorted(source):
            weeks[date.fromisoformat(day).isocalendar()[:2]] = {"date": day, **source[day]}

    rows, prev_buy = [], None
    for v in sorted(weeks.values(), key=lambda x: x["date"]):
        day = v["date"]
        factor = 1.0
        for split_day, ratio in splits:
            if day < split_day:
                factor *= ratio
        buy = v.get("buy_shares")
        sell = v.get("sell_shares")
        buy = buy * factor if buy is not None else None
        sell = sell * factor if sell is not None else None
        amount = v.get("buy_amount")
        close = closes.get(day)
        rows.append({
            "date": day,
            "close": close,
            "buy_shares": buy,
            "buy_diff": buy - prev_buy if buy is not None and prev_buy is not None else None,
            "avg_cost": amount / buy if amount and buy else None,
            "eval_rate": buy * close / amount - 1 if amount and buy and close else None,
            "sell_shares": sell,
            "ratio": buy / sell if buy is not None and sell else None,
        })
        prev_buy = buy
    return rows


def chart_rows(code_s: str, closes: Dict[str, float], splits: List[Tuple[str, float]],
               fallback_closes: Optional[Dict[str, float]] = None) -> List[Dict[str, Any]]:
    """チャート一覧の週足 (#585) 用に、週ごとの信用残を古い順に返す。無ければ空。

    評価損益率は信用残と同じ日の終値でしか計算しない。終値 ({日付: 今の分割の基準の終値}) は
    kabutan 日次 > closes (日足) > fallback_closes (週足の終値を金曜に当てたもの) の順に使う。
    買残金額と基準をそろえるため、配当で調整していない kabutan を先にする (yfinance の
    キャッシュは配当も調整している)。kabutan の終値は取った日 (fetched) の時点で
    分割調整済みなので、それより後の分割だけ比率で割って今の基準に直す。
    """
    kabutan = load_kabutan(code_s)
    jpx_daily = load_jpx_daily(code_s)
    if not kabutan and not jpx_daily:
        return []
    merged: Dict[str, float] = dict(fallback_closes or {})
    merged.update(closes)
    if kabutan:
        later = 1.0
        for day, ratio in splits:
            if day > kabutan.get("fetched", ""):
                later *= ratio
        cols = kabutan["daily"]["columns"]
        i_close = cols.index("close")
        for row in kabutan["daily"]["rows"]:
            if row[i_close]:
                merged[row[0]] = row[i_close] / later
    return weekly_rows(kabutan, jpx_daily, merged, splits)


# ===========================================
# コマンド

def _fmt(v, f):
    return "—" if v is None else f(v)


def show(code_s: str, weeks: int = 26) -> int:
    kabutan = load_kabutan(code_s)
    if kabutan is None:
        log_warning(f"{code_s} の kabutan の過去分がありません。先に `python credit_history.py backfill {code_s}`")
        return 1
    import equity_history  # 配当で調整しない終値と分割を yfinance から取る (同じ取り方)

    today = date.today()
    prices = equity_history.fetch_closes([code_s], (today - timedelta(days=WEEKLY_DAYS)).isoformat(),
                                         today.isoformat())
    splits = prices["splits"].get(code_s, [])
    rows = weekly_rows(kabutan, load_jpx_daily(code_s), prices["closes"].get(code_s, {}), splits)[-weeks:]
    log_print(f"{code_s} 信用残の推移 (週ごと。株数は分割を換算済み"
              + (f"、分割: {', '.join(f'{d} 1→{r:g}' for d, r in splits)}" if splits else "") + ")")
    log_print(f"{'日付':<12} {'終値':>8} {'買残(万株)':>10} {'前週比':>8} {'平均建値':>9} "
              f"{'評価損益率':>8} {'売残(万株)':>10} {'倍率':>7}")
    for r in rows:
        day = date.fromisoformat(r["date"])
        log_print(
            f"{r['date']}({WEEKDAYS_JA[day.weekday()]})"
            f" {_fmt(r['close'], lambda x: f'{x:,.0f}'):>8}"
            f" {_fmt(r['buy_shares'], lambda x: f'{x / 1e4:,.1f}'):>12}"
            f" {_fmt(r['buy_diff'], lambda x: f'{x / 1e4:+,.1f}'):>10}"
            f" {_fmt(r['avg_cost'], lambda x: f'{x:,.0f}'):>11}"
            f" {_fmt(r['eval_rate'], lambda x: f'{x * 100:+.1f}%'):>12}"
            f" {_fmt(r['sell_shares'], lambda x: f'{x / 1e4:,.1f}'):>12}"
            f" {_fmt(r['ratio'], lambda x: f'{x:.2f}'):>7}"
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="銘柄ごとの信用残の推移 (issue #612)")
    sub = parser.add_subparsers(dest="command", required=True)
    p_show = sub.add_parser("show", help="週ごとの表を出す")
    p_show.add_argument("code")
    p_show.add_argument("weeks", nargs="?", type=int, default=26)
    p_back = sub.add_parser("backfill", help="kabutan の過去分を取る (省くとポートフォリオの未取得の銘柄)")
    p_back.add_argument("codes", nargs="*")
    args = parser.parse_args()
    if args.command == "show":
        return show(args.code, args.weeks)
    backfill(args.codes or None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
