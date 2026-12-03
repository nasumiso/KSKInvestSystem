"""出口ラインの純粋計算ロジック (issue #386)。"""

from math import isfinite
from typing import Any, Callable, Dict, List, Optional


def is_valid_ma_recovery(recovery: Any) -> bool:
    """日付と価格が揃い、終値が正の MA を上回る回復記録か判定する。"""
    if not isinstance(recovery, dict) or not recovery.get("date"):
        return False
    close, ma = recovery.get("close"), recovery.get("ma_value")
    return (
        isinstance(close, (int, float)) and isinstance(ma, (int, float))
        and not isinstance(close, bool) and not isinstance(ma, bool)
        and isfinite(close) and isfinite(ma) and close > ma > 0
    )


def calc_sma_at(closes: List[float], window: int, index: int = 0) -> Optional[float]:
    """新しい日が先頭の終値列から index 日の単純移動平均を返す。"""
    if window <= 0 or index < 0 or len(closes) < index + window:
        return None
    values = closes[index:index + window]
    if not values:
        return None
    return sum(values) / window


def calc_ma_violation(
    closes: List[float],
    lows: List[Optional[float]],
    ma_at: Callable[[int], Optional[float]],
    dates: Optional[List[Optional[str]]] = None,
) -> Dict[str, Any]:
    """MA 割れと A日安値割れの確認状態を返す。

    終値列・安値列はいずれも新しい日が先頭。終値が MA を割った最初の日を
    A日とし、その後の安値が A日安値を下回ったときだけ confirmed とする。
    dates (YYYY-MM-DD、新しい日が先頭) を渡すと、A日の日付を a_day_date に格納する。
    """
    result: Dict[str, Any] = {
        "breached": False,
        "pending": False,
        "confirmed": False,
        "ma_value": None,
        "a_day_low": None,
    }
    if dates is not None:
        result["a_day_date"] = None
    if not closes or not lows:
        return result
    ma0 = ma_at(0)
    if ma0 is None or ma0 == 0:
        return result
    result["ma_value"] = ma0
    if closes[0] >= ma0:
        return result
    result["breached"] = True

    a_day_idx = None
    for i, close in enumerate(closes):
        ma = ma_at(i)
        if ma is None:
            break
        if close >= ma:
            continue
        if i + 1 >= len(closes):
            break
        previous_ma = ma_at(i + 1)
        if previous_ma is not None and closes[i + 1] >= previous_ma:
            a_day_idx = i
            break
    if a_day_idx is None or a_day_idx >= len(lows):
        result["pending"] = True
        return result
    if dates is not None and a_day_idx < len(dates):
        result["a_day_date"] = dates[a_day_idx]
    a_day_low = lows[a_day_idx]
    if a_day_low is None:
        result["pending"] = True
        return result
    result["a_day_low"] = a_day_low
    for i in range(a_day_idx):
        low = lows[i]
        if low is not None and low < a_day_low:
            result["confirmed"] = True
            return result
    result["pending"] = True
    return result


def calc_stop_loss_line(
    exit_rule: Optional[Dict[str, Any]],
    fills: List[Dict[str, Any]],
    *,
    kind: Optional[str] = None,
    is_short: bool = False,
) -> Optional[float]:
    """約定を時系列再生し、買い増し条件を反映した損切りラインを求める。

    fills は **1エピソード分** を渡す (kind はそのエピソードの "現物"/"信用")。
    現物・信用をまたぐ銘柄は、エピソードごとに呼んで held_qty で加重平均する
    (_weighted_stop_loss_line)。銘柄全体の保有サイクルをマージして渡すと、
    決済済みの建玉の取得単価がラチェットに残り続ける。
    """
    if is_short or not isinstance(exit_rule, dict):
        return None
    stop_loss_pct = exit_rule.get("stop_loss_pct")
    if not isinstance(stop_loss_pct, (int, float)) or stop_loss_pct <= 0:
        return None
    allow_dca_lower = bool(exit_rule.get("allow_dca_lower"))
    held_qty = 0
    avg_cost = 0.0
    line = None
    # エピソード側で建玉を作る約定を同日中の返済・売却より先に正規化済み。
    # ここで seq 順に並べ直すと、その建玉順と残存原価が変わってしまう。
    for fill in fills:
        qty = fill.get("qty")
        price = fill.get("price")
        side = fill.get("side")
        trade_kind = fill.get("trade_kind") or ""
        if (not isinstance(qty, (int, float)) or isinstance(qty, bool) or qty <= 0
                or not isinstance(price, (int, float)) or price <= 0):
            continue
        if kind == "信用":
            is_open = side == "buy" and trade_kind.startswith("信用新規")
            is_close = side == "sell" or trade_kind == "現引"
        else:
            is_open = side == "buy" and not trade_kind.startswith("信用返済")
            is_close = side == "sell"
        if is_open:
            new_qty = held_qty + qty
            avg_cost = (avg_cost * held_qty + price * qty) / new_qty
            held_qty = new_qty
            candidate = avg_cost * (1 - float(stop_loss_pct) / 100)
            line = candidate if allow_dca_lower or line is None else max(line, candidate)
        elif is_close:
            held_qty = max(0, held_qty - qty)
    return round(line, 4) if line is not None and held_qty > 0 else None


def _exit_ma(exit_rule, stock):
    """戦略で指定されたMAの名称と既存の評価データを返す。"""
    kind, window = exit_rule.get("ma_kind"), exit_rule.get("ma_window")
    if kind == "day" and window == 50:
        return "日足50MA", stock.get("ma50_violation") or {}
    if kind == "week" and window in (30, 40):
        return f"週足{window}MA", stock.get(f"wma{window}_violation") or {}
    return "", {}


def exit_line_values(exit_rule, stock, position):
    """警告の有無に依存せず、表示用に現在の出口水準を返す。"""
    if not isinstance(exit_rule, dict):
        return {}
    latest = (stock.get("price_log") or [None])[0]
    close = latest[1] if isinstance(latest, (tuple, list)) and len(latest) >= 2 else None
    label, violation = _exit_ma(exit_rule, stock)
    return {
        "close": close,
        "stop_loss_line": position.get("stop_loss_line"),
        "ma_label": label,
        "ma_value": violation.get("ma_value") if isinstance(violation, dict) else None,
    }


def _is_ma_violation_for_position(
    violation: Any,
    position: Optional[Dict[str, Any]],
) -> bool:
    """保有開始後に起きた MA 割れか判定する。

    買った時点で既に MA の下にいた玉 (A日が保有開始日より前、またはデータ期間中ずっと MA 下) は
    MA 割れ・予兆を出さず、損切りラインのみで判定する (防衛ライン検証の前提と統一)。
    """
    if not isinstance(violation, dict):
        return False
    hold_started_at = (position or {}).get("hold_started_at")
    if not hold_started_at or "a_day_date" not in violation:
        return True
    a_day_date = violation.get("a_day_date")
    if not a_day_date:
        return False
    return str(a_day_date) >= str(hold_started_at)


def has_unrecovered_ma_break(state: Any, ma_label: str) -> bool:
    """最後の MA 回復より後に、MA 割れが確定した「防」があるか (issue #526)。

    損切りライン割れだけの防は数えない (MA の上に戻っても「回復」ではないため)。
    """
    if not ma_label or not isinstance(state, dict):
        return False
    last = max((str(r.get("date")) for r in state.get("recoveries") or []
                if is_valid_ma_recovery(r)), default="")
    return any(
        str(e.get("date") or "") > last and f"{ma_label}割れ確定" in (e.get("reasons") or [])
        for e in state.get("events") or [] if isinstance(e, dict)
    )


def _ma_break_beyond_window(violation: Any, ma_label: str, previous_state: Any) -> bool:
    """MA 割れ確定の防が続いたまま、A日が日足の取得期間 (3か月) から外れたか。

    A日が見つからない (a_day_date が空) だけでは「MA の下で買った玉」と区別できないため、
    このサイクルで回復していない MA 割れ確定の記録があるときだけ、確定のまま扱う。
    """
    return (
        isinstance(violation, dict) and bool(violation.get("breached"))
        and "a_day_date" in violation and not violation.get("a_day_date")
        and has_unrecovered_ma_break(previous_state, ma_label)
    )


def evaluate_exit_signal(
    exit_rule: Optional[Dict[str, Any]],
    stock: Dict[str, Any],
    position: Dict[str, Any],
    previous_state: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """防御シグナルを評価する。"""
    if not isinstance(exit_rule, dict):
        return None
    price_log = stock.get("price_log") or []
    if not price_log:
        return None
    latest = price_log[0]
    if not isinstance(latest, (tuple, list)) or len(latest) < 2:
        return None
    signal_date, close = latest[0], latest[1]
    if not isinstance(close, (int, float)):
        return None
    reasons = []
    stop_line = position.get("stop_loss_line")
    if isinstance(stop_line, (int, float)) and close < stop_line:
        reasons.append("損切りライン割れ")
    ma_label, violation = _exit_ma(exit_rule, stock)
    ma_active = _is_ma_violation_for_position(violation, position)
    if ma_active and violation.get("confirmed"):
        reasons.append(f"{ma_label}割れ確定")
    elif _ma_break_beyond_window(violation, ma_label, previous_state):
        reasons.append(f"{ma_label}割れ確定")
    if reasons:
        return {"level": "防", "date": str(signal_date), "close": close, "reasons": reasons,
                "stop_loss_line": stop_line, "ma_value": violation.get("ma_value") if isinstance(violation, dict) else None}
    if ma_active and violation.get("pending"):
        return {"level": "防予", "date": str(signal_date), "close": close,
                "reasons": [f"{ma_label}割れ予兆"], "stop_loss_line": stop_line,
                "ma_value": violation.get("ma_value")}
    if isinstance(previous_state, dict) and previous_state.get("triggered"):
        return {"level": "防歴", "date": str(signal_date), "close": close, "reasons": []}
    return None
