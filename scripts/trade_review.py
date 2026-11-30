#!/usr/bin/env python3
"""月次の売買振り返り (/trade-review) に渡す数字を作る (issue #448)。

数字は Python が出し、LLM は DB を触らない。build_review_dataset は引数だけで
計算し、DB を読むのは CLI 側 (_load_inputs) に限る。

使い方 (scripts/ から):
    python trade_review.py json 2026-09               # 標準出力へ。保存しない
    python trade_review.py save 2026-09 < report.md   # JSON を作り直し、md と一緒に保存
    python trade_review.py save-addendum 2026-09 < addendum.md  # 保存済みの月に追補を保存 (#566)

保存先は $KS_DATA_DIR/trade_review/YYYY-MM.{json,md} (追補は YYYY-MM.addendum.{json,md})。不可逆データとして扱い、
既にあれば書かない (やり直すときは人がファイルを消す)。
"""

import argparse
import json
import os
import re
import sys
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import ks_util  # noqa: E402
import portfolio_shelve as ps  # noqa: E402
import theme_breakout  # noqa: E402
from ks_util import log_print, log_warning  # noqa: E402

# 再IN とみなす、直前の決済からの日数
REENTRY_DAYS = 30
# 小口とみなす、建玉合計に対する比率 (%)
SMALL_POSITION_PCT = 3.0
# 保有日数帯の境界 (成果レビュー_0927 で損益が分かれた 0〜3日 / 91日以上)
HOLD_BANDS = (("0-3", 0, 3), ("4-90", 4, 90), ("91+", 91, None))

REVIEW_DIR = os.path.join(ks_util.DATA_DIR, "trade_review")


def _profit(ep: Dict[str, Any]) -> Optional[float]:
    return (ep.get("pl") or {}).get("profit_amount")


def _first_fill(ep: Dict[str, Any]) -> Dict[str, Any]:
    return min(ep["fills"], key=lambda f: (f["trade_date"], f["seq"]))


def _stop_loss_widths(episodes: List[Dict[str, Any]], trade_ideas: List[Dict[str, Any]],
                      fill_strategies: Dict[Any, Dict[str, Any]]) -> Dict[str, Optional[float]]:
    """エピソードごとの損切り幅 (%、正の数)。入った時点の戦略の exit_rule から引く。

    次のときは None にし、超過の判定をしない (-10% 等の代わりの幅は当てない)。
    - 戦略の宣言が無い、または戦略に幅が無い (夢枠・大型高配当)
    - 戦略のひもづけが要再確認 (strategy_drift)
    - ロットに別の戦略が付いている (エピソード全体の損益率を1つの幅と比べられない)
    """
    by_idea = {t.get("name", ""): (t.get("exit_rule") or {}).get("stop_loss_pct")
               for t in trade_ideas}
    widths: Dict[str, Optional[float]] = {}
    for ep in episodes:
        idea = ep.get("trade_idea") or ""
        width = by_idea.get(idea)
        mixed = any((fill_strategies.get((ep["code_s"], f["seq"])) or {}).get("trade_idea", idea) != idea
                    for f in ep["fills"])
        ok = isinstance(width, (int, float)) and width > 0 and not ep.get("strategy_drift") and not mixed
        widths[ep["episode_key"]] = float(width) if ok else None
    return widths


def _lot_over(ep: Dict[str, Any], day: str, price: Optional[float],
              trade_ideas: List[Dict[str, Any]],
              fill_strategies: Dict[Any, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """day に建っているロットのうち、そのロットの戦略の損切り線を price が割ったものを返す。

    ロットに別の戦略が付いた取引はエピソード全体で1つの幅と比べられない (_stop_loss_widths) ので、
    保有中の判定だけロット (往復行) 単位で見る。日次の「防」・保有の点検 (portfolio_review.open_lots)
    と同じく、往復行にロットの戦略を付けて、建単価からの率をそのロットの損切り幅と比べる。
    """
    from webapp import trade_episodes  # 遅延 import (_unrealized_pct と同じ理由)

    if price is None or ep.get("strategy_drift"):
        return []
    by_idea = {t.get("name", ""): (t.get("exit_rule") or {}).get("stop_loss_pct")
               for t in trade_ideas}
    work = dict(ep, round_trips=trade_episodes.build_round_trips(ep))
    trade_episodes.attach_lot_strategies(work, fill_strategies)
    sign = -1 if ep.get("is_short") else 1
    out = []
    for r in work["round_trips"]:
        start = r.get("genbiki_date") or r["open_date"]
        if start is None or start > day or (r["close_date"] is not None and r["close_date"] <= day):
            continue
        width = by_idea.get(r.get("trade_idea") or "")
        if not isinstance(width, (int, float)) or width <= 0 or not r["open_price"]:
            continue
        pct = sign * (price - r["open_price"]) / r["open_price"] * 100.0
        if pct < -width:
            out.append({"trade_idea": r["trade_idea"], "stop_loss_pct": float(width),
                        "open_date": r["open_date"], "qty": r["qty"],
                        "open_price": r["open_price"], "pct": pct})
    return out


def _days_between(d1: str, d2: str) -> int:
    return (date.fromisoformat(d2) - date.fromisoformat(d1)).days


def _find_reentry(ep: Dict[str, Any], episodes: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """建てた日の前 REENTRY_DAYS 日以内に同じ銘柄の決済があれば、直近の1件を返す。

    同じ日の決済は数えない (現物を持ったまま信用で売買した、と区別できないため)。
    現引で始まる現物エピソードは信用からの振り替えなので再IN にしない。
    買いと空売りは向きが逆なので、同じ向きの決済だけを前回とみなす。
    """
    if _first_fill(ep).get("trade_kind") == "現引":
        return None
    prev = [
        e for e in episodes
        if e["code_s"] == ep["code_s"] and e["closed"] and e.get("close_date")
        and bool(e.get("is_short")) == bool(ep.get("is_short"))
        and e["close_date"] < ep["open_date"]
        and _days_between(e["close_date"], ep["open_date"]) <= REENTRY_DAYS
    ]
    if not prev:
        return None
    last = max(prev, key=lambda e: e["close_date"])
    return {
        "prev_episode_key": last["episode_key"],
        "prev_close_date": last["close_date"],
        "days_since": _days_between(last["close_date"], ep["open_date"]),
        "prev_return_pct": (last.get("pl") or {}).get("return_pct"),
        "prev_qty_peak": last.get("qty_peak"),
    }


def _unrealized_pct(eps: List[Dict[str, Any]]) -> Optional[float]:
    """保有中エピソード群の含み損益率 (%)。部分売却の実現損益は混ぜない。

    証券会社の画面と同じ基準にする。現物は平均取得単価 (open_pl)、信用は残っている
    建玉ごとの建単価 (往復行の保有中の行)。信用を open_pl の平均建単価で出すと、
    返済済みの高値の建玉が平均に残り、残り建玉の含み損が実態より大きく出る。
    """
    from webapp import trade_episodes  # 遅延 import (DB を開くモジュールを計算側で常時読まない)

    cost = unrealized = 0.0
    for ep in eps:
        if ep["kind"] == "信用":
            for r in trade_episodes.build_round_trips(ep):
                if r["closed"] or r["pl"] is None or not r["open_price"]:
                    continue
                cost += r["open_price"] * r["qty"]
                unrealized += r["pl"]
            continue
        op = ep.get("open_pl") or {}
        if not op.get("held_qty") or not op.get("avg_cost") or op.get("unrealized") is None:
            continue
        cost += op["avg_cost"] * op["held_qty"]
        unrealized += op["unrealized"]
    return unrealized / cost * 100.0 if cost else None


_DISCOVERY_RE = re.compile(re.escape(theme_breakout.DISCOVERY_PREFIX)
                           + r" テーマ=(.+?) 日付=(\d{4}-\d{2}-\d{2})")


def _discoveries(action_logs: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, str]]]:
    """/market のテーマ別のブレイクから監視に追加したログを、銘柄ごとに日付昇順で集める (issue #509)。"""
    found: Dict[str, List[Dict[str, str]]] = {}
    for log in action_logs:
        m = _DISCOVERY_RE.search(log.get("reason") or "")  # 復活は "復活 (発掘元:…)" になる
        if m:
            found.setdefault(log["code_s"], []).append(
                {"logged": log["timestamp"][:10], "theme": m.group(1), "date": m.group(2)})
    for logs in found.values():
        logs.sort(key=lambda d: d["logged"])
    return found


def _discovery(ep: Dict[str, Any],
               discoveries: Dict[str, List[Dict[str, str]]]) -> Optional[Dict[str, str]]:
    """建てた日以前の最後の発掘元。無ければ None。"""
    before = [d for d in discoveries.get(ep["code_s"], []) if d["logged"] <= ep["open_date"]]
    return {"theme": before[-1]["theme"], "date": before[-1]["date"]} if before else None


def _trade_row(ep: Dict[str, Any], episodes: List[Dict[str, Any]],
               log_by_date: Dict[str, Dict[str, Any]],
               horizons: Dict[str, str],
               stop_widths: Dict[str, Optional[float]],
               discoveries: Dict[str, List[Dict[str, str]]]) -> Dict[str, Any]:
    pl = ep.get("pl") or {}
    horizon = horizons.get(ep.get("trade_idea") or "", "")
    open_log = log_by_date.get(ep["open_date"]) or {}
    return {
        "episode_key": ep["episode_key"],
        "code_s": ep["code_s"],
        "stock_name": ep.get("stock_name", ""),
        "kind": ep["kind"],
        "is_short": bool(ep.get("is_short")),
        "trade_idea": ep.get("trade_idea") or "",
        "strategy_drift": bool(ep.get("strategy_drift")),
        "time_horizon": horizon,
        "stop_loss_pct": stop_widths[ep["episode_key"]],
        "open_date": ep["open_date"],
        "close_date": ep.get("close_date"),
        "qty_peak": ep.get("qty_peak"),
        "hold_days": pl.get("hold_days"),
        "hold_days_consistent": (ps.is_hold_days_consistent(horizon, pl.get("hold_days"))
                                 if ep["closed"] else None),
        "return_pct": pl.get("return_pct"),
        "profit_amount": pl.get("profit_amount"),
        "unrealized_pct": None if ep["closed"] else _unrealized_pct([ep]),
        "open_state": open_log.get("state"),
        "open_position": open_log.get("position"),
        "reentry": _find_reentry(ep, episodes),
        "review_memo": ep.get("review_memo") or "",
        "action_notes": ep.get("action_notes") or [],
        "discovery": _discovery(ep, discoveries),
        "fills": [
            {"trade_date": f["trade_date"], "side": f["side"], "trade_kind": f.get("trade_kind"),
             "qty": f["qty"], "price": f["price"],
             "state": (log_by_date.get(f["trade_date"]) or {}).get("state")}
            for f in sorted(ep["fills"], key=lambda f: (f["trade_date"], f["seq"]))
        ],
    }


def _summary(ym: str, closed: List[Dict[str, Any]], episodes: List[Dict[str, Any]],
             log_by_date: Dict[str, Dict[str, Any]], holdings: Dict[str, Any]) -> Dict[str, Any]:
    priced = [e for e in closed if _profit(e) is not None]

    def part(eps: List[Dict[str, Any]]) -> Dict[str, Any]:
        return {"count": len(eps), "pl": sum(_profit(e) for e in eps)}

    bands = []
    for name, lo, hi in HOLD_BANDS:
        eps = [e for e in priced
               if e["pl"].get("hold_days") is not None and e["pl"]["hold_days"] >= lo
               and (hi is None or e["pl"]["hold_days"] <= hi)]
        bands.append({"band": name, **part(eps)})

    # 局面別の売買額。現引は信用側・現物側の両方のエピソードに同じ約定が出るので除く。
    # 空売りは買い・売りの向きが逆になるので額に入れず、約定数だけ数える。
    by_state: Dict[str, Dict[str, Any]] = {}
    short_fill_count = 0
    for ep in episodes:
        for f in ep["fills"]:
            if not f["trade_date"].startswith(ym) or f.get("trade_kind") == "現引":
                continue
            if ep.get("is_short"):
                short_fill_count += 1
                continue
            state = (log_by_date.get(f["trade_date"]) or {}).get("state") or "unknown"
            row = by_state.setdefault(state, {"state": state, "buy_amount": 0.0, "buy_count": 0,
                                              "sell_amount": 0.0, "sell_count": 0})
            row[f"{f['side']}_amount"] += f["qty"] * f["price"]
            row[f"{f['side']}_count"] += 1

    # 運用比率。土日のログは前営業日の写しなので数えない
    weekdays = [h for d, h in sorted(log_by_date.items())
                if d.startswith(ym) and date.fromisoformat(d).weekday() < 5]
    days = [h for h in weekdays if h.get("ratio_pct") is not None]
    correction = [h for h in days if h.get("state") == "market_in_correction"]
    # issue #480 以後のログ (目標の維持率、#593 から目標の倍率と適正エリア) が当月にあれば、そちらで集計する
    targeted = [h for h in weekdays
                if h.get("target_rate") is not None or h.get("week_target") is not None]
    multiples = [h["multiple"] for h in targeted if h.get("multiple") is not None]
    rates = [h["margin_rate_pct"] for h in targeted if h.get("margin_rate_pct") is not None]
    trend = _trend(ym, log_by_date)
    return {
        "closed": {**part(priced),
                   "wins": sum(1 for e in priced if _profit(e) > 0),
                   "losses": sum(1 for e in priced if _profit(e) <= 0),
                   "no_pl_count": len(closed) - len(priced)},
        "undeclared": part([e for e in priced if not e.get("trade_idea")]),
        "hold_bands": bands,
        "by_state": sorted(by_state.values(), key=lambda r: r["state"]),
        "short_fill_count": short_fill_count,
        "exposure": {
            "margin_rate_min": min(rates, default=None),
            "margin_rate_max": max(rates, default=None),
            "logged_days": len(targeted),
            # issue #593 以後: いまの倍率の幅 (旧ログでは None)
            "multiple_min": min(multiples, default=None),
            "multiple_max": max(multiples, default=None),
            # 段が 0 以外の日 (感情スコアか F&G の Extreme で目標が動いた日) と、そのうちの判定
            "nonneutral_days": sum(1 for h in targeted if h.get("step")),
            **{f"{p}_days": sum(1 for h in targeted if h.get("position") == p)
               for p in ("over", "within", "under")},
        } if targeted else {
            "ratio_min": min((h["ratio_pct"] for h in days), default=None),
            "ratio_max": max((h["ratio_pct"] for h in days), default=None),
            "logged_days": len(days),
            "correction_days": len(correction),
            "correction_days_over": sum(1 for h in correction if h.get("position") == "over"),
        },
        # 日次ログの含み損益 (trend.unrealized) は参考。月の損益は終値からの復元値で数える (issue #566)
        "trend": trend,
        "holdings_unrealized": holdings,
        "month_pl": _month_pl(ym, episodes, holdings),
    }


def _trend(ym: str, log_by_date: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """運用総額と含み損益の月初 → 月末。月初は前月の最後のログ、無ければ当月の最初のログ。"""
    weekdays = [h for d, h in sorted(log_by_date.items()) if date.fromisoformat(d).weekday() < 5]

    def point(h: Dict[str, Any], key: str) -> Dict[str, Any]:
        row = {"date": h["date"], "value": h[key]}
        if key == "unrealized_total":
            row["as_of"] = h.get("unrealized_as_of")
        return row

    def ends(key: str) -> Optional[Dict[str, Any]]:
        logged = [h for h in weekdays if h.get(key) is not None]
        month = [h for h in logged if h["date"].startswith(ym)]
        if not month:
            return None
        before = [h for h in logged if h["date"] < ym]
        row = {"start": point(before[-1] if before else month[0], key),
               "end": point(month[-1], key)}
        if key == "total_value":
            row["min"] = point(min(month, key=lambda h: h[key]), key)
            row["max"] = point(max(month, key=lambda h: h[key]), key)
        return row

    return {"total_value": ends("total_value"), "unrealized": ends("unrealized_total")}


def _last_weekday(day: date) -> date:
    while day.weekday() >= 5:
        day = date.fromordinal(day.toordinal() - 1)
    return day


def base_dates(ym: str, generated_at: str) -> Dict[str, str]:
    """含み損益を比べる月初・月末の基準日 (issue #566)。

    月初 = 前月の最終平日、月末 = 当月の最終平日。当月が終わっていなければ、
    JSON を作った日の前の平日にする (当日の終値はまだ無いことがある)。
    """
    first = date.fromisoformat(f"{ym}-01")
    next_first = date(first.year + first.month // 12, first.month % 12 + 1, 1)
    made = date.fromisoformat(generated_at[:10])
    end = min(_last_weekday(date.fromordinal(next_first.toordinal() - 1)),
              _last_weekday(date.fromordinal(made.toordinal() - 1)))
    return {"start": _last_weekday(date.fromordinal(first.toordinal() - 1)).isoformat(),
            "end": end.isoformat()}


# 基準日に足が無い (休場日) とき、さかのぼって使う終値の日数 (年末年始の休場を含む長さ)
CLOSE_LOOKBACK_DAYS = 7


def _close_at(closes: Dict[str, float], day: str) -> Optional[float]:
    """day 以前の最後の終値。CLOSE_LOOKBACK_DAYS より前の値しか無ければ None。"""
    floor = date.fromordinal(date.fromisoformat(day).toordinal() - CLOSE_LOOKBACK_DAYS).isoformat()
    days = [d for d in closes if floor <= d <= day]
    return closes[max(days)] if days else None


def _holdings_unrealized(dates: Dict[str, str], episodes: List[Dict[str, Any]],
                         closes: Dict[str, Dict[str, float]], splits: Dict[str, List[Dict[str, Any]]],
                         stop_widths: Dict[str, Optional[float]],
                         lot_over: Callable[..., List[Dict[str, Any]]]) -> Dict[str, Any]:
    """月初・月末に建っていた取引の含み損益を、往復行と終値から復元する (issue #566)。

    保有していない側は 0 円 (月中に決済 = 月末 0、月中に建てた = 月初 0)。
    保有している側のどちらかで計算できない取引は、片側だけ数えて値動きが黙って 0 円に
    ならないよう、月初・月末の両方から外して excluded に理由つきで載せる。
    エピソードの幅が無い取引 (ロットに別の戦略など) は、月末に建っているロットごとに損切り線を見る
    (lot_over。割ったロットがあれば month_end_over_stop_loss に入れる)。
    """
    from webapp import trade_episodes  # 遅延 import (_unrealized_pct と同じ理由)

    def lots(ep: Dict[str, Any], day: str) -> Dict[str, Any]:
        code_s = ep["code_s"]
        # yfinance の過去の終値は後の分割で遡って調整される。約定の単価が分割前のままだと合わない。
        # 登録済みの分割は現物の約定を換算済みなので合う。ただし信用と、分割より前の現引は
        # 換算しない (_apply_split_adjustments)
        later = [s["date"] for s in splits.get(code_s, []) if s["date"] > day
                 and not (s["adjusted"] and ep["kind"] == "現物"
                          and not any(f.get("trade_kind") == "現引" and f["trade_date"] < s["date"]
                                      for f in ep["fills"]))]
        lot = trade_episodes.open_lots_at(ep, day, _close_at(closes.get(code_s) or {}, day))
        if later and lot.get("qty", 1):
            return {"reason": f"後の分割 ({later[0]})"}
        return lot

    rows, excluded = [], []
    for ep in episodes:
        if ep["closed"] and (ep.get("close_date") or "") <= dates["start"]:
            continue
        start, end = lots(ep, dates["start"]), lots(ep, dates["end"])
        if not (start.get("qty", 1) or end.get("qty", 1)):
            continue
        base = {"episode_key": ep["episode_key"], "code_s": ep["code_s"],
                "stock_name": ep.get("stock_name", "")}
        reason = ("分割・併合の疑い" if ep.get("split_suspect")
                  else start.get("reason") or end.get("reason"))
        if reason:
            excluded.append({**base, "reason": reason, "held_at_start": start.get("qty", 1) > 0})
            continue
        width = stop_widths[ep["episode_key"]]
        end_pct = end["unrealized"] / end["cost"] * 100.0 if end["cost"] else None
        lots_over = (lot_over(ep, dates["end"], _close_at(closes.get(ep["code_s"]) or {}, dates["end"]))
                     if width is None and end["qty"] else [])
        rows.append({
            **base, "kind": ep["kind"], "trade_idea": ep.get("trade_idea") or "",
            "stop_loss_pct": width, "open_date": ep["open_date"],
            "start": start["unrealized"], "end": end["unrealized"],
            "change": end["unrealized"] - start["unrealized"], "end_pct": end_pct,
            "lot_over": lots_over,
            "status": ("carried" if start["qty"] and end["qty"]
                       else "opened" if end["qty"] else "closed"),
        })
    rows.sort(key=lambda r: (r["change"], r["episode_key"]))
    start_total, end_total = sum(r["start"] for r in rows), sum(r["end"] for r in rows)
    return {
        "start_date": dates["start"], "end_date": dates["end"],
        "start_total": start_total, "end_total": end_total, "change": end_total - start_total,
        "excluded": excluded,
        "episodes": rows,
        "month_end_over_stop_loss": [
            r["episode_key"] for r in rows
            if r["lot_over"] or (r["stop_loss_pct"] is not None and r["end_pct"] is not None
                                 and r["end_pct"] < -r["stop_loss_pct"])],
    }


def _month_pl(ym: str, episodes: List[Dict[str, Any]],
              holdings: Dict[str, Any]) -> Dict[str, Any]:
    """月の損益 = 当月の売りで確定した実現損益 + 含み損益の増減 (月初 → 月末の復元値)。

    実現損益は往復行のうち決済日が当月の行で数える。エピソードの実現損益 (closed.pl) は
    完全決済した月に前月までの部分売りもまとめて計上し、当月の部分売りは数えないため、
    含み損益の増減と足すとずれる。
    含み損益から外した取引 (excluded) の実現損益も、確定しているので数える。ただし月初に
    持っていた取引の分は前月以前の値動きを含むので、excluded_realized に別に出す。
    当月の途中で作ったときは、含み損益の月末側 (end_date) より後の決済を数えない (同じ値動きを二重に数えないため)。
    """
    from webapp import trade_episodes  # 遅延 import (_unrealized_pct と同じ理由)

    def realized(ep: Dict[str, Any]) -> float:
        return sum(r["pl"] for r in trade_episodes.build_round_trips(ep)
                   if r["closed"] and (r.get("close_date") or "").startswith(ym)
                   and r["close_date"] <= holdings["end_date"] and r["pl"] is not None)

    by_key = {e["episode_key"]: e for e in episodes}
    total = sum(realized(ep) for ep in episodes if not ep.get("split_suspect"))
    loose = [{"episode_key": x["episode_key"], "code_s": x["code_s"],
              "stock_name": x["stock_name"], "realized": realized(by_key[x["episode_key"]])}
             for x in holdings["excluded"]
             if x["held_at_start"] and not by_key[x["episode_key"]].get("split_suspect")]
    loose = [x for x in loose if x["realized"]]
    return {"realized": total, "unrealized_change": holdings["change"],
            "total": total + holdings["change"],
            "excluded_realized": {"total": sum(x["realized"] for x in loose), "episodes": loose}}


def _hypotheses(ym: str, episodes: List[Dict[str, Any]],
                stop_widths: Dict[str, Optional[float]]) -> Dict[str, Any]:
    """弱点仮説を、当年1月1日から当月末までの累計で検証する。"""
    year_start, month_end = f"{ym[:4]}-01-01", f"{ym}-31"
    closed = [e for e in episodes
              if e["closed"] and year_start <= (e.get("close_date") or "") <= month_end]
    usable = [e for e in closed if not e.get("split_suspect") and _profit(e) is not None]

    # 損切りの幅は戦略ごと。幅の無い損失は超過とも範囲内とも数えず、別に出す
    losses = [e for e in usable if _profit(e) <= 0]
    no_width = [e for e in losses if stop_widths[e["episode_key"]] is None]
    judged = [e for e in losses if stop_widths[e["episode_key"]] is not None]
    over = [e for e in judged
            if e["pl"].get("return_pct") is not None
            and e["pl"]["return_pct"] < -stop_widths[e["episode_key"]]]
    over_keys = {e["episode_key"] for e in over}

    # 再IN は建てた側から数える (決済側から数えると、1つの建て直しを二重に数えうる)
    reentries = [e for e in episodes
                 if year_start <= e["open_date"] <= month_end and _find_reentry(e, episodes)]
    settled = [e for e in reentries
               if e["closed"] and (e.get("close_date") or "") <= month_end
               and not e.get("split_suspect") and _profit(e) is not None]
    return {
        "period": {"from": year_start, "to": ym},
        "closed_count": len(usable),
        "excluded_count": len(closed) - len(usable),
        "stop_loss_width": {
            "loss_count": len(losses),
            "loss_pl": sum(_profit(e) for e in losses),
            "over_count": len(over),
            "over_pl": sum(_profit(e) for e in over),
            "within_pl": sum(_profit(e) for e in judged if e["episode_key"] not in over_keys),
            "no_width_count": len(no_width),
            "no_width_pl": sum(_profit(e) for e in no_width),
            "month_over_count": sum(1 for e in over if e["close_date"].startswith(ym)),
        },
        "reentry": {
            "count": len(reentries),
            "settled_count": len(settled),
            "settled_wins": sum(1 for e in settled if _profit(e) > 0),
            "settled_pl": sum(_profit(e) for e in settled),
            "month_count": sum(1 for e in reentries if e["open_date"].startswith(ym)),
        },
    }


def _portfolio(episodes: List[Dict[str, Any]], exposure_history: List[Dict[str, Any]],
               records: List[Dict[str, Any]], stocks: Dict[str, Dict[str, Any]],
               stop_widths: Dict[str, Optional[float]], today: str,
               lot_over: Callable[..., List[Dict[str, Any]]]) -> Dict[str, Any]:
    """レポートを作った日の保有PF。保有構成は 1保 で数える (保有中エピソードは実保有と一致しない)。

    損切り線割れは、エピソードの幅があれば平均の含み損益率で、無ければ (ロットに別の戦略など)
    今の値段でロットごとに見る (lot_over)。
    """
    open_eps: Dict[str, List[Dict[str, Any]]] = {}
    for ep in episodes:
        if not ep["closed"] and not ep.get("split_suspect"):
            open_eps.setdefault(ep["code_s"], []).append(ep)

    holdings = []
    for rec in records:
        code_s = rec["code_s"]
        stock = stocks.get(code_s) or {}
        qty, price = rec.get("qty") or 0, stock.get("price")
        if qty <= 0 or not isinstance(price, (int, float)) or price <= 0:
            continue
        holdings.append({
            "code_s": code_s,
            "stock_name": stock.get("stock_name", ""),
            "qty": qty,
            "value": float(price) * qty,
            "trade_idea": (rec.get("memo") or {}).get("trade_idea") or "",
            "unrealized_pct": _unrealized_pct(open_eps.get(code_s, [])),
        })
    total = sum(h["value"] for h in holdings)
    for h in holdings:
        h["weight_pct"] = h["value"] / total * 100.0 if total else None
    holdings.sort(key=lambda h: h["value"], reverse=True)
    small = [h for h in holdings if total and h["weight_pct"] < SMALL_POSITION_PCT]

    names = {h["code_s"]: h["stock_name"] for h in holdings}
    over = [
        {"episode_key": ep["episode_key"], "code_s": code_s, "stock_name": names[code_s],
         "kind": ep["kind"], "trade_idea": ep.get("trade_idea") or "",
         "open_date": ep["open_date"], "stop_loss_pct": width, "unrealized_pct": pct,
         "lot_over": lots}
        for code_s, eps in open_eps.items() if code_s in names
        for ep in eps
        for width, pct in [(stop_widths[ep["episode_key"]], _unrealized_pct([ep]))]
        for lots in [lot_over(ep, today, (stocks.get(code_s) or {}).get("price"))
                     if width is None else []]
        if lots or (width is not None and pct is not None and pct < -width)
    ]
    latest = max(exposure_history, key=lambda h: h.get("date") or "", default={})
    return {
        "exposure": {k: latest.get(k) for k in (
            "date", "total_value", "base_amount", "ratio_pct", "state",
            "range_lower", "range_upper", "position",
            # issue #480 以後: 目標の維持率と適正エリア (旧ログでは None)
            "margin_rate_pct", "step", "step_parts", "target_rate", "area_lower", "area_upper",
            # issue #593 以後: 目標の倍率 (旧ログでは None)
            "equity", "multiple", "drawdown_pct", "cap", "want", "boost_until", "week_target")},
        "holding_count": len(holdings),
        "total_value": total,
        "small": {"count": len(small), "value": sum(h["value"] for h in small)},
        "over_stop_loss": sorted(over, key=lambda r: (r["unrealized_pct"] is None, r["unrealized_pct"] or 0)),
        "holdings": holdings,
    }


def build_review_dataset(year_month: str, *, episodes: List[Dict[str, Any]],
                         exposure_history: List[Dict[str, Any]],
                         records: List[Dict[str, Any]],
                         stocks: Dict[str, Dict[str, Any]],
                         trade_ideas: List[Dict[str, Any]],
                         fill_strategies: Dict[Any, Dict[str, Any]],
                         generated_at: str,
                         action_logs: Optional[List[Dict[str, Any]]] = None,
                         closes: Optional[Dict[str, Dict[str, float]]] = None,
                         splits: Optional[Dict[str, List[Dict[str, Any]]]] = None) -> Dict[str, Any]:
    """月次の振り返りに渡す数字を作る (DB を読まない)。

    Args:
        year_month: "YYYY-MM"
        episodes: trade_episodes.build_fill_episodes() の戻り値
        exposure_history: exposure_log.json の history
        records: portfolio_shelve.list_records("1保")
        stocks: 1保 の銘柄の現在値 {code_s: {"price": 終値, "stock_name": 名前}}
        trade_ideas: 戦略マスター (portfolio_shelve.list_trade_ideas())
        fill_strategies: ロットの戦略の上書き (portfolio_shelve.list_fill_strategies())
        action_logs: アクションログ (portfolio_shelve.list_action_logs())。発掘元を拾うのに使う
        closes: 配当調整なしの日足終値 {code_s: {"YYYY-MM-DD": 終値}} (月初・月末の含み損益の復元用)
        splits: 分割 {code_s: [{"date": "YYYY-MM-DD", "adjusted": 登録済みで現物の約定を換算済みか}]}。
            その日より後に、約定を換算していない分割があると終値が合わない
    """
    log_by_date = {h["date"]: h for h in exposure_history if h.get("date")}
    horizons = {t.get("name", ""): t.get("time_horizon") or "" for t in trade_ideas}
    stop_widths = _stop_loss_widths(episodes, trade_ideas, fill_strategies)

    def lot_over(ep: Dict[str, Any], day: str, price: Optional[float]) -> List[Dict[str, Any]]:
        return _lot_over(ep, day, price, trade_ideas, fill_strategies)

    discoveries = _discoveries(action_logs or [])

    # 取引ごとの照合の対象: 当月に完全決済したものと、当月に新規に建てたもの。
    # 現引で始まるもの (信用からの振り替え) と当月中に決済したもの (決済側に出る) は
    # 新規建てから除く。分割・併合の疑いは損益が不確かなので件数だけ出す。
    in_month = [e for e in episodes
                if (e["closed"] and (e.get("close_date") or "").startswith(year_month))
                or e["open_date"].startswith(year_month)]
    targets = [e for e in in_month if not e.get("split_suspect")]
    closed = [e for e in targets
              if e["closed"] and (e.get("close_date") or "").startswith(year_month)]
    closed_keys = {e["episode_key"] for e in closed}
    opened = [e for e in targets
              if e["open_date"].startswith(year_month) and e["episode_key"] not in closed_keys
              and _first_fill(e).get("trade_kind") != "現引"]

    def rows(eps: List[Dict[str, Any]], key: str) -> List[Dict[str, Any]]:
        return [_trade_row(e, episodes, log_by_date, horizons, stop_widths, discoveries)
                for e in sorted(eps, key=lambda e: (e[key], e["code_s"]))]

    return {
        "year_month": year_month,
        "generated_at": generated_at,
        "summary": _summary(year_month, closed, episodes, log_by_date, _holdings_unrealized(
            base_dates(year_month, generated_at), episodes, closes or {}, splits or {}, stop_widths,
            lot_over)),
        "trades": {"closed": rows(closed, "close_date"), "opened": rows(opened, "open_date"),
                   "split_suspect_count": len(in_month) - len(targets)},
        "hypotheses": _hypotheses(year_month, episodes, stop_widths),
        "portfolio": _portfolio(episodes, exposure_history, records, stocks, stop_widths,
                                generated_at[:10], lot_over),
    }


def _fetch_closes(codes: List[str], dates: Dict[str, str]) -> Dict[str, Any]:
    """月初・月末の評価に使う日足終値と分割日を yfinance から取る (issue #566)。

    配当調整なしの終値 (auto_adjust=False の Close) を使う。約定単価は配当で調整されないため、
    調整済みの値 (price.py の auto_adjust=True) だと権利落ちをまたぐ月の含み損益がずれる。
    """
    from datetime import timedelta

    import yfinance as yf

    import price
    from webapp import helpers

    stock_map = helpers._bulk_get_stock_data(codes)
    registered = {c: {e["ex_date"] for e in events} for c, events in ps.list_all_split_adjustments().items()}
    start = date.fromisoformat(dates["start"]) - timedelta(days=CLOSE_LOOKBACK_DAYS)
    end = date.fromisoformat(dates["end"]) + timedelta(days=1)  # history の end は当日を含まない
    closes: Dict[str, Dict[str, float]] = {}
    splits: Dict[str, List[Dict[str, Any]]] = {}
    log_print(f"月初・月末の終値を yfinance から取得します: {len(codes)}銘柄")
    for code_s in codes:
        try:
            ticker = yf.Ticker(price._get_ticker_symbol(code_s, stock_map.get(code_s) or {}))
            df = ticker.history(start=start.isoformat(), end=end.isoformat(), auto_adjust=False)
            closes[code_s] = {idx.date().isoformat(): float(v) for idx, v in df["Close"].items()}
            splits[code_s] = [{"date": d, "adjusted": d in registered.get(code_s, set())}
                              for d in sorted(idx.date().isoformat() for idx in ticker.splits.index)
                              if d > dates["start"]]
        except Exception as e:  # noqa: BLE001 - 取れない銘柄は「終値なし」で計算不能に回す
            log_warning(f"終値の取得に失敗: {code_s} {e!r}")
    return {"closes": closes, "splits": splits}


def _load_inputs(year_month: str) -> Dict[str, Any]:
    """build_review_dataset の入力を DB から読む (読み取りのみ)。終値は yfinance から取る。"""
    import exposure_guide
    from webapp import helpers, trade_episodes

    records = ps.list_records(status="1保")
    stock_map = helpers._bulk_get_stock_data([r["code_s"] for r in records])
    episodes = trade_episodes.build_fill_episodes()
    generated_at = datetime.now().isoformat(timespec="seconds")
    dates = base_dates(year_month, generated_at)
    # 月初より前に決済を終えた取引は、月初・月末のどちらにも建っていない
    codes = sorted({ep["code_s"] for ep in episodes
                    if not (ep["closed"] and (ep.get("close_date") or "") <= dates["start"])})
    return {
        **_fetch_closes(codes, dates),
        "episodes": episodes,
        "exposure_history": exposure_guide._load_exposure_log()["history"],
        "records": records,
        "stocks": {c: {"price": s.get("price"), "stock_name": s.get("stock_name", "")}
                   for c, s in stock_map.items() if isinstance(s, dict)},
        "trade_ideas": ps.list_trade_ideas(),
        "fill_strategies": ps.list_fill_strategies(),
        "action_logs": ps.list_action_logs(),
        "generated_at": generated_at,
    }


def save_review(year_month: str, dataset: Dict[str, Any], report_md: str,
                review_dir: Optional[str] = None, suffix: str = "") -> List[str]:
    """JSON とレポートを保存する。どちらかが既にあれば何も書かずに例外を出す。

    suffix=".addendum" で、保存済みの月に付ける追補 (YYYY-MM.addendum.{json,md}) を保存する (issue #566)。
    """
    if ks_util.is_dev_data_dir():
        raise RuntimeError("開発機の開発用コピーには保存しません。"
                           "deploy/macmini.sh run 経由で運用機に保存してください")
    if not report_md.strip():
        raise ValueError("レポート (標準入力) が空です")
    review_dir = review_dir or REVIEW_DIR
    paths = [os.path.join(review_dir, f"{year_month}{suffix}.{ext}") for ext in ("json", "md")]
    existing = [p for p in paths if os.path.exists(p)]
    if existing:
        raise FileExistsError(f"既に保存済みです (上書きしません): {', '.join(existing)}")
    os.makedirs(review_dir, exist_ok=True)
    with open(paths[0], "x", encoding="utf-8") as f:
        json.dump(dataset, f, ensure_ascii=False, indent=2)
    with open(paths[1], "x", encoding="utf-8") as f:
        f.write(report_md)
    return paths


def main() -> int:
    parser = argparse.ArgumentParser(description="月次の売買振り返りの数字を作る (issue #448)")
    parser.add_argument("command", choices=["json", "save", "save-addendum"],
                        help="json: 標準出力へ (保存しない) / save: 標準入力のレポートと一緒に保存"
                             " / save-addendum: 保存済みの月に追補を保存")
    parser.add_argument("year_month", help="対象月 (例: 2026-09)")
    args = parser.parse_args()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", args.year_month):
        log_warning(f"対象月は YYYY-MM で指定してください: {args.year_month}")
        return 2

    dataset = build_review_dataset(args.year_month, **_load_inputs(args.year_month))
    if args.command == "json":
        sys.stdout.write(json.dumps(dataset, ensure_ascii=False, indent=2) + "\n")
        return 0
    try:
        paths = save_review(args.year_month, dataset, sys.stdin.read(),
                            suffix=".addendum" if args.command == "save-addendum" else "")
    except (RuntimeError, ValueError, FileExistsError) as e:
        log_warning(str(e))
        return 1
    log_print(f"保存しました: {', '.join(paths)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
