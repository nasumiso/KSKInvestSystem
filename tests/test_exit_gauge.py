"""出口ゲージの数値・描画・既存判定との接続を検証する。"""

import xml.etree.ElementTree as ET
import re

import pytest

from exit_line import evaluate_exit_signal, exit_line_values
from webapp import helpers


@pytest.mark.parametrize("stop,ma,expected_kinds", [
    (100, None, ["stop"]), (None, 100, ["ma"]), (100, 100, ["stop", "ma"]),
    (None, None, []), (0, float("nan"), []), (True, float("inf"), []),
])
def test_gauge_tracks(stop, ma, expected_kinds):
    payload = helpers.exit_line_gauge_svg({
        "close": 100, "stop_loss_line": stop, "ma_value": ma, "ma_label": "日足50MA",
    }, "防", "<理由>&")
    if not expected_kinds:
        assert payload == {"svg": "", "tooltip": "<理由>&"}
        return
    root = ET.fromstring(payload["svg"])
    assert (root.get("width"), root.get("height")) == ("40", "14")
    markers = [p for p in root.findall("{*}path") if "exit-gauge-marker" in p.get("class", "").split()]
    coords = [re.fullmatch(r"M([\d.]+) (\d+)V\d+", p.get("d")).groups() for p in markers]
    assert [p.get("class").split()[1] for p in markers] == expected_kinds
    assert all((float(x), y) == (10.5, "0") for x, y in coords)
    if "stop" in expected_kinds:
        assert next(p for p in markers if "stop" in p.get("class", "").split()).get("stroke-dasharray") == "2,2"
    if "ma" in expected_kinds:
        assert next(p for p in markers if "ma" in p.get("class", "").split()).get("stroke-dasharray") is None
    # halo と縦線に加えて乖離0%の基準線1本
    baseline = [p for p in root.findall("{*}path") if p.get("class") == "exit-gauge-baseline"]
    assert len(baseline) == 1
    assert re.fullmatch(r"M10.50 0V\d+", baseline[0].get("d"))
    assert len(root.findall("{*}path")) == len(markers) * 2 + 1
    assert root.find("{*}title").text == payload["tooltip"]
    assert "(+0.0%)" in payload["tooltip"]
    assert "<理由>" not in payload["svg"]


@pytest.mark.parametrize("close,x,pct", [
    (50, 1, "-50.0%"),        # 下方クリップ(左端 -8.33% 未満)
    (95, 4.8, "-5.0%"),       # 防衛ライン割れは左側25%に圧縮される
    (100, 10.5, "+0.0%"),     # 乖離0% = 基準線位置
    (125, 39, "+25.0%"),      # 右端ちょうど
    (150, 39, "+50.0%"),      # 上方クリップ
])
def test_gauge_clips_marker_but_not_tooltip(close, x, pct):
    payload = helpers.exit_line_gauge_svg({"close": close, "stop_loss_line": 100})
    root = ET.fromstring(payload["svg"])
    marker = next(p for p in root.findall("{*}path") if "exit-gauge-marker" in p.get("class", "").split())
    assert float(re.fullmatch(r"M([\d.]+) \d+V\d+", marker.get("d")).group(1)) == x
    assert pct in payload["tooltip"]


@pytest.mark.parametrize("kind,window", [("day", 50), ("week", 30), ("week", 40)])
@pytest.mark.parametrize("state,violation,level", [
    ({}, {}, None), ({"triggered": True}, {}, "防歴"),
    ({}, {"pending": True}, "防予"), ({}, {"confirmed": True}, "防"),
])
def test_values_available_without_changing_signal(kind, window, state, violation, level):
    rule = {"ma_kind": kind, "ma_window": window}
    key = "ma50_violation" if kind == "day" else f"wma{window}_violation"
    stock = {"price_log": [("2026-09-04", 110)], key: {"ma_value": 100, **violation}}
    position = {"stop_loss_line": 90}
    signal = evaluate_exit_signal(rule, stock, position, state)
    assert (signal["level"] if signal else None) == level
    values = exit_line_values(rule, stock, position)
    payload = helpers.exit_line_gauge_svg(values, level or "")
    assert "損切りライン 90 (+22.2%)" in payload["tooltip"]
    assert f"{'日足' if kind == 'day' else '週足'}{window}MA 100 (+10.0%)" in payload["tooltip"]


@pytest.mark.parametrize("close", [None, 0, -1, True, float("nan"), float("inf")])
def test_missing_close_hides_gauge(close):
    assert helpers.exit_line_gauge_svg({"close": close, "stop_loss_line": 100})["svg"] == ""


@pytest.mark.parametrize("a_day_date,close,violation_flags,expected_level,expected_reasons", [
    # 保有開始日より前にMA割れ → MA割れ・予兆は無視、損切り未達なら None
    ("2026-11-20", 95, {"confirmed": True}, None, []),
    ("2026-11-20", 95, {"pending": True}, None, []),
    # 保有開始日より前にMA割れでも、損切りライン割れは「防」が鳴る
    ("2026-11-20", 85, {"confirmed": True}, "防", ["損切りライン割れ"]),
    # データ期間中ずっとMA下 (a_day_date=None) → MA割れは無視
    (None, 95, {"pending": True}, None, []),
    # 保有中に MA 割れ確定の防を記録し、回復しないまま A日が日足の取得期間から外れた → 防を続ける
    (None, 95, {"breached": True, "pending": True, "state": "ma_break"}, "防", ["日足50MA割れ確定"]),
    # 記録の後に回復していれば MA 割れは無視し、履歴だけ残る
    (None, 95, {"breached": True, "pending": True, "state": "recovered"}, "防歴", []),
    # 保有開始日以降のMA割れ → 通常通り「防」/「防予」が鳴る
    ("2026-11-30", 95, {"confirmed": True}, "防", ["日足50MA割れ確定"]),
    ("2026-12-05", 95, {"pending": True}, "防予", ["日足50MA割れ予兆"]),
    # 旧データ (a_day_date キーなし) → 後方互換で通常判定
    ("__omit__", 95, {"confirmed": True}, "防", ["日足50MA割れ確定"]),
])
def test_ma_violation_ignored_when_entered_below_ma(
    a_day_date, close, violation_flags, expected_level, expected_reasons,
):
    rule = {"ma_kind": "day", "ma_window": 50, "stop_loss_pct": 10}
    violation_flags = dict(violation_flags)
    state_kind = violation_flags.pop("state", None)
    violation = {"ma_value": 100, **violation_flags}
    if a_day_date != "__omit__":
        violation["a_day_date"] = a_day_date
    stock = {"price_log": [("2026-12-01", close)], "ma50_violation": violation}
    position = {"stop_loss_line": 90, "hold_started_at": "2026-11-30"}
    state = {}
    if state_kind:
        state = {"triggered": True, "events": [
            {"level": "防", "date": "2026-09-01", "reasons": ["日足50MA割れ確定"]}]}
    if state_kind == "recovered":
        state["recoveries"] = [{"date": "2026-09-10", "close": 105, "ma_value": 100}]
    signal = evaluate_exit_signal(rule, stock, position, state)
    assert (signal["level"] if signal else None) == expected_level
    assert (signal["reasons"] if signal else []) == expected_reasons
