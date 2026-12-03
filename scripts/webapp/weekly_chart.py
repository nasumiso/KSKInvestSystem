"""チャート一覧の自前の週足チャート (issue #585)。

週足キャッシュ (2年) と直近の日足キャッシュから、ローソク足・10/30/40週線・出来高・決算日と、
信用残 (#612) の買残・売残・買い方の平均建値・評価損益率を、手書きの SVG で描く。
中身 (期間・移動平均・出来高) は stage_llm.render_chart の LLM 用画像とそろえる。
yfinance の週足が足りない銘柄は、日次バッチが取得済みの株探の週足・日足を使う。

凡例とホバー (マウスを乗せた週の値) は、ページ側の JS が埋め込みの JSON から書く。
"""

import html
import math
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from jinja2.utils import htmlsafe_json_dumps

MIN_WEEKS = 10
# 株探で描く銘柄の確認済み分割 (権利落日) と、無配実績・予想を確認した期間。
# 418A: https://www.taisyaku.jp/media/20251117_bunkatsuseisunago.pdf
# https://fs2.magicalir.net/tdnet/2026/418A/20261014550359.pdf
KABUTAN_VERIFIED_ACTIONS = {
    "418A": {
        "splits": {"2025-11-27": 2.0},
        "dividend_free": (date(2025, 10, 7), date(2026, 11, 30)),
    },
}
MA_WINDOWS = (10, 30, 40)
MA_COLORS = {10: "#e90", 30: "#090", 40: "#909"}
UP_COLOR, DOWN_COLOR = "#d33", "#27c"  # LLM 用の絵と同じ
BUY_COLOR, SELL_COLOR, RATE_COLOR = "#c0392b", "#2c6fa0", "#b8860b"
RS_COLOR = "#1976d2"
RS_HIGH_WEEKS = 52  # RSライン の新高値を見る期間 (MarketSmith の青い点と同じ52週)
RS_BAND = (0.68, 0.97)  # RSライン を置く、価格の段の中の縦の範囲 (上からの割合)

# 段の配置 (viewBox の座標)。高さは 価格:出来高:信用 = 3:1:1
W = 760
LEFT, RIGHT = 50, 62
TOP, GAP, AXIS_H = 6, 8, 18
PRICE_H, VOL_H, CREDIT_H = 276, 92, 92
H = TOP + PRICE_H + GAP + VOL_H + GAP + CREDIT_H + AXIS_H


# ===========================================
# データ

def _num(x) -> float:
    return float(str(x).replace(",", ""))


def _read_weekly_bars(code_s: str) -> List[Dict[str, Any]]:
    """週足キャッシュを古い順の [{date, o, h, l, c, v}] で返す。無ければ空。"""
    import price

    _, rows = price._load_yfinance_cache(price.YFINANCE_WEEKLY_CACHE_FNAME % code_s)
    bars = []
    for r in reversed(rows or []):
        try:
            d = price.parse_date_str(str(r[0]))
            if d is None:
                continue
            bars.append({"date": d, "o": _num(r[1]), "h": _num(r[2]), "l": _num(r[3]),
                         "c": _num(r[4]), "v": _num(r[7])})
        except (IndexError, ValueError, TypeError):
            continue
    return bars


def read_daily_bars(code_s: str) -> Dict[date, Dict[str, float]]:
    """日足キャッシュから、価格日までの OHLC と出来高を読む。"""
    import price

    _, rows = price._load_yfinance_cache(price.YFINANCE_CACHE_FNAME % code_s)
    return _read_dated_bars(rows or [], volume_index=5)


def _read_dated_bars(rows, volume_index: int) -> Dict[date, Dict[str, float]]:
    """価格日までの有効な OHLC と出来高を日付で引けるようにする。"""
    import price
    from ks_util import get_price_day

    price_day = get_price_day(datetime.now())
    bars = {}
    for row in rows:
        try:
            d = price.parse_date_str(str(row[0]))
            o, h, l, c = map(_num, row[1:5])
            v = _num(row[volume_index])
        except (IndexError, ValueError, TypeError):
            continue
        if (d is not None and d <= price_day and all(math.isfinite(x) for x in (o, h, l, c, v))
                and l > 0 and l <= min(o, c) <= max(o, c) <= h and v >= 0):
            bars[d] = {"o": o, "h": h, "l": l, "c": c, "v": v}
    return bars


def _read_cached_html(path: str) -> str:
    """日次バッチが書いた株探HTMLだけを読む。"""
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _read_kabutan_weekly_bars(code_s: str) -> List[Dict[str, Any]]:
    """株探週足を古い順に並べ、株探の価格日を保持して週の座標を月曜にそろえる。"""
    import price

    pages = [_read_cached_html(price.PRICE_FNAME_KABUTAN % (code_s, page)) for page in (1, 2)]
    rows = price.extract_kabutan_weekly_rows(pages)
    by_week = {}
    for day, bar in sorted(_read_dated_bars(rows, volume_index=7).items()):
        monday = day - timedelta(days=day.weekday())
        by_week[monday] = {**bar, "date": monday, "through": day}
    return list(by_week.values())


def weeks_from_daily(daily: Dict[date, Dict[str, float]], last_week: date) -> List[Dict[str, Any]]:
    """週足キャッシュより新しい営業日を週ごとにまとめる。"""
    weeks: Dict[date, Dict[str, Any]] = {}
    for day, bar in sorted(daily.items()):
        monday = day - timedelta(days=day.weekday())
        if monday <= last_week:
            continue
        week = weeks.get(monday)
        if week is None:
            weeks[monday] = {**bar, "date": monday, "through": day}
        else:
            week.update(h=max(week["h"], bar["h"]), l=min(week["l"], bar["l"]),
                        c=bar["c"], v=week["v"] + bar["v"], through=day)
    return list(weeks.values())


def _moving_average(closes: List[float], w: int) -> List[Optional[float]]:
    """stage_llm.render_chart の ma(w) と同じ単純移動平均。本数が足りない週は None。"""
    return [sum(closes[j - w + 1:j + 1]) / w if j >= w - 1 else None for j in range(len(closes))]


def _week_key(d: date) -> tuple:
    return tuple(d.isocalendar()[:2])


def _rs_series(bars: List[Dict[str, Any]]) -> List[Optional[float]]:
    """週足の RSライン (issue #624)。銘柄の終値 ÷ TOPIX連動ETF の終値を、同じ ISO 週どうしで割る。

    銘柄は yfinance の配当調整済み週足または無配を確認した株探週足。ETF のキャッシュが無い週は None。
    """
    import price

    topix = {_week_key(b["date"]): b["c"] for b in _read_weekly_bars(price.TOPIX_WEEKLY_CODE)}
    out = []
    for b in bars:
        t = topix.get(_week_key(b["date"]))
        out.append(b["c"] / t if t else None)
    return out


def _rs_highs(rs: List[Optional[float]]) -> List[bool]:
    """直前 RS_HIGH_WEEKS 週の RSライン の最大以上を付けた週。直前に値が全部そろう週だけ判定する。"""
    out = []
    for i, v in enumerate(rs):
        prior = rs[i - RS_HIGH_WEEKS:i] if i >= RS_HIGH_WEEKS else []
        out.append(v is not None and len(prior) == RS_HIGH_WEEKS
                   and None not in prior and v >= max(prior))
    return out


def build_weekly_chart_data(code_s: str) -> Optional[Dict[str, Any]]:
    """チャート1銘柄分のデータ。週足が MIN_WEEKS 本に満たなければ None。

    評価損益率は信用残と同じ日の終値でしか計算しない (#612 の定義)。終値は kabutan 日次 (配当未調整)、
    日足キャッシュ、週足キャッシュの終値をその週の金曜に当てたもの (金曜が休日の週は欠ける) の順。
    """
    import credit_history
    import portfolio_shelve
    import price
    from webapp.helpers import _episode_kessan_events

    bars = _read_weekly_bars(code_s)
    use_kabutan = len(bars) < MIN_WEEKS
    if use_kabutan:
        bars = _read_kabutan_weekly_bars(code_s)
    if len(bars) < MIN_WEEKS:
        return None
    if use_kabutan:
        page = _read_cached_html(price.PRICE_D_FNAME_KABUTAN % (code_s, 1))
        daily_bars = _read_dated_bars(price.extract_kabutan_daily_rows(page), volume_index=7)
    else:
        daily_bars = read_daily_bars(code_s)
    last_week = _week_key(bars[-1]["date"])
    newer_bars = weeks_from_daily(daily_bars, bars[-1]["date"])
    if use_kabutan:
        last_bar = bars[-1]
        through = last_bar["through"]
        # 株探の週足に集計済みの日を除き、同じ週の後続の日足だけを足す。
        later_days = {d: b for d, b in daily_bars.items() if d > through and _week_key(d) == last_week}
        if later_days:
            extended = weeks_from_daily({through: last_bar, **later_days}, last_bar["date"] - timedelta(days=7))
            bars = bars[:-1]
            newer_bars = extended + newer_bars
    actions = KABUTAN_VERIFIED_ACTIONS.get(code_s) if use_kabutan else None
    if not use_kabutan:
        rs = _rs_series(bars)
    elif actions:
        start, end = actions["dividend_free"]
        rs = [value if start <= bar["through"] <= end else None
              for bar, value in zip(bars, _rs_series(bars))]
    else:
        rs = [None] * len(bars)
    rs += [None] * len(newer_bars)
    bars = bars + newer_bars
    closes = [b["c"] for b in bars]
    mas = {w: _moving_average(closes, w) for w in MA_WINDOWS}
    rs_highs = _rs_highs(rs)

    if use_kabutan and not actions:
        splits = None
        credit = credit_history.weekly_rows(
            credit_history.load_kabutan(code_s), credit_history.load_jpx_daily(code_s), {}, []
        )
    else:
        if actions:
            split_by_date = dict(actions["splits"])
            split_by_date.update({e["ex_date"]: e["ratio"] for e in portfolio_shelve.get_split_adjustments(code_s)})
            splits = sorted(split_by_date.items())
            weekly_closes = {b["through"].isoformat(): b["c"] for b in bars}
        else:
            splits = price.load_weekly_splits(code_s)
            weekly_closes = {(b["date"] + timedelta(days=4)).isoformat(): b["c"]
                             for b in bars if "through" not in b}
        daily = {d.isoformat(): b["c"] for d, b in daily_bars.items()}
        credit = credit_history.chart_rows(code_s, daily, splits or [], weekly_closes)
    credit_by_week = {_week_key(date.fromisoformat(r["date"])): r for r in credit}

    weeks = []
    for i, b in enumerate(bars):
        cr = credit_by_week.get(_week_key(b["date"])) or {}
        weeks.append({
            "date": b["date"].isoformat(), "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b["v"],
            **{"ma%d" % w: mas[w][i] for w in MA_WINDOWS},
            "buy": cr.get("buy_shares"), "sell": cr.get("sell_shares"), "ratio": cr.get("ratio"),
            "credit_date": cr.get("date") if use_kabutan else None,
            "avg_cost": None if use_kabutan and splits is None else cr.get("avg_cost"),
            "eval_rate": cr.get("eval_rate"),
            "rs": rs[i], "rs_high": rs_highs[i],
            "through": b["through"].isoformat() if "through" in b else None,
        })

    # 信用残の集計日を週足の価格日と区別して表示する。
    latest: Dict[str, Any] = {}
    if credit and _week_key(date.fromisoformat(credit[-1]["date"])) > last_week:
        cr = credit[-1]
        latest.update({"credit_date": cr["date"], "buy": cr["buy_shares"], "sell": cr["sell_shares"],
                       "ratio": cr["ratio"], "eval_rate": cr["eval_rate"]})

    return {
        "code_s": code_s,
        "weeks": weeks,
        "kessan": _episode_kessan_events(code_s, bars[0]["date"], bars[-1]["date"]),
        "latest": latest or None,
        "splits_known": splits is not None,
        "use_kabutan": use_kabutan,
    }


# ===========================================
# SVG

def _f(v: float) -> str:
    return "%.1f" % v


def _log_ticks(lo: float, hi: float) -> List[float]:
    """対数目盛の切りのいい値。1・2・5 系列で3本に満たなければ細かくする (8本まで)。"""
    e0, e1 = math.floor(math.log10(lo)) - 1, math.ceil(math.log10(hi))
    for mantissas, shift in (((1, 2, 5), 0), (tuple(range(1, 10)), 0), (tuple(range(10, 100)), -1)):
        ticks = sorted({m * 10 ** (e + shift) for e in range(e0, e1 + 1) for m in mantissas})
        ticks = [t for t in ticks if lo <= t <= hi]
        if len(ticks) >= 3:
            step = math.ceil(len(ticks) / 8)
            return ticks[::step]
    return [lo, hi]


def _shares_label(v: float) -> str:
    if v >= 1e8:
        return "%.1f億" % (v / 1e8)
    return "{:,.0f}万".format(v / 1e4)


def _polyline(points: List[Optional[tuple]], color: str, width: float = 1.3, dash: str = "") -> str:
    """値の無い点は飛ばして、残りの点をつなぐ。"""
    pts = [p for p in points if p is not None]
    if len(pts) < 2:
        return ""
    attr = ' stroke-dasharray="%s"' % dash if dash else ""
    return '<polyline fill="none" stroke="%s" stroke-width="%s"%s points="%s"/>' % (
        color, width, attr, " ".join("%s,%s" % (_f(x), _f(y)) for x, y in pts))


def _credit_label(weeks: List[Dict[str, Any]]) -> str:
    """信用の段の見出し。記録が無い・途中から始まる銘柄を、少ない・問題ないと読み違えないため (issue #624)。"""
    first = next((w for w in weeks if w["buy"] is not None or w["sell"] is not None), None)
    if first is None:
        return "信用残の記録なし"
    if first is weeks[0]:
        return "信用残"
    d = date.fromisoformat(first["date"]) + timedelta(days=4)  # 凡例と同じく週末 (金曜) の日付で出す
    return "信用残 %d/%d〜" % (d.month, d.day)


def render_weekly_chart_html(data: Optional[Dict[str, Any]]) -> str:
    """SVG と、凡例・ホバー用の JSON をまとめた HTML 断片を返す。"""
    if not data:
        return '<div class="wk-note">週足のデータがありません。</div>'
    weeks = data["weeks"]
    n = len(weeks)
    plot_w = W - LEFT - RIGHT
    step = plot_w / n
    xs = [LEFT + (i + 0.5) * step for i in range(n)]
    price_top = TOP
    vol_top = price_top + PRICE_H + GAP
    credit_top = vol_top + VOL_H + GAP
    out = []

    # ---- 価格の段 (対数目盛)
    values = [w["h"] for w in weeks] + [w["l"] for w in weeks] + [
        w[k] for w in weeks for k in ("ma10", "ma30", "ma40", "avg_cost") if w[k]]
    notes = []
    if data.get("use_kabutan"):
        end = weeks[-1]["through"]
        notes.append(f'株探 · {len(weeks)}週（{weeks[0]["through"]}〜{end}）')
    stage = data.get("stage_llm")
    if stage:
        friday = date.fromisoformat(stage["week"]) + timedelta(days=4)
        notes.append(f'LLM {html.escape(stage["stage"])}（{friday.month}/{friday.day}終了週の判定）')
    recovery = data.get("recovery")
    recovery_idx = None
    if recovery and isinstance(recovery.get("ma_value"), (int, float)) and recovery["ma_value"] > 0:
        day = date.fromisoformat(recovery["date"])
        monday = (day - timedelta(days=day.weekday())).isoformat()
        recovery_idx = next((i for i, w in enumerate(weeks) if w["date"] == monday), None)
        line = f'{day.month}/{day.day} MA回復の基準 {recovery["ma_value"]:,.0f}円'
        if recovery.get("ma_label"):
            line += f'（{html.escape(recovery["ma_label"])}）'
        if isinstance(recovery.get("close"), (int, float)):
            line += f'（当日終値 {recovery["close"]:,.0f}円）'
        notes.append(line)
        if recovery_idx is not None:
            values.append(recovery["ma_value"])
    lo, hi = min(v for v in values if v > 0), max(values)
    span = math.log(hi) - math.log(lo) or 1.0
    lo_l, hi_l = math.log(lo) - span * 0.03, math.log(hi) + span * 0.03

    def py(v):
        return price_top + (hi_l - math.log(v)) / (hi_l - lo_l) * PRICE_H

    out.append('<rect x="%d" y="%d" width="%d" height="%d" fill="#fff" stroke="#ccc"/>' % (
        LEFT, price_top, plot_w, PRICE_H))
    for t in _log_ticks(math.exp(lo_l), math.exp(hi_l)):
        y = py(t)
        out.append('<line x1="%d" x2="%d" y1="%s" y2="%s" stroke="#eee"/>' % (LEFT, W - RIGHT, _f(y), _f(y)))
        out.append('<text x="%d" y="%s" font-size="10" fill="#555">%s</text>' % (
            W - RIGHT + 4, _f(y + 3), "{:,.0f}".format(t)))
    for ev in data["kessan"]:
        idx = next((i for i, w in enumerate(weeks) if w["date"] == ev["bar"].isoformat()), None)
        if idx is None:
            continue
        x = xs[idx]
        out.append('<g><title>%s</title><line x1="%s" x2="%s" y1="%d" y2="%d" stroke="#999" '
                   'stroke-dasharray="2,3"/><text x="%s" y="%d" font-size="10" fill="%s" '
                   'text-anchor="middle">%s</text></g>' % (
                       html.escape(ev["title"]), _f(x), _f(x), price_top, price_top + PRICE_H,
                       _f(x), price_top + PRICE_H - 3, ev["color"], html.escape(ev["label"])))
    body_w = max(step * 0.6, 1.0)
    for x, w in zip(xs, weeks):
        col = UP_COLOR if w["c"] >= w["o"] else DOWN_COLOR
        top_y, bot_y = py(max(w["o"], w["c"])), py(min(w["o"], w["c"]))
        out.append('<line x1="%s" x2="%s" y1="%s" y2="%s" stroke="%s" stroke-width="0.8"/>' % (
            _f(x), _f(x), _f(py(w["h"])), _f(py(w["l"])), col))
        out.append('<rect x="%s" y="%s" width="%s" height="%s" fill="%s"/>' % (
            _f(x - body_w / 2), _f(top_y), _f(body_w), _f(max(bot_y - top_y, 0.8)), col))
    for win in MA_WINDOWS:
        out.append(_polyline([(x, py(w["ma%d" % win])) if w["ma%d" % win] else None
                              for x, w in zip(xs, weeks)], MA_COLORS[win]))
    out.append(_polyline([(x, py(w["avg_cost"])) if w["avg_cost"] else None
                          for x, w in zip(xs, weeks)], "#333", 1.4, "4,3"))
    if recovery_idx is not None:
        y = _f(py(recovery["ma_value"]))
        x = xs[recovery_idx]
        out.append('<line class="wk-recovery-line" x1="%s" x2="%s" y1="%s" y2="%s" '
                   'stroke="#333" stroke-dasharray="3,2"><title>MA回復の基準</title></line>' %
                   (_f(max(LEFT, x - 12)), _f(min(W - RIGHT, x + 12)), y, y))
    # RSライン: 価格の段の下の帯に、最小〜最大を線形で当てる (形を見る線なので目盛りは付けない)
    rs_vals = [w["rs"] for w in weeks if w.get("rs") is not None]
    if len(rs_vals) >= 2:
        r_lo, r_hi = min(rs_vals), max(rs_vals)
        band_top, band_bot = price_top + PRICE_H * RS_BAND[0], price_top + PRICE_H * RS_BAND[1]

        def rsy(v):
            return band_bot - ((v - r_lo) / (r_hi - r_lo) if r_hi > r_lo else 0.5) * (band_bot - band_top)

        out.append('<g class="wk-rs"><title>RSライン (対TOPIX、青い点は52週新高値)</title>%s' % _polyline(
            [(x, rsy(w["rs"])) if w.get("rs") is not None else None for x, w in zip(xs, weeks)],
            RS_COLOR, 1.1).replace("<polyline", '<polyline stroke-opacity="0.7"'))
        for x, w in zip(xs, weeks):
            if w.get("rs_high"):
                out.append('<circle cx="%s" cy="%s" r="3" fill="%s"/>' % (_f(x), _f(rsy(w["rs"])), RS_COLOR))
        out.append('</g>')
    # 右の軸に最新の終値の札
    last = weeks[-1]
    tag_y = py(last["c"])
    tag_col = UP_COLOR if last["c"] >= last["o"] else DOWN_COLOR
    out.append('<rect x="%d" y="%s" width="%d" height="14" rx="2" fill="%s"/>' % (
        W - RIGHT + 1, _f(tag_y - 7), RIGHT - 3, tag_col))
    out.append('<text x="%d" y="%s" font-size="10" fill="#fff" font-weight="bold">%s</text>' % (
        W - RIGHT + 4, _f(tag_y + 3.5), "{:,.0f}".format(last["c"])))

    # ---- 出来高の段
    vmax = max(w["v"] for w in weeks) or 1.0
    out.append('<rect x="%d" y="%d" width="%d" height="%d" fill="#fff" stroke="#ccc"/>' % (
        LEFT, vol_top, plot_w, VOL_H))
    out.append('<text x="%d" y="%d" font-size="10" fill="#777">出来高</text>' % (LEFT + 4, vol_top + 12))
    out.append('<text x="%d" y="%d" font-size="10" fill="#555">%s</text>' % (
        W - RIGHT + 4, vol_top + 10, _shares_label(vmax)))
    for x, w in zip(xs, weeks):
        hgt = w["v"] / vmax * (VOL_H - 2)
        col = UP_COLOR if w["c"] >= w["o"] else DOWN_COLOR
        out.append('<rect x="%s" y="%s" width="%s" height="%s" fill="%s" opacity="0.7"/>' % (
            _f(x - body_w / 2), _f(vol_top + VOL_H - hgt), _f(body_w), _f(hgt), col))

    # ---- 信用の段 (左に株数、右に評価損益率の%)
    out.append('<rect x="%d" y="%d" width="%d" height="%d" fill="#fff" stroke="#ccc"/>' % (
        LEFT, credit_top, plot_w, CREDIT_H))
    out.append('<text x="%d" y="%d" font-size="10" fill="#777">%s</text>' % (
        LEFT + 4, credit_top + 12, _credit_label(weeks)))
    shares = [w[k] for w in weeks for k in ("buy", "sell") if w[k] is not None]
    if shares:
        smax = max(shares) * 1.08 or 1.0

        def sy(v):
            return credit_top + CREDIT_H - v / smax * CREDIT_H

        for frac in (0.5, 1.0):
            y = sy(smax * frac / 1.08)
            out.append('<text x="%d" y="%s" font-size="9" fill="#555" text-anchor="end">%s</text>' % (
                LEFT - 3, _f(y + 3), _shares_label(smax * frac / 1.08)))
        out.append(_polyline([(x, sy(w["buy"])) if w["buy"] is not None else None
                              for x, w in zip(xs, weeks)], BUY_COLOR))
        out.append(_polyline([(x, sy(w["sell"])) if w["sell"] is not None else None
                              for x, w in zip(xs, weeks)], SELL_COLOR))
    rates = [w["eval_rate"] for w in weeks if w["eval_rate"] is not None]
    if rates:
        r_lo = min(math.floor(min(rates) / 0.2) * 0.2, -0.2)
        r_hi = max(math.ceil(max(rates) / 0.2) * 0.2, 0.0)

        def ry(v):
            return credit_top + (r_hi - v) / (r_hi - r_lo) * CREDIT_H

        t = r_lo
        while t <= r_hi + 1e-9:
            y = ry(t)
            out.append('<line x1="%d" x2="%d" y1="%s" y2="%s" stroke="%s" stroke-opacity="0.25"/>' % (
                LEFT, W - RIGHT, _f(y), _f(y), RATE_COLOR))
            out.append('<text x="%d" y="%s" font-size="9" fill="%s">%s</text>' % (
                W - RIGHT + 4, _f(y + 3), RATE_COLOR, "0%" if abs(t) < 1e-9 else "%+.0f%%" % (t * 100)))
            t += 0.2
        out.append(_polyline([(x, ry(w["eval_rate"])) if w["eval_rate"] is not None else None
                              for x, w in zip(xs, weeks)], RATE_COLOR, 1.6))

    # ---- 横軸 (月。1月だけ年を付ける)
    axis_y = credit_top + CREDIT_H + 13
    prev_month, last_x = None, -99.0
    for x, w in zip(xs, weeks):
        d = date.fromisoformat(w["date"])
        if d.month != prev_month and prev_month is not None and x - last_x >= 34:
            label = "%d/1" % d.year if d.month == 1 else "%d月" % d.month
            out.append('<text x="%s" y="%d" font-size="10" fill="#555" text-anchor="middle">%s</text>' % (
                _f(x), axis_y, label))
            last_x = x
        prev_month = d.month

    # ---- ホバー: 縦の補助線と、全段を覆う透明な面
    out.append('<line class="wk-cursor" x1="0" x2="0" y1="%d" y2="%d" stroke="#888" '
               'stroke-width="0.8" visibility="hidden"/>' % (TOP, credit_top + CREDIT_H))
    out.append('<rect class="wk-hover" x="%d" y="%d" width="%d" height="%d" fill="transparent"/>' % (
        LEFT, TOP, plot_w, credit_top + CREDIT_H - TOP))

    svg = ('<svg class="wk-svg" viewBox="0 0 %d %d" data-left="%d" data-step="%s" '
           'preserveAspectRatio="xMidYMid meet" xmlns="http://www.w3.org/2000/svg">%s</svg>') % (
        W, H, LEFT, "%.4f" % step, "".join(out))
    payload = {"weeks": weeks, "latest": data["latest"], "splits_known": data["splits_known"]}
    meta = "".join(f'<div class="wk-latest">{note}</div>' for note in notes)
    return ('<div class="wk-legend"></div>%s%s<script type="application/json" class="wk-data">%s</script>'
            % (meta, svg, htmlsafe_json_dumps(payload)))
