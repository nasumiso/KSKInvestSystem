#!/usr/bin/env python3
"""証券会社の注文照会から逆指値を取り込み、保有・建玉と突き合わせる (issue #626)。

逆指値の注文は Shintakane から見えず、入っているかを証券会社の画面で1銘柄ずつ見ていた。
楽天の注文照会 CSV (stockorder(JP)_YYYYMMDD.csv) を取り込み、玉ごとに
確認済み・不足・未確認に分けて報告する。確認した時点の漏れを見つけて直すための機能で、
「買いと同時に出したか」(発注時の遵守) は測らない (後から補えば100%になるため)。

SBI は CSV が無いので取り込まず、SBI の玉は「未確認」と出す。
価格は損切りライン・戦略の MA の線と並べて見せるだけで、異常の印は付けない。

保存先 ($KS_DATA_DIR/stop_orders/):
    latest.json      直近に取り込んだ注文 (揮発。取り込むたびに上書き)
    last_check.json  直近の突き合わせの結果 (/portfolio-review が読む)
    history.jsonl    突き合わせのたびの要約 (1スナップショット1行、効いたかを後で言うため)
    raw/             取り込んだ原本 CSV

    python stop_orders.py check [--import] [--json]
"""

import argparse
import csv
import datetime
import glob
import json
import math
import os
import re
import shutil
import sys
from typing import Any, Dict, Iterable, List, Optional, Tuple

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import ks_util  # noqa: E402
from ks_util import log_print, log_warning  # noqa: E402

STOP_ORDERS_DIR = os.path.join(ks_util.DATA_DIR, "stop_orders")
ORDER_CSV_GLOB = "stockorder(JP)_*.csv"
# 期限がこの日数以内の逆指値に印を付ける
EXPIRING_DAYS = 7

# 例: 市場価格が3,190円以下なら指値3,180円で執行(期間指定2027/01/14)
#     市場価格が3,190円以下なら成行で執行(期間指定2027/01/14)
_TRIGGER_RE = re.compile(r"([\d,]+(?:\.\d+)?)円以下")
_LIMIT_RE = re.compile(r"指値([\d,]+(?:\.\d+)?)円")
_EXPIRY_RE = re.compile(r"(\d{4})/(\d{1,2})/(\d{1,2})")
# 状況(逆指値) のうち、逆指値が効いている状態。逆指値注文は「待機中」、逆指値付通常注文は「受付」になる
ACTIVE_STOP_STATUSES = ("待機中", "受付")
# 呼値 (TOPIX500 以外の表、#560 の逆指値ダイアログと同じ)。2027-03 の呼値変更で見直す
STOP_TICKS = ((3000, 1), (5000, 5), (30000, 10), (50000, 50), (300000, 100), (500000, 500),
              (3000000, 1000), (5000000, 5000), (30000000, 10000), (50000000, 50000), (float("inf"), 100000))

STATUSES = ("missing", "inactive_only", "short", "covered", "unconfirmed")
STATUS_LABEL = {"missing": "逆指値なし", "inactive_only": "無効・期限切れだけ", "short": "株数不足",
                "covered": "確認済み", "unconfirmed": "未確認"}


def ceil_to_tick(price: float) -> float:
    """呼値に切り上げる (損切りが線より深くならない側)。#560 のダイアログの ceilToTick と同じ。"""
    tick = next(t for upper, t in STOP_TICKS if price <= upper)
    return math.ceil(round(price / tick, 6)) * tick


def suggest_trigger(price: Optional[float], stop_loss_line: Optional[float], ma_value: Optional[float],
                    ma_label: Optional[str]) -> Dict[str, Any]:
    """入れる逆指値の発動値の案: 呼値に切り上げた損切りライン・MA の線のうち、現在値より下で一番高いもの。

    下げたときに最初に当たる線で、「防」の判定と同じ考え方。どの線も現在値以上なら、もう線を割っている
    (値は出さず、保有の点検の扱いに従う)。線が無ければ何も出さない。
    """
    lines = [(ceil_to_tick(v), label) for v, label in ((stop_loss_line, "損切りライン"), (ma_value, ma_label))
             if isinstance(v, (int, float)) and v > 0]
    if not lines or not price:
        return {"suggested_trigger": None, "suggested_from": None, "line_broken": False}
    below = [x for x in lines if x[0] < price]
    if not below:
        return {"suggested_trigger": None, "suggested_from": None, "line_broken": True}
    value, label = max(below)
    return {"suggested_trigger": value, "suggested_from": label, "line_broken": False}


def account_class(account: str) -> str:
    """口座を NISA か課税の2区分にする (楽天の注文と保有 CSV で口座の表記が違うため)。"""
    return "NISA" if "NISA" in (account or "") else "課税"


def _num(s: str) -> Optional[float]:
    try:
        return float((s or "").replace(",", ""))
    except ValueError:
        return None


# ===========================================
# 1. 注文照会 CSV のパース
# ===========================================

def parse_rakuten_orders(rows: List[List[str]]) -> Dict[str, Any]:
    """楽天の注文照会 CSV の行から、売りの逆指値を注文番号ごとにまとめる。

    逆指値条件が入っている行だけを見る (注文方法の名前では絞らない)。同じ注文番号に
    「待機中」と「無効」(繰越の控え) の2行が出るので、待機中 (逆指値付通常注文は受付) が1行でもあれば有効とする。
    Returns: {"orders": [...], "unparsed": [{"order_no", "code_s", "condition"}]}
    """
    header = rows[0]
    col = {name: i for i, name in enumerate(header)}
    for need in ("注文番号", "状況(逆指値)", "銘柄コード・市場", "取引", "売買", "口座", "逆指値条件"):
        if need not in col:
            raise ValueError(f"楽天の注文照会 CSV: 列 {need} がありません")
    qty_col = next((i for name, i in col.items() if name.startswith("注文数量")), None)
    done_col = next((i for name, i in col.items() if name.startswith("約定数量")), None)

    def get(row, name):
        i = col[name]
        return row[i].strip() if i < len(row) else ""

    by_no: Dict[str, Dict[str, Any]] = {}
    unparsed = []
    for row in rows[1:]:
        condition = get(row, "逆指値条件")
        if not condition or condition == "-":
            continue
        code_s = get(row, "銘柄コード・市場").split(" ")[0]
        trade, side = get(row, "取引"), get(row, "売買")
        if trade == "信用返済" and side == "売埋":
            kind = "信用"
        elif trade == "現物" and side == "売付":
            kind = "現物"
        else:
            continue  # 買いの逆指値・売建の返済は保有を守らない
        order_no = get(row, "注文番号")
        trigger = _TRIGGER_RE.search(condition)
        if not trigger:
            if order_no not in {u["order_no"] for u in unparsed}:
                unparsed.append({"order_no": order_no, "code_s": code_s, "condition": condition})
            continue
        order = by_no.get(order_no)
        if order is None:
            limit = _LIMIT_RE.search(condition)
            # 期限は条件の「期間指定」、無ければ注文期限の列 (本日中・今週中の注文はこちらに日付が入る)
            expiry = _EXPIRY_RE.search(condition) or _EXPIRY_RE.search(get(row, "注文期限") if "注文期限" in col else "")
            qty = _num(row[qty_col]) if qty_col is not None and qty_col < len(row) else None
            done = _num(row[done_col]) if done_col is not None and done_col < len(row) else 0
            order = by_no[order_no] = {
                "order_no": order_no, "code_s": code_s, "broker": "楽天",
                "account_class": account_class(get(row, "口座")), "kind": kind,
                "trigger": _num(trigger.group(1)),
                "limit": _num(limit.group(1)) if limit else None,
                "expiry": (datetime.date(*map(int, expiry.groups())).isoformat() if expiry else None),
                "remaining_qty": int((qty or 0) - (done or 0)),
                "active": False, "condition": condition,
            }
        if get(row, "状況(逆指値)") in ACTIVE_STOP_STATUSES:
            order["active"] = True
    orders = sorted(by_no.values(), key=lambda o: (o["code_s"], o["order_no"]))
    return {"orders": orders, "unparsed": unparsed}


def _read_csv_rows(path: str) -> List[List[str]]:
    with open(path, encoding="shift_jis", newline="") as f:
        return list(csv.reader(f))


def import_latest(search_dir: str) -> Optional[Dict[str, Any]]:
    """search_dir の最新の注文照会 CSV を読み、latest.json と raw/ に保存する。無ければ None。"""
    paths = glob.glob(os.path.join(search_dir, ORDER_CSV_GLOB))
    if not paths:
        return None
    path = max(paths, key=os.path.getmtime)
    mtime = datetime.datetime.fromtimestamp(os.path.getmtime(path))
    parsed = parse_rakuten_orders(_read_csv_rows(path))
    snapshot = {"broker": "楽天", "source_file": os.path.basename(path),
                "fetched_at": mtime.isoformat(timespec="seconds"),
                "imported_at": datetime.datetime.now().isoformat(timespec="seconds"), **parsed}
    raw_dir = os.path.join(STOP_ORDERS_DIR, "raw")
    os.makedirs(raw_dir, exist_ok=True)
    raw_path = os.path.join(raw_dir, f"{mtime:%Y%m%d_%H%M%S}_{os.path.basename(path)}")
    # 同じ原本が既にある = Downloads に残った前回の CSV を読み直しただけ (今回は取り直せていない)
    reused = os.path.exists(raw_path)
    shutil.copy2(path, raw_path)
    _write_json(os.path.join(STOP_ORDERS_DIR, "latest.json"), snapshot)
    log_print(f"stop_orders: {snapshot['source_file']} を取り込みました "
              f"(逆指値 {len(parsed['orders'])} 件、読めない条件 {len(parsed['unparsed'])} 件)")
    # reused は latest.json に残さない (次の突き合わせでは意味が変わるため)。呼び出し側の表示用
    return {**snapshot, "reused": reused}


def _write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_json(name: str) -> Optional[Dict[str, Any]]:
    path = os.path.join(STOP_ORDERS_DIR, name)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ===========================================
# 2. 突き合わせに使う保有
# ===========================================

def overlay_holdings(positions: List[Dict[str, Any]],
                     fresh: Dict[Tuple[str, str], List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """position レイヤーのうち、未取込の保有 CSV がある (broker, kind) をその CSV で差し替える。

    差分プレビューは銘柄の合計株数しか比べないので、現引 (信用→現物) のように内訳だけ
    変わった保有は「一致」になり反映されないまま残る。落としたばかりの CSV で判定する。
    fresh: {(broker, kind): [{"code_s", "account", "kind", "qty", "price"}, ...]}
    楽天の信用 CSV は売建を "信用売建" で返すので、kind の差し替えは broker と元の kind で見る。
    """
    def source_kind(kind):
        return "信用" if kind == "信用売建" else kind

    out = [p for p in positions if (p.get("broker"), source_kind(p.get("kind"))) not in fresh]
    for (broker, _kind), rows in fresh.items():
        out.extend({**r, "broker": broker} for r in rows)
    return out


def current_holdings(search_dir: str) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    """突き合わせに使う保有と、証券会社/種別ごとの基準 ("CSV 未取込 <ファイル名>" か取込日時)。"""
    import import_portfolio_csv as ipc
    import portfolio_shelve as ps

    fresh: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    basis: Dict[str, str] = {}
    for s in ps.list_position_sources():
        key = f"{s['broker']}/{s['kind']}"
        basis[key] = max(basis.get(key, ""), (s.get("imported_at") or "")[:16].replace("T", " "))
    for path in ipc.find_unimported_csvs(search_dir):
        rows = ipc.read_csv_rows(path)
        source = ipc.detect_source(rows)
        parsed = ipc.select_parser(source, rows)(rows)
        fresh[source] = list(ipc._aggregate_by_account_kind_code(parsed).values())
        basis[f"{source[0]}/{source[1]}"] = f"未反映の CSV {os.path.basename(path)}"
    return overlay_holdings(ps.list_positions(), fresh), basis


# ===========================================
# 3. 突き合わせ
# ===========================================

def _target(kind: str, strategy: Optional[str], rules: Dict[str, Any]) -> str:
    """玉が逆指値の対象か: "target" / "excluded" (損切り幅も MA も無い戦略) / "strategy_unknown"。"""
    if kind == "信用":
        return "target"
    rule = rules.get(strategy or "")
    if not isinstance(rule, dict):
        return "strategy_unknown"
    return "target" if rule.get("stop_loss_pct") or rule.get("ma_kind") else "excluded"


def build_coverage(holdings: List[Dict[str, Any]], strategies: Dict[Tuple[str, str], Optional[str]],
                   trade_ideas: List[Dict[str, Any]], snapshot: Optional[Dict[str, Any]],
                   lines: Dict[Tuple[str, str], Dict[str, Any]], today: str) -> Dict[str, Any]:
    """玉ごとに逆指値が入っているかを判定する (DB を読まない)。

    Args:
        holdings: 保有 (overlay_holdings の戻り値)。{"code_s", "broker", "account", "kind", "qty", "price"}
        strategies: {(code_s, kind): その玉の戦略名} (現物・信用で戦略が違うことがある)
        snapshot: latest.json (無ければ None。楽天の玉もすべて未確認になる)
        lines: {(code_s, kind): {"stock_name", "close", "stop_loss_line", "ma_label", "ma_value"}}
        today: "YYYY-MM-DD"
    """
    rules = {t.get("name"): t.get("exit_rule") for t in trade_ideas if t.get("name")}
    orders = (snapshot or {}).get("orders") or []
    # 期限の分からない注文は、取得した日だけ有効とみなす (翌日以降に突き合わせ直したとき失効を見逃さない)
    fetched_day = ((snapshot or {}).get("fetched_at") or "")[:10] or today
    expiring_by = (datetime.date.fromisoformat(today)
                   + datetime.timedelta(days=EXPIRING_DAYS)).isoformat()

    # (code_s, broker, account_class, kind) 単位に保有を合算する
    units: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for h in holdings:
        if h.get("kind") not in ("現物", "信用") or not h.get("qty"):
            continue
        key = (h["code_s"], h["broker"], account_class(h.get("account", "")), h["kind"])
        u = units.setdefault(key, {"qty": 0, "price": None})
        u["qty"] += h["qty"]
        u["price"] = u["price"] or h.get("price")

    items, excluded, unknown = [], [], []
    for (code_s, broker, acc, kind), u in sorted(units.items()):
        line = lines.get((code_s, kind)) or {}
        strategy = strategies.get((code_s, kind))
        base = {"code_s": code_s, "stock_name": line.get("stock_name", ""), "broker": broker,
                "account_class": acc, "kind": kind, "qty": u["qty"], "strategy": strategy}
        target = _target(kind, strategy, rules)
        if target == "excluded":
            excluded.append(base)
            continue
        if target == "strategy_unknown":
            unknown.append(base)
            continue
        price = u["price"] or line.get("close")
        mine = [o for o in orders if (o["code_s"], o["broker"], o["account_class"], o["kind"])
                == (code_s, broker, acc, kind)]
        # 取り込んだ後の日に突き合わせ直すと、その間に期限が切れた注文が残っている。無効と同じに扱う
        active = [o for o in mine if o["active"] and o["remaining_qty"] > 0
                  and (o["expiry"] or fetched_day) >= today]
        protected = sum(o["remaining_qty"] for o in active)
        if broker != "楽天" or snapshot is None:
            status = "unconfirmed"
        elif protected >= u["qty"]:
            status = "covered"
        elif protected > 0:
            status = "short"
        elif mine:
            status = "inactive_only"
        else:
            status = "missing"
        triggers = sorted({o["trigger"] for o in active})
        top = max(triggers) if triggers else None
        items.append({
            **base, "status": status, "price": price,
            "value": price * u["qty"] if price else None,
            "protected_qty": min(protected, u["qty"]),
            # 入れる値 (足りない株数と発動値の案)。確認済みの玉には出さない
            "need_qty": max(u["qty"] - protected, 0),
            # 保有 CSV の現在値は取り直していないと古いことがある。銘柄 DB の終値と低い方で線と比べ、
            # どちらかで割っていれば割っている扱いにする (現在値より上の発動値を案内しない)
            **suggest_trigger(min((p for p in (u["price"], line.get("close")) if p), default=None),
                              line.get("stop_loss_line"), line.get("ma_value"), line.get("ma_label")),
            "triggers": triggers,
            "expiring": [o["expiry"] for o in active if o["expiry"] and o["expiry"] <= expiring_by],
            "stop_loss_line": line.get("stop_loss_line"),
            "ma_label": line.get("ma_label"), "ma_value": line.get("ma_value"),
            # 発動値が損切りラインからどれだけ離れているか (並べて見るため。判定はしない)
            "trigger_vs_line_pct": ((top / line["stop_loss_line"] - 1) * 100
                                    if top and line.get("stop_loss_line") else None),
        })

    # 保有に当たらない有効な逆指値 (売った後の消し忘れ、口座違いなど)
    held_keys = set(units)
    orphans = [o for o in orders if o["active"]
               and (o["code_s"], o["broker"], o["account_class"], o["kind"]) not in held_keys]

    total = sum(i["value"] or 0 for i in items)
    guarded = sum((i["price"] or 0) * i["protected_qty"] for i in items if i["status"] in ("covered", "short"))
    unconfirmed_value = sum(i["value"] or 0 for i in items if i["status"] == "unconfirmed")
    counts = {s: sum(1 for i in items if i["status"] == s) for s in STATUSES}
    return {
        "date": today,
        "fetched_at": (snapshot or {}).get("fetched_at"),
        "source_file": (snapshot or {}).get("source_file"),
        "coverage_pct": guarded / total * 100 if total else None,
        "unconfirmed_pct": unconfirmed_value / total * 100 if total else None,
        "counts": counts,
        "expiring": sum(1 for i in items if i["expiring"]),
        "items": items,
        "excluded": excluded,
        "strategy_unknown": unknown,
        "orphans": orphans,
        "unparsed": (snapshot or {}).get("unparsed") or [],
        "no_price": [i["code_s"] for i in items if i["value"] is None],
    }


def append_history(result: Dict[str, Any], path: Optional[str] = None) -> None:
    """要約を history.jsonl に1行足す。同じ fetched_at の行があれば置き換える (1スナップショット1行)。"""
    path = path or os.path.join(STOP_ORDERS_DIR, "history.jsonl")
    row = {"date": result["date"], "fetched_at": result["fetched_at"],
           "coverage_pct": result["coverage_pct"], "unconfirmed_pct": result["unconfirmed_pct"],
           **result["counts"], "expiring": result["expiring"], "targets": len(result["items"])}
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = [ln for ln in f if ln.strip()
                     and json.loads(ln).get("fetched_at") != result["fetched_at"]]
    lines.append(json.dumps(row, ensure_ascii=False) + "\n")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        f.writelines(lines)
    os.replace(path + ".tmp", path)


# ===========================================
# 4. 報告
# ===========================================

def _yen(v: Optional[float]) -> str:
    return f"{v:,.0f}" if isinstance(v, (int, float)) else "-"


def suggestion_text(item: Dict[str, Any]) -> str:
    """玉の「入れる値」。線を割っている玉は値を出さず、点検で決めた扱いに任せる (WebApp の一括取込も使う)。"""
    if item["status"] in ("covered", "unconfirmed") or not item["need_qty"]:
        return ""
    if item["line_broken"]:
        return "線を割っている (点検の扱いに従う)"
    if item["suggested_trigger"]:
        return f"{item['need_qty']}株 @{_yen(item['suggested_trigger'])} ({item['suggested_from']})"
    return "-"


def leak_items(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """逆指値なし・無効だけ・株数不足の玉を、報告と同じ順 (状態の順、その中で信用が先) に並べる。"""
    order = {s: i for i, s in enumerate(STATUSES)}
    return sorted((i for i in result["items"] if i["status"] in ("missing", "inactive_only", "short")),
                  key=lambda x: (order[x["status"]], x["kind"] != "信用", x["code_s"]))


def render_markdown(result: Dict[str, Any], basis: Dict[str, str]) -> str:
    c = result["counts"]
    out = [f"# 逆指値の突き合わせ {result['date']}", ""]
    out.append(f"- 注文: 楽天 {result['source_file'] or '(未取込)'} (取得 {result['fetched_at'] or '-'})。SBI は取り込まない")
    out.append("- 保有: " + "、".join(f"{k} {v}" for k, v in sorted(basis.items())))
    cov = result["coverage_pct"]
    unc = result["unconfirmed_pct"]
    out.append(f"- カバー率 (金額): {cov:.0f}%" if cov is not None else "- カバー率: -")
    out[-1] += (f" / 未確認 {unc:.0f}% ({c['unconfirmed']}件)" if unc is not None else "")
    out.append(f"- 逆指値なし {c['missing']} / 無効だけ {c['inactive_only']} / 株数不足 {c['short']} / "
               f"確認済み {c['covered']} / 期限{EXPIRING_DAYS}日以内 {result['expiring']}")
    out.append("")
    out.append("入れる値は、損切りラインと MA の線を呼値に切り上げ、現在値より下で一番高いもの (下げたとき最初に当たる線)。"
               "MA の線は動くので、週末に入れ直す")
    out.append("")
    out.append("| 状態 | 銘柄 (戦略) | 口座 | 株数 (守られている) | 入れる値 | 入っている発動値 | 損切りライン | MA | 期限が近い |")
    out.append("|---|---|---|---|---|---|---|---|---|")
    order = {s: i for i, s in enumerate(STATUSES)}
    # 同じ状態の中では信用を先に出す (逆指値を入れる優先度の順)
    for i in sorted(result["items"], key=lambda x: (order[x["status"]], x["kind"] != "信用", x["code_s"])):
        ma = f"{i['ma_label']} {_yen(i['ma_value'])}" if i.get("ma_value") else "-"
        put = suggestion_text(i)
        out.append(
            f"| {STATUS_LABEL[i['status']]} | {i['code_s']} {i['stock_name']} ({i['strategy'] or '-'}) | "
            f"{i['broker']}{i['kind']}{'(NISA)' if i['account_class'] == 'NISA' else ''} | "
            f"{i['qty']} ({i['protected_qty']}) | {put} | {' / '.join(_yen(t) for t in i['triggers']) or '-'} | "
            f"{_yen(i['stop_loss_line'])} | {ma} | {', '.join(i['expiring']) or ''} |")
    if result["strategy_unknown"]:
        out += ["", "戦略が無い現物 (対象か決められない): "
                + "、".join(f"{x['code_s']} {x['stock_name']}" for x in result["strategy_unknown"])]
    if result["excluded"]:
        out += ["", "対象外 (損切り幅も MA も無い戦略の現物): "
                + "、".join(f"{x['code_s']} {x['stock_name']} ({x['strategy']})" for x in result["excluded"])]
    if result["orphans"]:
        out += ["", "保有に当たらない有効な逆指値: " + "、".join(
            f"{o['code_s']} {o['kind']}{'(NISA)' if o['account_class'] == 'NISA' else ''} "
            f"{o['remaining_qty']}株 @{_yen(o['trigger'])}" for o in result["orphans"])]
    if result["unparsed"]:
        out += ["", "読めなかった逆指値条件: "
                + "、".join(f"{u['code_s']} {u['condition']}" for u in result["unparsed"])]
    if result["no_price"]:
        out += ["", "現在値が無くカバー率に入らない: " + "、".join(result["no_price"])]
    return "\n".join(out) + "\n"


# ===========================================
# 5. 実行
# ===========================================

def load_lines(codes: Iterable[str]) -> Tuple[Dict[Tuple[str, str], Dict[str, Any]],
                                             Dict[Tuple[str, str], Optional[str]]]:
    """玉 (銘柄 × 現物/信用) ごとの戦略と、損切りライン・MA の線を読む (読み取りのみ)。

    戦略はその玉のエピソードの戦略 (短期で建てた信用と中長期の現物を分けるため)。エピソードが無い・
    戦略が割れているときは銘柄の戦略。損切りラインは保有銘柄タブ・#560 と同じ計算を玉のエピソードだけで行う。
    """
    import portfolio_shelve as ps
    from exit_line import exit_line_values
    from webapp import helpers
    from webapp.trade_episodes import build_exit_episodes

    codes = sorted(set(codes))
    records = {r["code_s"]: r for r in ps.list_records() if r.get("code_s") in codes}
    strategies = {c: ((records.get(c) or {}).get("memo") or {}).get("trade_idea") for c in codes}
    rules = {t.get("name"): t.get("exit_rule") for t in ps.list_trade_ideas() if t.get("name")}
    stocks = helpers._bulk_get_stock_data(codes)
    positions = helpers._build_exit_position_map(build_exit_episodes(codes))
    lines, kind_strategies = {}, {}
    for c in codes:
        stock = stocks.get(c) if isinstance(stocks.get(c), dict) else {}
        latest = (stock.get("price_log") or [None])[0]
        eps = (positions.get(c) or {}).get("episodes") or []
        for kind in ("現物", "信用"):
            kind_eps = [ep for ep in eps if ep.get("kind") == kind]
            ideas = {(ps.get_episode_strategy(ps.fill_episode_key(c, kind, ep["first_seq"])) or {}).get("trade_idea")
                     for ep in kind_eps}
            strategy = ideas.pop() if len(ideas) == 1 and None not in ideas else strategies.get(c)
            rule = rules.get(strategy or "")
            stop_line = (helpers._weighted_stop_loss_line(rule, kind_eps)
                         if isinstance(rule, dict) and rule.get("stop_loss_pct") and kind_eps else None)
            values = exit_line_values(rule, stock, {"stop_loss_line": stop_line}) if isinstance(rule, dict) else {}
            kind_strategies[(c, kind)] = strategy
            lines[(c, kind)] = {
                "stock_name": stock.get("stock_name", ""),
                "close": latest[1] if isinstance(latest, (tuple, list)) and len(latest) >= 2 else None,
                "stop_loss_line": stop_line,
                "ma_label": values.get("ma_label"), "ma_value": values.get("ma_value")}
    return lines, kind_strategies


def run_check(do_import: bool, search_dir: Optional[str] = None,
              place: str = "") -> Tuple[Dict[str, Any], Dict[str, str]]:
    """突き合わせて last_check.json・history.jsonl に残す。

    search_dir を渡されたら、ダウンロードフォルダを写し直さずにそこを使う (WebApp の
    一括取り込みが約定・保有と同じ写しを使うため、#635)。result["order_reused"] は、
    今回の注文照会が取り直したものでない (前回と同じ CSV か、CSV が無く前回の取り込みを使った) こと。
    """
    import import_portfolio_csv as ipc
    import portfolio_shelve as ps

    if search_dir is None:
        search_dir, place = ipc.quick_import_source()
    snapshot = load_json("latest.json")
    reused = True
    if do_import:
        imported = import_latest(search_dir)
        if imported is not None:
            snapshot, reused = imported, imported["reused"]
        elif snapshot is None:
            log_warning(f"stop_orders: {place} に注文照会 CSV ({ORDER_CSV_GLOB}) がありません")
    holdings, basis = current_holdings(search_dir)
    codes = {h["code_s"] for h in holdings}
    lines, strategies = load_lines(codes)
    today = datetime.date.today().isoformat()
    result = build_coverage(holdings, strategies, ps.list_trade_ideas(), snapshot, lines, today)
    result["checked_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    result["holdings_basis"] = basis
    _write_json(os.path.join(STOP_ORDERS_DIR, "last_check.json"), result)
    if snapshot is not None:
        append_history(result)
    return {**result, "order_reused": reused}, basis


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="逆指値を保有・建玉と突き合わせる (issue #626)")
    parser.add_argument("command", choices=["check"])
    parser.add_argument("--import", dest="do_import", action="store_true",
                        help="ダウンロードフォルダの最新の注文照会 CSV を取り込んでから突き合わせる")
    parser.add_argument("--json", action="store_true", help="Markdown ではなく JSON で出す")
    args = parser.parse_args(argv)
    result, basis = run_check(args.do_import)
    if args.json:
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(render_markdown(result, basis))
    return 0


if __name__ == "__main__":
    sys.exit(main())
