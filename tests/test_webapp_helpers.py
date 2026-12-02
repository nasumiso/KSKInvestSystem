"""webapp/helpers.py のテスト (tmp_path で一時DBを作成)"""

import csv
import datetime as _dt
import html
import os
from datetime import date

import pytest

import research_shelve as rs
from webapp import helpers
from webapp import trade_episodes


def test_stop_loss_replay_includes_sell_fill():
    """部分売却後の買い増しは買いだけの平均と異なる損切りラインになる。"""
    from exit_line import calc_stop_loss_line

    rule = {"stop_loss_pct": 10, "allow_dca_lower": True}
    full_fills = [
        {"trade_date": "2026-01-01", "seq": 1, "side": "buy", "qty": 100, "price": 100, "trade_kind": "現物"},
        {"trade_date": "2026-01-02", "seq": 2, "side": "sell", "qty": 50, "price": 110, "trade_kind": "現物"},
        {"trade_date": "2026-01-03", "seq": 3, "side": "buy", "qty": 50, "price": 80, "trade_kind": "現物"},
    ]
    buy_only = [full_fills[0], full_fills[2]]
    assert calc_stop_loss_line(rule, full_fills, kind="現物") == 81.0
    assert calc_stop_loss_line(rule, full_fills, kind="現物") != calc_stop_loss_line(rule, buy_only, kind="現物")


def test_margin_only_holding_can_calculate_defensive_line():
    """信用買い建玉だけでも防御ラインを数量加重で算出できる。"""
    episode = {
        "code_s": "4377", "kind": "信用", "episode_key": "4377|信用|2026-01-01|",
        "closed": False, "is_short": False, "split_suspect": False,
        "open_pl": {"held_qty": 100, "avg_cost": 1000.0},
        "fills": [{"trade_date": "2026-01-01", "seq": 1, "side": "buy", "qty": 100,
                   "price": 1000, "trade_kind": "信用新規"}],
    }
    position = helpers._build_exit_position_map([episode])["4377"]
    line = helpers._weighted_stop_loss_line(
        {"stop_loss_pct": 10, "allow_dca_lower": False}, position["episodes"]
    )
    assert position["held_qty"] == 100
    assert line == 900.0


@pytest.mark.parametrize(
    "status, trade_idea, price_log, expected_held",
    [
        ("1保", "中期", [("2026-11-02", 2345)], 900.0),   # 保有中は約定から損切りラインを出す
        ("3監", "中期", [("2026-11-02", 2345)], None),    # 監視は保有中の線を出さない
        ("1保", "夢枠", [("2026-11-02", 2345)], None),    # 損切り率なしの戦略は出さない
        ("1保", "中期", [], "no_dialog"),                  # 終値が無ければダイアログ自体を出さない
    ],
)
def test_build_stop_dialog_data(monkeypatch, status, trade_idea, price_log, expected_held):
    """逆指値ダイアログの値: 保有中の損切りラインは 1保 かつ損切り率ありの戦略だけ (issue #560)。"""
    episode = {
        "code_s": "4377", "kind": "現物", "episode_key": "4377|現物|2026-01-01|",
        "closed": False, "is_short": False, "split_suspect": False,
        "open_pl": {"held_qty": 100, "avg_cost": 1000.0},
        "fills": [{"trade_date": "2026-01-01", "seq": 1, "side": "buy", "qty": 100,
                   "price": 1000, "trade_kind": "現物"}],
    }
    monkeypatch.setattr(trade_episodes, "build_exit_episodes", lambda codes: [episode])
    trade_ideas = [
        {"name": "中期", "exit_rule": {"ma_kind": "day", "ma_window": 50, "stop_loss_pct": 10}},
        {"name": "夢枠", "exit_rule": {"ma_kind": None, "ma_window": None, "stop_loss_pct": None}},
    ]
    stock = {"price_log": price_log, "ma50_violation": {"ma_value": 2280.4}}
    record = {"code_s": "4377", "status": status, "memo": {"trade_idea": trade_idea}}

    data = helpers.build_stop_dialog_data("4377", "テスト", stock, record, trade_ideas)

    if expected_held == "no_dialog":
        assert data is None
        return
    assert data["held_stop_loss_line"] == expected_held
    assert data["current_strategy"] == trade_idea
    assert data["ma_values"]["day50"] == 2280.4


@pytest.mark.parametrize(
    "episodes, expected",
    [
        # 現物のみ
        ([("現物", "2026-04-21")], "2026-04-21"),
        # 現物保有中に信用建玉を追加 → 追加前と同じサイクル (PR #409 レビュー)
        ([("現物", "2026-04-21"), ("信用", "2026-04-22")], "2026-04-21"),
        # 最古以外を部分解消しても不変
        ([("現物", "2026-04-21"), ("信用", "2026-05-01")], "2026-04-21"),
        # 全解消して建て直すと新しいサイクルになる
        ([("現物", "2026-07-01")], "2026-07-01"),
    ],
)
def test_exit_cycle_id_survives_position_additions(episodes, expected):
    """建玉の追加・部分解消では防御履歴のサイクルを変えない。

    エピソードキーを連結していると、保有継続中でも建玉を1本足しただけで
    cycle_id が変わり「防歴」が消える (PR #409 レビュー)。
    """
    eps = [
        {"code_s": "402A", "kind": kind, "episode_key": f"402A|{kind}|{i}",
         "open_date": open_date, "closed": False, "is_short": False, "split_suspect": False,
         "open_pl": {"held_qty": 100, "avg_cost": 1000.0}, "fills": []}
        for i, (kind, open_date) in enumerate(episodes)
    ]
    assert helpers._build_exit_position_map(eps)["402A"]["cycle_id"] == expected


def test_exit_position_line_ignores_settled_episode_cost():
    """決済済みエピソードの取得単価を損切りラインに残さない。

    サイクル (cycle_id) は口座をまたいでも維持して防歴を切らさないが、
    損切りラインは未クローズエピソードだけで引く。両者をまとめて再生すると、
    決済済みの高値建玉がラチェットに残り、現在の建玉より高い線が出る
    (実例: 3496 は残玉 4,260円に対し 6,056円)。
    """
    closed_genbutsu = {
        "code_s": "4970", "kind": "現物", "closed": True, "is_short": False,
        "split_suspect": False, "open_date": "2026-04-21",
        "fills": [
            {"seq": 1, "trade_date": "2026-04-21", "side": "buy", "qty": 100,
             "price": 1000, "trade_kind": "現物"},
            {"seq": 3, "trade_date": "2026-04-23", "side": "sell", "qty": 100,
             "price": 900, "trade_kind": "現物"},
        ],
    }
    open_shinyo = {
        "code_s": "4970", "kind": "信用", "closed": False, "is_short": False,
        "split_suspect": False, "open_date": "2026-04-22",
        "open_pl": {"held_qty": 100, "avg_cost": 500.0},
        "fills": [{"seq": 2, "trade_date": "2026-04-22", "side": "buy", "qty": 100,
                   "price": 500, "trade_kind": "信用新規"}],
    }
    position = helpers._build_exit_position_map([closed_genbutsu, open_shinyo])["4970"]
    # 防歴の同一性は口座をまたいだ保有継続として維持する (PR #428)。
    assert position["cycle_id"] == "2026-04-21"
    # 線は未クローズの信用建玉 (500円) だけで引く。決済済み現物 (1,000円) を
    # 混ぜると 900円になり、現在の建単価より高い線になってしまう。
    assert helpers._weighted_stop_loss_line(
        {"stop_loss_pct": 10, "allow_dca_lower": False}, position["episodes"]
    ) == 450.0


def test_exit_position_ignores_genbiki_and_its_paired_sell():
    """現引で信用→現物へ振り替えた分の後続売却は、現引とペアで保有数計算から除く。

    現引 buy を無視するだけだと、振り替え後の現物 sell だけが減算されてしまい、
    まだ保有継続中の信用新規分まで cycle が途切れる (issue #414, 9337 相当)。
    """
    genbiki_closed = {
        "code_s": "9337", "kind": "現物", "closed": True, "is_short": False,
        "split_suspect": False, "open_date": "2026-08-07",
        "fills": [
            {"seq": 1, "trade_date": "2026-08-07", "side": "buy", "qty": 200,
             "price": 1700, "trade_kind": "現引"},
            {"seq": 3, "trade_date": "2026-08-12", "side": "sell", "qty": 200,
             "price": 1600, "trade_kind": "現物"},
        ],
    }
    open_shinyo = {
        "code_s": "9337", "kind": "信用", "closed": False, "is_short": False,
        "split_suspect": False, "open_date": "2026-08-07",
        "open_pl": {"held_qty": 200, "avg_cost": 1738.0},
        "fills": [{"seq": 2, "trade_date": "2026-08-07", "side": "buy", "qty": 200,
                   "price": 1738, "trade_kind": "信用新規"}],
    }
    position = helpers._build_exit_position_map([genbiki_closed, open_shinyo])["9337"]
    assert position["cycle_id"] == "2026-08-07"
    # 現引 buy と対応する現物 sell をペアで無視できないと残高が 0 になり、
    # サイクルが途切れて cycle_id が None に落ちる。
    started_at, cycle_fills = helpers._current_hold_cycle([genbiki_closed, open_shinyo])
    assert started_at == "2026-08-07"
    assert [f["trade_kind"] for f in cycle_fills] == ["信用新規"]


def test_stop_loss_line_stays_below_cost_after_long_hold_cycle():
    """長期サイクルで建て直しても、損切りラインが現在の建単価を上回らない (3496)。

    2025年の高値建玉を決済して安値で建て直しても、サイクルが途切れないと
    allow_dca_lower=False のラチェットが旧建単価の線を保持し続け、含み益中の
    銘柄に「防」が出ていた。
    """
    old_expensive = {
        "code_s": "3496", "kind": "信用", "closed": True, "is_short": False,
        "split_suspect": False, "open_date": "2025-06-10",
        "fills": [
            {"seq": 1, "trade_date": "2025-06-10", "side": "buy", "qty": 100,
             "price": 8470, "trade_kind": "信用新規"},
            {"seq": 2, "trade_date": "2025-12-25", "side": "sell", "qty": 100,
             "price": 5420, "trade_kind": "信用返済"},
        ],
    }
    current_cheap = {
        "code_s": "3496", "kind": "信用", "closed": False, "is_short": False,
        "split_suspect": False, "open_date": "2026-06-23",
        "open_pl": {"held_qty": 100, "avg_cost": 4140.0},
        "fills": [{"seq": 3, "trade_date": "2026-06-23", "side": "buy", "qty": 100,
                   "price": 4140, "trade_kind": "信用新規"}],
    }
    position = helpers._build_exit_position_map([old_expensive, current_cheap])["3496"]
    line = helpers._weighted_stop_loss_line(
        {"stop_loss_pct": 20, "allow_dca_lower": False}, position["episodes"]
    )
    assert line == 3312.0  # 4140 * 0.8。8470 由来の 6,776円を引きずらない
    assert line < position["avg_cost"]


def test_split_adjusted_float_holding_is_included_in_exit_position():
    """分割調整後にfloatとなる保有数量も建玉として防御ラインを算出する。"""
    episode = {
        "code_s": "4377", "kind": "現物", "episode_key": "4377|現物|2026-01-01|",
        "closed": False, "is_short": False, "split_suspect": False,
        "open_pl": {"held_qty": 200.0, "avg_cost": 500.0},
        "fills": [{"trade_date": "2026-01-01", "seq": 1, "side": "buy", "qty": 100,
                   "price": 1000, "trade_kind": "現物"}],
    }
    position = helpers._build_exit_position_map([episode])["4377"]
    assert position["held_qty"] == 200.0


def test_stop_loss_replay_accepts_split_adjusted_float_qty():
    """分割調整済みのfloat数量を損切りライン再生でも反映する。"""
    from exit_line import calc_stop_loss_line

    rule = {"stop_loss_pct": 10, "allow_dca_lower": False}
    fills = [{"trade_date": "2026-01-01", "seq": 1, "side": "buy", "qty": 200.0,
              "price": 500, "trade_kind": "現物"}]
    assert calc_stop_loss_line(rule, fills, kind="現物") == 450.0


def test_stop_loss_replay_preserves_episode_same_day_order():
    """同日中の建玉優先順を保ち、残存分の損切りラインを再生する。"""
    from exit_line import calc_stop_loss_line

    rule = {"stop_loss_pct": 10, "allow_dca_lower": True}
    fills = [
        {"trade_date": "2026-01-01", "seq": 1, "side": "buy", "qty": 100,
         "price": 1000, "trade_kind": "現物"},
        # エピソード正規化では、同日の買い増しを売却より先に処理する。
        {"trade_date": "2026-01-02", "seq": 2, "side": "buy", "qty": 100,
         "price": 800, "trade_kind": "現物"},
        {"trade_date": "2026-01-02", "seq": 1, "side": "sell", "qty": 100,
         "price": 900, "trade_kind": "現物"},
    ]
    assert calc_stop_loss_line(rule, fills, kind="現物") == 810.0


def test_summarize_hold_positions_matches_row_aggregation(monkeypatch, tmp_path):
    """バッチ用の軽量集計が WebApp 側の row ベース集計と一致する (issue #362)。

    運用比率の分子は 2 経路 (summarize_hold_positions / list_portfolio_with_indicators の
    position_value) で計算されるため、集計条件がずれたら気付けるようにする。
    """
    import portfolio_shelve as ps

    stocks = {
        "4377": {"price": 1000, "market": "東証Ｐ", "is_nikkei225": False},
        "285A": {"price": 500, "market": "東証Ｇ", "is_nikkei225": False},
        # price 欠損 / qty=0 は両経路とも除外される (除外条件のズレを検出する材料)
        "9999": {"price": None, "market": "東証Ｐ", "is_nikkei225": False},
        "6324": {"price": 700, "market": "東証Ｐ", "is_nikkei225": False},
    }
    records = [
        {"code_s": "4377", "status": "1保", "qty": 100},
        {"code_s": "285A", "status": "1保", "qty": 200},
        {"code_s": "9999", "status": "1保", "qty": 300},  # price 欠損
        {"code_s": "6324", "status": "1保", "qty": 0},    # 売却済みで qty=0
    ]
    monkeypatch.setattr(helpers, "_bulk_get_stock_data", lambda codes: stocks)
    monkeypatch.setattr(ps, "list_records", lambda status=None, **kw: records)

    summary = helpers.summarize_hold_positions(db_path=str(tmp_path / "dummy"))

    monkeypatch.setattr(trade_episodes, "build_exit_episodes", lambda codes: [])
    monkeypatch.setattr(helpers, "_bulk_resolve_stock_names", lambda codes: {})
    monkeypatch.setattr(helpers, "_bulk_resolve_stock_name_prevs", lambda codes: {})
    monkeypatch.setattr(helpers, "_bulk_resolve_overall_ratings", lambda codes: {})
    monkeypatch.setattr(helpers, "_extract_indicators_for_portfolio", lambda stock: {})
    monkeypatch.setattr(helpers, "compute_cell_styles", lambda row, today: {})
    monkeypatch.setattr(helpers, "build_stock_chart_payload", lambda stock, market_db, mode: {})
    monkeypatch.setattr(ps, "seed_trade_ideas", lambda: 0)
    monkeypatch.setattr(ps, "list_trade_ideas", lambda: [])
    rows = helpers.list_portfolio_with_indicators(records)

    row_total = sum((r.get("position_value") or 0) for r in rows if r["status"] == "1保")
    assert summary["total_value"] == row_total == 200_000  # 100株×1000 + 200株×500
    row_cats = {}
    for r in rows:
        cat = r.get("market_category", "その他")
        row_cats[cat] = row_cats.get(cat, 0.0) + (r.get("position_value") or 0)
    assert summary["category_values"]["TOPIX"] == row_cats["TOPIX"]
    assert summary["category_values"]["グロース"] == row_cats["グロース"]


def test_manual_holding_without_fills_still_displays_ma_signal(monkeypatch):
    """約定履歴のない手入力保有でもMA違反を防御シグナルとして表示する。"""
    import portfolio_shelve as ps

    monkeypatch.setattr(trade_episodes, "build_exit_episodes", lambda codes: [])
    monkeypatch.setattr(helpers, "_bulk_get_stock_data", lambda codes: {
        "4377": {"price": 900, "price_log": [(date(2026, 2, 9), 900)],
                 "ma50_violation": {"pending": True, "confirmed": False, "ma_value": 1000}}
    })
    monkeypatch.setattr(helpers, "_bulk_resolve_stock_names", lambda codes: {"4377": "テスト"})
    monkeypatch.setattr(helpers, "_bulk_resolve_stock_name_prevs", lambda codes: {"4377": None})
    monkeypatch.setattr(helpers, "_bulk_resolve_overall_ratings", lambda codes: {"4377": ""})
    monkeypatch.setattr(helpers, "_extract_indicators_for_portfolio", lambda stock: {})
    monkeypatch.setattr(helpers, "compute_cell_styles", lambda row, today: {})
    monkeypatch.setattr(helpers, "build_stock_chart_payload", lambda stock, market_db, mode: {})
    monkeypatch.setattr(ps, "seed_trade_ideas", lambda: 0)
    monkeypatch.setattr(ps, "list_trade_ideas", lambda: [{"name": "成長", "exit_rule": {
        "ma_kind": "day", "ma_window": 50}}])

    rows = helpers.list_portfolio_with_indicators([{
        "code_s": "4377", "status": "1保", "qty": 100,
        "memo": {"trade_idea": "成長"},
    }])
    assert rows[0]["signal_mark"] == "防予"
    assert "日足50MA 1,000 (-10.0%)" in rows[0]["signal_full"]
    assert rows[0]["exit_gauge"]["svg"]


def test_manual_holding_records_confirmed_ma_alert(monkeypatch):
    """約定履歴のない保有も安定したIDで防御履歴を保存する。"""
    import portfolio_shelve as ps

    recorded = []
    monkeypatch.setattr(trade_episodes, "build_exit_episodes", lambda codes: [])
    monkeypatch.setattr(helpers, "_bulk_get_stock_data", lambda codes: {
        "4377": {"price": 900, "price_log": [(date(2026, 2, 9), 900)],
                 "ma50_violation": {"pending": False, "confirmed": True, "ma_value": 1000}}
    })
    monkeypatch.setattr(helpers, "_bulk_resolve_stock_names", lambda codes: {"4377": "テスト"})
    monkeypatch.setattr(helpers, "_bulk_resolve_stock_name_prevs", lambda codes: {"4377": None})
    monkeypatch.setattr(helpers, "_bulk_resolve_overall_ratings", lambda codes: {"4377": ""})
    monkeypatch.setattr(helpers, "_extract_indicators_for_portfolio", lambda stock: {})
    monkeypatch.setattr(helpers, "compute_cell_styles", lambda row, today: {})
    monkeypatch.setattr(helpers, "build_stock_chart_payload", lambda stock, market_db, mode: {})
    monkeypatch.setattr(ps, "seed_trade_ideas", lambda: 0)
    monkeypatch.setattr(ps, "list_trade_ideas", lambda: [{"name": "成長", "exit_rule": {
        "ma_kind": "day", "ma_window": 50}}])
    monkeypatch.setattr(ps, "list_exit_alert_states", lambda: {})
    monkeypatch.setattr(ps, "get_exit_alert_state",
                        lambda code, cycle, preloaded=None: {"cycle_id": cycle, "triggered": False})
    monkeypatch.setattr(ps, "record_exit_alert_event", lambda code, cycle, event: recorded.append((code, cycle, event)))

    # 実レコードが持つのは registered_at (created_at は theme/trade_idea 用)。
    # created_at を見ていると常に code_s へフォールバックし、削除→再登録しても
    # 同じ cycle_id になって旧「防歴」を引き継ぐ (PR #409 レビュー)。
    helpers.list_portfolio_with_indicators([{
        "code_s": "4377", "status": "1保", "qty": 100,
        "registered_at": "2026-01-01T00:00:00",
        "memo": {"trade_idea": "成長"},
    }])
    assert recorded and recorded[0][1].startswith("manual:2026-01-01T00:00:00|成長|")

    # 再登録 (registered_at が変わる) は別サイクルとして扱う
    recorded.clear()
    helpers.list_portfolio_with_indicators([{
        "code_s": "4377", "status": "1保", "qty": 100,
        "registered_at": "2026-06-01T00:00:00",
        "memo": {"trade_idea": "成長"},
    }])
    assert recorded and recorded[0][1].startswith("manual:2026-06-01T00:00:00|成長|")


_MA_RULE = {"ma_kind": "day", "ma_window": 50, "stop_loss_pct": 10, "allow_dca_lower": False}
_STOP_RULE = {"ma_kind": None, "ma_window": None, "stop_loss_pct": 10, "allow_dca_lower": False}


@pytest.mark.parametrize("status, rule, history, close, expected", [
    # 防で売った準保有が MA の上に戻った日を1回だけ記録する
    ("2準", _MA_RULE, [("防", "2026-10-01", "日足50MA割れ確定")], 1100, ["2026-10-12"]),
    # 戻ったあと再び割れて、また戻ったら記録を足す
    ("2準", _MA_RULE, [("防", "2026-10-01", "日足50MA割れ確定"), ("回復", "2026-10-05", None),
                       ("防", "2026-10-08", "日足50MA割れ確定")], 1100, ["2026-10-05", "2026-10-12"]),
    ("1保", _MA_RULE, [("防", "2026-10-01", "日足50MA割れ確定")], 1100, ["2026-10-12"]),
    ("1保", _MA_RULE, [("防", "2026-10-01", "日足50MA割れ確定")], 900, []),
    ("1保", _MA_RULE, [("防", "2026-10-01", "日足50MA割れ確定")], 1000, []),
    ("1保", _MA_RULE, [("防", "2026-10-01", "日足50MA割れ確定"), ("誤記録", "2026-10-12", None)],
     1100, ["2026-10-12"]),
    # 損切りライン割れだけの防は MA の上にいても回復ではない
    ("2準", _MA_RULE, [("防", "2026-10-01", "損切りライン割れ")], 1100, []),
    ("2準", _STOP_RULE, [("防", "2026-10-01", "損切りライン割れ")], 1100, []),
])
def test_ma_recovery_recorded_after_ma_defense(tmp_path, monkeypatch, status, rule, history, close, expected):
    """防 (MA 割れ確定) のあと MA の上に戻った日を recoveries に記録する (issue #526)"""
    import portfolio_shelve as ps

    db_path = str(tmp_path / "test_portfolio_shelve")
    monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", db_path)
    monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", db_path)
    cycle_id = f"manual:2026-01-01|成長|{ps.exit_rule_id(rule)}"
    for kind, day, reason in history:
        if kind == "防":
            ps.record_exit_alert_event("4377", cycle_id, {"level": "防", "date": day, "reasons": [reason]})
        elif kind == "誤記録":
            with ps.ShelveDB(db_path) as db:
                key = ps._exit_alert_key("4377")
                state = db[key]
                state["recoveries"] = [{"date": day, "close": 900, "ma_value": 1000}]
                db[key] = state
        else:
            ps.record_exit_recovery("4377", cycle_id, {"date": day, "close": 1100, "ma_value": 1000})
    rec = {"code_s": "4377", "status": status, "registered_at": "2026-01-01", "memo": {"trade_idea": "成長"}}
    stock = {"price_log": [(date(2026, 10, 12), close)],
             "ma50_violation": {"pending": False, "confirmed": False, "ma_value": 1000}}

    for _ in range(2):  # 同じ日に2回判定しても1件
        helpers._evaluate_hold_exit(rec, stock, ps, {}, {"成長": rule}, {})

    state = ps.list_exit_alert_states()["4377"]
    assert [r["date"] for r in state.get("recoveries") or []] == expected
    if expected:
        assert state["recoveries"][-1]["ma_value"] == 1000
        assert state["recoveries"][-1]["close"] == 1100

    # 準保有で戦略を変えたら記録を捨てる。戻しても旧戦略の防・回復は復活しない (PR #533 レビュー)
    if status == "2準":
        other = {**rec, "memo": {"trade_idea": "別戦略"}}
        helpers._evaluate_hold_exit(other, stock, ps, {}, {"成長": rule, "別戦略": _MA_RULE}, {})
        assert "4377" not in ps.list_exit_alert_states()


def test_weekly_ma_pending_displays_defensive_notice():
    """週足MAの未確定割れは防予として扱う。"""
    from exit_line import evaluate_exit_signal

    stock = {
        "price_log": [(date(2026, 2, 9), 900)],
        "wma30_violation": {"pending": True, "confirmed": False, "ma_value": 1000},
    }
    signal = evaluate_exit_signal(
        {"ma_kind": "week", "ma_window": 30, "stop_loss_pct": None}, stock, {}, {}
    )
    assert signal["level"] == "防予"
    assert signal["reasons"] == ["週足30MA割れ予兆"]


@pytest.fixture
def db_path(tmp_path):
    """テスト用一時DBパスを返す"""
    return str(tmp_path / "test_research_shelve")


@pytest.fixture
def populated_db(db_path, monkeypatch):
    """テストデータ入りDBを準備し、helpers のDB参照先を差し替える"""
    monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
    monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)

    # テストデータ投入
    rec = rs.create_research_record(
        "3496", "アズーム",
        overall_rating="A",
        memo="テストメモ",
        overview="駐車場サブリース",
        institutional_comment="成長性高い",
        openwork="3.72",
        cramer="Buy推奨",
        shikiho_comments=["最高益", "新規事業"],
        analysis_date_raw="11/13",
        kessan_date_raw="01/30",
    )
    rs.upsert_research_record(rec, db_path=db_path)

    snap1 = rs.create_snapshot("26.4", ir_quant="[A]28%", ir_comment="好調", data_source="auto")
    snap2 = rs.create_snapshot("26.1", ir_quant="[A]26%", ir_comment="順調", data_source="auto")
    rs.upsert_snapshot("3496", snap1, db_path=db_path)
    rs.upsert_snapshot("3496", snap2, db_path=db_path)

    return db_path


class TestGetResearchDetail:
    """get_research_detail のテスト"""

    def test_existing_record(self, populated_db):
        rec = helpers.get_research_detail("3496")
        assert rec is not None
        assert rec["code_s"] == "3496"
        assert rec["stock_name"] == "アズーム"

    def test_nonexistent_record(self, populated_db):
        rec = helpers.get_research_detail("9999")
        assert rec is None

    def test_backfills_missing_5d_from_price_log(
        self, populated_db, monkeypatch
    ):
        """過去エントリで 5d が欠損していれば price_log から補完される (issue #133)"""
        from datetime import date as _date, timedelta as _td
        kessan = _date(2026, 4, 1)
        # 決算日以下の終値 + 1d, 2d, ..., 6d 後の終値
        log = [(kessan - _td(days=1), 1000)]
        for i, pr in enumerate([1032, 1040, 1045, 1048, 1051], start=1):
            log.append((kessan + _td(days=i), pr))
        monkeypatch.setattr(
            helpers,
            "_bulk_price_logs",
            lambda codes: {"3496": log} if "3496" in codes else {},
        )
        # today を決算後に固定 (補完対象は dt < base_day のもののみ)
        monkeypatch.setattr(
            helpers, "get_price_day", lambda _: _date(2026, 4, 25)
        )
        # 1d だけ持つエントリを直接挿入 (5d は欠損)
        rec = rs.get_research_record("3496")
        rec["kessan_comments"] = [{
            "kessanbi": "2026/04/01",
            "quarter": 4,
            "pre_expectation": "○",
            "pre_outlook": "テスト",
            "post_price_changes": {"1d": "+3.2", "5d": ""},
            "post_comment": "",
            "kessan_matagi": False,
            "held_before_kessan": False,
            "held_after_kessan": False,
        }]
        rs.upsert_research_record(rec)

        detail = helpers.get_research_detail("3496")
        entry = detail["kessan_comments"][0]
        assert entry["post_price_changes"]["1d"] == "+3.2"
        # 5d が補完されていること (1000 → 1051 = +5.1%)
        assert entry["post_price_changes"]["5d"] == "+5.1"

    def test_does_not_backfill_future_entries(
        self, populated_db, monkeypatch
    ):
        """未来の決算エントリ (dt >= base_day) は補完対象外"""
        from datetime import date as _date, timedelta as _td
        kessan = _date(2026, 5, 1)  # 未来
        log = [(kessan - _td(days=1), 1000), (kessan + _td(days=1), 1050)]
        monkeypatch.setattr(
            helpers,
            "_bulk_price_logs",
            lambda codes: {"3496": log},
        )
        monkeypatch.setattr(
            helpers, "get_price_day", lambda _: _date(2026, 4, 25)
        )
        rec = rs.get_research_record("3496")
        rec["kessan_comments"] = [{
            "kessanbi": "2026/05/01",
            "quarter": 1,
            "pre_expectation": "",
            "pre_outlook": "",
            "post_price_changes": {"1d": "", "5d": "", "20d": ""},
            "post_comment": "",
            "kessan_matagi": False,
            "held_before_kessan": False,
            "held_after_kessan": False,
        }]
        rs.upsert_research_record(rec)

        detail = helpers.get_research_detail("3496")
        entry = detail["kessan_comments"][0]
        # 未来エントリなので補完されず空のまま
        assert entry["post_price_changes"] == {"1d": "", "5d": "", "20d": ""}


class TestBackfillPersistence:
    """backfill で補完した反応率が shelve に確定保存される (price_log の
    30日ウィンドウから決算日が外れても消えないように)"""

    def _setup_entry(self, monkeypatch, post_price_changes, log):
        """過去決算エントリ1件を挿入し、price_log と today を固定する"""
        from datetime import date as _date
        monkeypatch.setattr(
            helpers,
            "_bulk_price_logs",
            lambda codes: {"3496": log} if "3496" in codes else {},
        )
        monkeypatch.setattr(
            helpers, "get_price_day", lambda _: _date(2026, 4, 25)
        )
        rec = rs.get_research_record("3496")
        rec["kessan_comments"] = [{
            "kessanbi": "2026/04/01",
            "quarter": 4,
            "pre_expectation": "○",
            "pre_outlook": "テスト",
            "post_price_changes": dict(post_price_changes),
            "post_comment": "",
            "kessan_matagi": False,
            "held_before_kessan": False,
            "held_after_kessan": False,
        }]
        rs.upsert_research_record(rec)

    @staticmethod
    def _log_with_after_prices():
        """決算日前営業日終値 + 5営業日後までの終値 (5d まで計算可能)"""
        from datetime import date as _date, timedelta as _td
        kessan = _date(2026, 4, 1)
        log = [(kessan - _td(days=1), 1000)]
        for i, pr in enumerate([1032, 1040, 1045, 1048, 1051], start=1):
            log.append((kessan + _td(days=i), pr))
        return log

    def test_backfilled_5d_is_persisted(self, populated_db, monkeypatch):
        """補完した 5d が再読込 (= 別呼び出し) でも残る = 永続化されている"""
        self._setup_entry(
            monkeypatch,
            {"1d": "+3.2", "5d": ""},
            self._log_with_after_prices(),
        )
        # 1回目: get_research_detail 内 backfill が走り永続化される
        helpers.get_research_detail("3496")
        # 別ルートで生の shelve を再読込し、永続化されたか確認
        rec = rs.get_research_record("3496")
        assert rec["kessan_comments"][0]["post_price_changes"]["5d"] == "+5.1"

    def test_existing_nonempty_and_pts_not_overwritten(
        self, populated_db, monkeypatch
    ):
        """既存の非空値・pts キーは backfill 永続化で上書きされない"""
        self._setup_entry(
            monkeypatch,
            # 5d は手動入力済み (+99)、pts も入っている → どちらも温存される
            {"pts": "+2.5", "1d": "+3.2", "5d": "+99"},
            self._log_with_after_prices(),
        )
        helpers.get_research_detail("3496")
        ppc = rs.get_research_record("3496")["kessan_comments"][0]["post_price_changes"]
        assert ppc["5d"] == "+99"   # 既存値温存
        assert ppc["pts"] == "+2.5"  # 未知キー温存

    def test_uncomputable_period_not_persisted(
        self, populated_db, monkeypatch
    ):
        """price_log に決算日付近が無く計算不能なら何も永続化されない (冪等)"""
        from datetime import date as _date, timedelta as _td
        # 決算日 (2026/04/01) より後だけの log → before_price が取れず計算不能
        log = [(_date(2026, 4, 20) + _td(days=i), 1000 + i) for i in range(5)]
        self._setup_entry(monkeypatch, {"1d": "+3.2", "5d": ""}, log)
        helpers.get_research_detail("3496")
        ppc = rs.get_research_record("3496")["kessan_comments"][0]["post_price_changes"]
        assert ppc["5d"] == ""  # 計算不能なので空のまま


class TestGetMarketKessanData:
    """get_market_kessan_data の振り分けロジックテスト"""

    @pytest.fixture
    def kessan_env(self, populated_db, monkeypatch):
        """pf_kessan_shelve / portfolio / 価格ログ等を共通モック"""
        # 当日決算/過去/未来をテストごとに pf_dict で渡せるよう、
        # load_pf_kessan_db は外側から指定可能なヘルパとして組み立てる
        from datetime import datetime as _dt

        def setup(pf_dict, today_dt):
            # kessan.load_pf_kessan_db
            import kessan as _k
            monkeypatch.setattr(_k, "load_pf_kessan_db", lambda: pf_dict)
            # portfolio.parse_my_portforio (ウォッチ・保有なしで全銘柄通す)
            import portfolio as _p
            monkeypatch.setattr(
                _p, "parse_my_portforio", lambda: ([], [])
            )
            # 価格ログ (反応率計算で使われるが、当日扱いの検証では不要)
            monkeypatch.setattr(helpers, "_bulk_price_logs", lambda codes: {})
            # datetime.today() を固定
            class FrozenDateTime(_dt):
                @classmethod
                def today(cls):
                    return today_dt
                @classmethod
                def now(cls, tz=None):
                    return today_dt
            monkeypatch.setattr(helpers, "datetime", FrozenDateTime)
            # get_price_day も同じ datetime を参照するため、helpers 経由で暗黙にカバーされる
        return setup

    def test_today_kessan_goes_to_today_entries(self, kessan_env):
        """base_day 当日の決算は today_entries に振り分けられる (recent_past でも future でもない)"""
        from datetime import datetime as _dt
        today_dt = _dt(2026, 4, 27, 19, 0)  # 17時以降 → base_day=4/27
        pf_dict = {
            "6501": {
                "code_s": "6501",
                "stock_name": "日立製作所",
                "kessanbi": "2026/04/27",
                "kessan_quarter": 4,
            },
        }
        kessan_env(pf_dict, today_dt)
        result = helpers.get_market_kessan_data()
        today_keys = [k for k, _ in result["today_entries"]]
        past_keys = [k for k, _ in result["recent_past_entries"]]
        future_keys = [k for k, _ in result["future_entries"]]
        assert "2026/04/27" in today_keys
        assert "2026/04/27" not in past_keys
        assert "2026/04/27" not in future_keys

    def test_disclosure_impacts_linked_by_kessan_window(self, kessan_env, tmp_path, monkeypatch):
        """決算日前14日〜翌日の重要開示を、ポジ/ネガ両方見える形で紐付ける"""
        from datetime import datetime as _dt
        import disclosure as _disclosure

        csv_path = tmp_path / "disclosure_db.csv"
        rows = [
            ["日付", "銘柄コード", "銘柄名", "種類", "本文"],
            ["20260429", '=HYPERLINK("u","6501")', "日立", "修正",
             '=HYPERLINK("https://example.com/excluded-after","除外後の増配")'],
            ["20260428", '=HYPERLINK("u","6501")', "日立", "修正",
             '=HYPERLINK("https://example.com/divdown","配当予想を減額修正、減配へ")'],
            ["20260427", '=HYPERLINK("u","6501")', "日立", "決算",
             '=HYPERLINK("https://example.com/high","今期経常は3期ぶり最高益へ")'],
            ["20260426", '=HYPERLINK("u","6501")', "日立", "修正",
             '=HYPERLINK("https://example.com/up","今期最終を一転増益に上方修正")'],
            ["20260413", '=HYPERLINK("u","6501")', "日立", "修正",
             '=HYPERLINK("https://example.com/down","今期経常を一転赤字に下方修正")'],
            ["20260412", '=HYPERLINK("u","6501")', "日立", "修正",
             '=HYPERLINK("https://example.com/excluded-before","除外前の下方修正")'],
        ]
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(rows)
        monkeypatch.setattr(_disclosure, "DISCLOSURE_CSV", str(csv_path))

        today_dt = _dt(2026, 4, 27, 19, 0)
        pf_dict = {
            "6501": {
                "code_s": "6501",
                "stock_name": "日立製作所",
                "kessanbi": "2026/04/27",
                "kessan_quarter": 4,
            },
        }
        kessan_env(pf_dict, today_dt)
        result = helpers.get_market_kessan_data()
        stock = result["today_entries"][0][1][0]

        selected_kinds = {impact["kind"] for impact in stock["disclosure_impacts"]}
        assert {"upward", "downward"} == selected_kinds
        assert [impact["strength"] for impact in stock["disclosure_impacts"]] == ["strong", "strong"]
        assert stock["disclosure_impact_extra_count"] == 2
        assert "除外前の下方修正" not in stock["disclosure_impact_tooltip"]
        assert "除外後の増配" not in stock["disclosure_impact_tooltip"]
        assert "最高益" in stock["disclosure_impact_tooltip"]

    def test_yesterday_kessan_in_recent_past(self, kessan_env):
        """base_day より前の決算は recent_past_entries"""
        from datetime import datetime as _dt
        today_dt = _dt(2026, 4, 27, 19, 0)  # 17時以降 → base_day=4/27
        pf_dict = {
            "6501": {
                "code_s": "6501",
                "stock_name": "日立製作所",
                "kessanbi": "2026/04/26",
                "kessan_quarter": 4,
            },
        }
        kessan_env(pf_dict, today_dt)
        result = helpers.get_market_kessan_data()
        past_keys = [k for k, _ in result["recent_past_entries"]]
        today_keys = [k for k, _ in result["today_entries"]]
        assert "2026/04/26" in past_keys
        assert "2026/04/26" not in today_keys

    def test_tomorrow_kessan_in_future(self, kessan_env):
        """base_day より後の決算は future_entries"""
        from datetime import datetime as _dt
        today_dt = _dt(2026, 4, 27, 19, 0)  # 17時以降 → base_day=4/27
        pf_dict = {
            "6501": {
                "code_s": "6501",
                "stock_name": "日立製作所",
                "kessanbi": "2026/04/28",
                "kessan_quarter": 4,
            },
        }
        kessan_env(pf_dict, today_dt)
        result = helpers.get_market_kessan_data()
        future_keys = [k for k, _ in result["future_entries"]]
        past_keys = [k for k, _ in result["recent_past_entries"]]
        today_keys = [k for k, _ in result["today_entries"]]
        assert "2026/04/28" in future_keys
        assert "2026/04/28" not in past_keys
        assert "2026/04/28" not in today_keys

    def test_kessan_older_than_90_days_is_dropped(self, kessan_env):
        """90日 (約1四半期) より前の過去決算は recent_past/older_past いずれにも含まれない

        履歴蓄積による DOM/メモリ肥大化を防ぐためのカットオフ (issue #203 議論)。
        """
        from datetime import datetime as _dt
        today_dt = _dt(2026, 4, 27, 19, 0)  # base_day=4/27
        pf_dict = {
            # 8日前 (4/19): older_past に入る (recent_cutoff=4/20 より古い)
            "6501": {
                "code_s": "6501", "stock_name": "8日前",
                "kessanbi": "2026/04/19", "kessan_quarter": 4,
            },
            # 91日前 (1/26): older_cutoff=1/27 より古いので drop される
            "9984": {
                "code_s": "9984", "stock_name": "91日前",
                "kessanbi": "2026/01/26", "kessan_quarter": 3,
            },
        }
        kessan_env(pf_dict, today_dt)
        result = helpers.get_market_kessan_data()
        recent_keys = [k for k, _ in result["recent_past_entries"]]
        older_keys = [k for k, _ in result["older_past_entries"]]
        # 8日前は older_past
        assert "2026/04/19" in older_keys
        assert "2026/04/19" not in recent_keys
        # 91日前は両方に入らない (drop)
        assert "2026/01/26" not in recent_keys
        assert "2026/01/26" not in older_keys

    def test_past_entries_excludes_kessan_older_than_90_days(self, kessan_env):
        """past_entries (空状態判定で使う後方互換キー) も90日カットオフ後の値を返す

        market.html の空状態判定 `not future_entries and not past_entries` が
        90日超の決算しかないケースで誤って False になり、カードも空状態メッセージも
        出ない画面破綻を防ぐ。
        """
        from datetime import datetime as _dt
        today_dt = _dt(2026, 4, 27, 19, 0)  # base_day=4/27
        pf_dict = {
            # 91日前のみ → 90日カットオフで past_entries は空になるべき
            "9984": {
                "code_s": "9984", "stock_name": "91日前のみ",
                "kessanbi": "2026/01/26", "kessan_quarter": 3,
            },
        }
        kessan_env(pf_dict, today_dt)
        result = helpers.get_market_kessan_data()
        # past_entries も past_entries_all ではなく90日カットオフ後 = 空
        assert result["past_entries"] == []
        assert result["future_entries"] == []
        # 空状態メッセージが出る条件 (not future and not past) を満たす
        assert not result["future_entries"] and not result["past_entries"]

    def test_kessan_before_17_uses_previous_day_as_today(self, kessan_env):
        """17時前は base_day=前日。前日決算カードを当日扱い (today_entries) にする"""
        from datetime import datetime as _dt
        today_dt = _dt(2026, 4, 27, 9, 0)  # 9時 = base_day は 4/26
        pf_dict = {
            "6501": {
                "code_s": "6501",
                "stock_name": "日立製作所",
                "kessanbi": "2026/04/26",  # base_day 当日に相当
                "kessan_quarter": 4,
            },
            "9984": {
                "code_s": "9984",
                "stock_name": "ソフトバンクG",
                "kessanbi": "2026/04/27",  # カレンダー上の今日だが base_day より未来
                "kessan_quarter": 4,
            },
        }
        kessan_env(pf_dict, today_dt)
        result = helpers.get_market_kessan_data()
        today_keys = [k for k, _ in result["today_entries"]]
        future_keys = [k for k, _ in result["future_entries"]]
        # 17時前は base_day=4/26 が「今日」扱い
        assert "2026/04/26" in today_keys
        # カレンダー上の今日 (4/27) は base_day より未来なので future
        assert "2026/04/27" in future_keys

    def test_today_kessan_includes_pts_in_post_price_changes(
        self, kessan_env, db_path
    ):
        """当日決算エントリの post_price_changes に PTS キーが含まれる (issue #154)"""
        from datetime import datetime as _dt
        today_dt = _dt(2026, 4, 27, 19, 0)
        pf_dict = {
            "6501": {
                "code_s": "6501",
                "stock_name": "日立製作所",
                "kessanbi": "2026/04/27",
                "kessan_quarter": 4,
            },
        }
        kessan_env(pf_dict, today_dt)
        # research_shelve に PTS 入りの kessan_comments を予め登録
        rec = rs.create_research_record("6501", "日立製作所")
        rec["kessan_comments"] = [{
            "kessanbi": "2026/04/27",
            "quarter": 4,
            "pre_expectation": "",
            "pre_outlook": "",
            "post_price_changes": {"pts": "+2.5", "1d": "", "5d": ""},
            "post_comment": "",
            "kessan_matagi": False,
            "held_before_kessan": False,
            "held_after_kessan": False,
        }]
        rs.upsert_research_record(rec)

        result = helpers.get_market_kessan_data()
        today_entries = result["today_entries"]
        # 4/27 のエントリがあり、その中の 6501 が PTS を持つ
        found = False
        for kessanbi, stocks in today_entries:
            if kessanbi != "2026/04/27":
                continue
            for s in stocks:
                if s["code_s"] == "6501":
                    assert s["post_price_changes"].get("pts") == "+2.5"
                    found = True
        assert found, "6501 のエントリが today_entries に見つからない"


class TestGetMarketKessanDataDuplicateEntries:
    """issue #207: 同 (code_s, kessanbi) で複数 quarter エントリ併存ケース。

    upsert_kessan_pts_change が quarter=0 で append したフォールバック空エントリと、
    手動メモ入りの quarter=4 エントリが両方残っているとき、メモ側を winner に選ぶ。
    """

    @pytest.fixture
    def kessan_env(self, populated_db, monkeypatch):
        """TestGetMarketKessanData と同じ kessan_env fixture (重複定義避けるため再利用)"""
        from datetime import datetime as _dt

        def setup(pf_dict, today_dt):
            import kessan as _k
            monkeypatch.setattr(_k, "load_pf_kessan_db", lambda: pf_dict)
            import portfolio as _p
            monkeypatch.setattr(_p, "parse_my_portforio", lambda: ([], []))
            monkeypatch.setattr(helpers, "_bulk_price_logs", lambda codes: {})

            class FrozenDateTime(_dt):
                @classmethod
                def today(cls):
                    return today_dt
                @classmethod
                def now(cls, tz=None):
                    return today_dt
            monkeypatch.setattr(helpers, "datetime", FrozenDateTime)
        return setup

    def test_memo_entry_not_overwritten_by_empty(self, kessan_env):
        """7717 想定: q=4 メモあり + q=0 PTS-only の 2 件 → memo が表示される"""
        from datetime import datetime as _dt
        today_dt = _dt(2026, 5, 12, 19, 0)
        pf_dict = {
            "7717": {
                "code_s": "7717",
                "stock_name": "ブイ・テクノロジー",
                "kessanbi": "2026/05/12",
                "kessan_quarter": 4,
            },
        }
        kessan_env(pf_dict, today_dt)
        rec = rs.create_research_record("7717", "ブイ・テクノロジー")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/05/12", "quarter": 4,
                "pre_expectation": "◎", "pre_outlook": "通期上振れ期待",
                "post_comment": "[B] 好決算で反応良好",
                "post_price_changes": {"pts": "", "1d": "", "5d": ""},
                "kessan_matagi": False,
                "held_before_kessan": False, "held_after_kessan": False,
            },
            {
                "kessanbi": "2026/05/12", "quarter": 0,
                "pre_expectation": "", "pre_outlook": "", "post_comment": "",
                "post_price_changes": {"pts": "+11.82", "1d": "", "5d": ""},
                "kessan_matagi": False,
                "held_before_kessan": False, "held_after_kessan": False,
            },
        ]
        rs.upsert_research_record(rec)

        result = helpers.get_market_kessan_data()
        for kessanbi, stocks in result["today_entries"]:
            if kessanbi != "2026/05/12":
                continue
            for s in stocks:
                if s["code_s"] == "7717":
                    # メモあり側 (q=4) の値が出ている
                    assert s["pre_outlook"] == "通期上振れ期待"
                    assert s["post_comment"] == "[B] 好決算で反応良好"
                    assert s["pre_expectation"] == "◎"
                    return
        assert False, "7717 が today_entries に見つからない"

    def test_pts_merged_from_separate_entry(self, kessan_env):
        """winner (q=4 メモ) に PTS が無くても、別エントリ (q=0) の PTS が引き継がれる"""
        from datetime import datetime as _dt
        today_dt = _dt(2026, 5, 12, 19, 0)
        pf_dict = {
            "7717": {
                "code_s": "7717", "stock_name": "テスト",
                "kessanbi": "2026/05/12", "kessan_quarter": 4,
            },
        }
        kessan_env(pf_dict, today_dt)
        rec = rs.create_research_record("7717", "テスト")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/05/12", "quarter": 4,
                "pre_outlook": "メモあり", "post_comment": "コメあり",
                "post_price_changes": {"pts": "", "1d": "", "5d": ""},
            },
            {
                "kessanbi": "2026/05/12", "quarter": 0,
                "pre_outlook": "", "post_comment": "",
                "post_price_changes": {"pts": "+11.82", "1d": "", "5d": ""},
            },
        ]
        rs.upsert_research_record(rec)

        result = helpers.get_market_kessan_data()
        for kessanbi, stocks in result["today_entries"]:
            if kessanbi != "2026/05/12":
                continue
            for s in stocks:
                if s["code_s"] == "7717":
                    assert s["post_price_changes"].get("pts") == "+11.82"
                    return
        assert False, "7717 が today_entries に見つからない"

    def test_higher_quarter_wins_when_both_have_memo(self, kessan_env):
        """両方メモあり → quarter 大優先 (q=2 と q=4 → q=4 が選ばれる)"""
        from datetime import datetime as _dt
        today_dt = _dt(2026, 5, 12, 19, 0)
        pf_dict = {
            "7717": {
                "code_s": "7717", "stock_name": "テスト",
                "kessanbi": "2026/05/12", "kessan_quarter": 4,
            },
        }
        kessan_env(pf_dict, today_dt)
        rec = rs.create_research_record("7717", "テスト")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/05/12", "quarter": 2,
                "pre_outlook": "Q2 メモ", "post_comment": "Q2 コメ",
            },
            {
                "kessanbi": "2026/05/12", "quarter": 4,
                "pre_outlook": "Q4 メモ", "post_comment": "Q4 コメ",
            },
        ]
        rs.upsert_research_record(rec)

        result = helpers.get_market_kessan_data()
        for kessanbi, stocks in result["today_entries"]:
            if kessanbi != "2026/05/12":
                continue
            for s in stocks:
                if s["code_s"] == "7717":
                    assert s["pre_outlook"] == "Q4 メモ"
                    assert s["post_comment"] == "Q4 コメ"
                    return
        assert False, "7717 が today_entries に見つからない"

    def test_single_entry_unchanged(self, kessan_env):
        """1 件のみのエントリは従来通り表示される (regression 防御)"""
        from datetime import datetime as _dt
        today_dt = _dt(2026, 5, 12, 19, 0)
        pf_dict = {
            "7717": {
                "code_s": "7717", "stock_name": "テスト",
                "kessanbi": "2026/05/12", "kessan_quarter": 4,
            },
        }
        kessan_env(pf_dict, today_dt)
        rec = rs.create_research_record("7717", "テスト")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/05/12", "quarter": 4,
                "pre_outlook": "単独メモ",
                "post_price_changes": {"pts": "+1.0", "1d": "", "5d": ""},
            },
        ]
        rs.upsert_research_record(rec)

        result = helpers.get_market_kessan_data()
        for kessanbi, stocks in result["today_entries"]:
            if kessanbi != "2026/05/12":
                continue
            for s in stocks:
                if s["code_s"] == "7717":
                    assert s["pre_outlook"] == "単独メモ"
                    assert s["post_price_changes"].get("pts") == "+1.0"
                    return
        assert False, "7717 が today_entries に見つからない"

    def test_pf_only_replaced_by_memo_entry(self, kessan_env):
        """pf_dict 由来 base (has_comment=False) は kessan_comments の memo entry で置き換わる"""
        from datetime import datetime as _dt
        today_dt = _dt(2026, 5, 12, 19, 0)
        pf_dict = {
            "7717": {
                "code_s": "7717", "stock_name": "テスト",
                "kessanbi": "2026/05/12", "kessan_quarter": 4,
            },
        }
        kessan_env(pf_dict, today_dt)
        rec = rs.create_research_record("7717", "テスト")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/05/12", "quarter": 4,
                "pre_outlook": "kessan_comments 由来",
            },
        ]
        rs.upsert_research_record(rec)

        result = helpers.get_market_kessan_data()
        for kessanbi, stocks in result["today_entries"]:
            if kessanbi != "2026/05/12":
                continue
            for s in stocks:
                if s["code_s"] == "7717":
                    assert s["pre_outlook"] == "kessan_comments 由来"
                    assert s["has_comment"] is True
                    return
        assert False, "7717 が today_entries に見つからない"

    def test_pf_base_does_not_overwrite_research_held_or_pts(self, kessan_env):
        """pf-only ベース行が research 側の「メモなしだが held / 反応率あり」エントリを
        上書きしない (codex P1 review 反映: kessan_matagi / held_* / post_price_changes 保護)。
        """
        from datetime import datetime as _dt
        today_dt = _dt(2026, 5, 12, 19, 0)
        pf_dict = {
            "7717": {
                "code_s": "7717", "stock_name": "テスト",
                "kessanbi": "2026/05/12", "kessan_quarter": 4,
            },
        }
        kessan_env(pf_dict, today_dt)
        rec = rs.create_research_record("7717", "テスト")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/05/12", "quarter": 4,
                # メモは無いが、kessan_matagi / held_* / 反応率あり (= pf-only プレースホルダではない)
                "pre_expectation": "", "pre_outlook": "", "post_comment": "",
                "post_price_changes": {"pts": "", "1d": "+5.5", "5d": ""},
                "kessan_matagi": True,
                "held_before_kessan": True,
                "held_after_kessan": True,
            },
        ]
        rs.upsert_research_record(rec)

        result = helpers.get_market_kessan_data()
        for kessanbi, stocks in result["today_entries"]:
            if kessanbi != "2026/05/12":
                continue
            for s in stocks:
                if s["code_s"] == "7717":
                    # research 側のフラグ・反応率が表示される
                    assert s["kessan_matagi"] is True
                    assert s["held_before_kessan"] is True
                    assert s["held_after_kessan"] is True
                    assert s["post_price_changes"].get("1d") == "+5.5"
                    return
        assert False, "7717 が today_entries に見つからない"


class TestSearchRecords:
    """search_records のテスト"""

    def test_no_filter(self, populated_db):
        results = helpers.search_records()
        assert len(results) == 1
        assert results[0]["code_s"] == "3496"

    def test_rating_filter(self, populated_db):
        results = helpers.search_records(rating="A")
        assert len(results) == 1

        results = helpers.search_records(rating="S")
        assert len(results) == 0

    def test_keyword_filter(self, populated_db):
        results = helpers.search_records(keyword="駐車場")
        assert len(results) == 1

        results = helpers.search_records(keyword="存在しない")
        assert len(results) == 0


class TestSaveMemo:
    """save_memo のテスト"""

    def test_save_memo_updates_fields(self, populated_db):
        form = {
            "overall_rating": "S",
            "institutional_comment": "更新コメント",
            "memo": "更新メモ",
            "inago_origin": "ゆーさく",
            "openwork": "4.0",
            "cramer": "Strong Buy",
        }
        helpers.save_memo("3496", form)

        rec = helpers.get_research_detail("3496")
        assert rec["overall_rating"] == "S"
        assert rec["memo"] == "更新メモ"
        assert rec["inago_origin"] == "ゆーさく"
        assert rec["openwork"] == "4.0"
        assert rec["cramer"] == "Strong Buy"
        assert rec["institutional_comment"] == "更新コメント"

    def test_save_memo_preserves_other_fields(self, populated_db):
        form = {
            "overall_rating": "B",
            "institutional_comment": "",
            "memo": "",
            "openwork": "",
            "cramer": "",
        }
        helpers.save_memo("3496", form)

        rec = helpers.get_research_detail("3496")
        # memo以外のフィールドが保持されている
        assert rec["stock_name"] == "アズーム"
        assert rec["overview"] == "駐車場サブリース"
        assert len(rec["snapshots"]) == 2

    @pytest.mark.parametrize("field,value", [
        ("memo", "新しい総括"),
        ("overall_rating", "S"),
        ("institutional_comment", "更新コメント"),
        ("openwork", "4.0"),
        ("cramer", "Strong Buy"),
    ])
    def test_save_memo_changed_updates_analysis_date(self, populated_db, field, value):
        """手動メモ各項目の変更で分析日が当日 (暦日) に自動更新される"""
        form = {"analysis_date_raw": "11/13", field: value}
        helpers.save_memo("3496", form)
        rec = helpers.get_research_detail("3496")
        assert rec["analysis_date_raw"] == helpers._today_analysis_date()

    def test_save_memo_unchanged_keeps_analysis_date(self, populated_db):
        """メモ・総括が無変更 (他フィールドのみ変更) なら分析日は触らない"""
        form = {
            "overall_rating": "A",
            "institutional_comment": "成長性高い",
            "memo": "テストメモ",  # fixture と同値 = 無変更
            "openwork": "3.72",
            "cramer": "Buy推奨",
            "analysis_date_raw": "11/13",
        }
        helpers.save_memo("3496", form)
        rec = helpers.get_research_detail("3496")
        assert rec["analysis_date_raw"] == "11/13"

    def test_save_memo_manual_date_wins_over_auto(self, populated_db):
        """分析日を手動編集した保存ではメモ変更があっても手動値を採用"""
        form = {
            "memo": "新しい総括",
            "analysis_date_raw": "25/12/1",
            "analysis_date_raw__dirty": "1",
        }
        helpers.save_memo("3496", form)
        rec = helpers.get_research_detail("3496")
        assert rec["analysis_date_raw"] == "25/12/1"

    def test_save_memo_stale_submitted_date_is_ignored_when_not_dirty(self, populated_db):
        """未編集 input の古い分析日が再送されても手動編集扱いせず当日更新する"""
        form = {
            "memo": "新しい総括",
            "analysis_date_raw": "11/13",
            "analysis_date_raw__dirty": "",
        }
        helpers.save_memo("3496", form)
        rec = helpers.get_research_detail("3496")
        assert rec["analysis_date_raw"] == helpers._today_analysis_date()


class TestSaveStockNamePrev:
    """issue #236: save_stock_name_prev のテスト"""

    @pytest.mark.parametrize(
        "input_value, expected",
        [
            ("南海電鉄", "南海電鉄"),       # 通常文字列はそのまま保存
            ("", None),                     # 空文字 → None リセット
            ("   ", None),                  # 前後空白だけ → None リセット
            ("  TEPCO  ", "TEPCO"),         # 前後空白を strip して保存
        ],
    )
    def test_save_stock_name_prev_variants(self, populated_db, input_value, expected):
        helpers.save_stock_name_prev("3496", input_value)
        rec = helpers.get_research_detail("3496")
        assert rec["stock_name_prev"] == expected

    def test_save_stock_name_prev_unknown_code_raises(self, populated_db):
        import pytest as _pytest
        with _pytest.raises(KeyError):
            helpers.save_stock_name_prev("9999", "any")


class TestSaveShikiho:
    """save_shikiho のテスト"""

    def test_save_shikiho_updates_fields(self, populated_db):
        form = {
            "overview": "更新概要",
            "shikiho_comments_0": "コメント1",
            "shikiho_periods_0": "26.3",
            "shikiho_comments_1": "コメント2",
            "shikiho_periods_1": "25.12",
            "shikiho_comments_2": "コメント3",
            "shikiho_periods_2": "25.9",
        }
        helpers.save_shikiho("3496", form)

        rec = helpers.get_research_detail("3496")
        assert rec["overview"] == "更新概要"
        assert rec["shikiho_comments"] == [
            {"period": "26.3", "comment": "コメント1"},
            {"period": "25.12", "comment": "コメント2"},
            {"period": "25.9", "comment": "コメント3"},
        ]

    def test_save_shikiho_gyoseki_roundtrip(self, populated_db):
        """issue #346: 貼り付けテキストの保存 → クリア → パース失敗時は据え置き。"""
        text = "連26.3\t51,163\t2,189\n連27.3予\t70,000\t3,700\n"
        helpers.save_shikiho_gyoseki("3496", text)

        rec = helpers.get_research_detail("3496")
        assert rec["shikiho_gyoseki"]["this_year"]["sales_growth"] == 36.8
        assert rec["shikiho_gyoseki"]["raw_text"] == text.strip()

        # パース失敗は ValueError で、保存済みの値を壊さない
        with pytest.raises(ValueError):
            helpers.save_shikiho_gyoseki("3496", "予想行のないテキスト")
        assert helpers.get_research_detail("3496")["shikiho_gyoseki"] is not None

        # 空文字でクリア
        helpers.save_shikiho_gyoseki("3496", "")
        assert helpers.get_research_detail("3496")["shikiho_gyoseki"] is None

    def test_save_shikiho_empty_comments_skipped(self, populated_db):
        form = {
            "overview": "概要",
            "shikiho_comments_0": "有効",
            "shikiho_periods_0": "26.3",
            "shikiho_comments_1": "  ",  # 空白のみ → スキップ
            "shikiho_periods_1": "25.12",
            "shikiho_comments_2": "有効2",
            "shikiho_periods_2": "25.9",
        }
        helpers.save_shikiho("3496", form)

        rec = helpers.get_research_detail("3496")
        assert rec["shikiho_comments"] == [
            {"period": "26.3", "comment": "有効"},
            {"period": "25.9", "comment": "有効2"},
        ]

    @pytest.mark.parametrize("form,expect_today", [
        ({
            "overview": "更新概要",
            "shikiho_comments_0": "コメント1",
            "shikiho_periods_0": "26.3",
        }, True),
        ({
            "overview": "駐車場サブリース",
            "shikiho_comments_0": "最高益",
            "shikiho_periods_0": "",
            "shikiho_comments_1": "新規事業",
            "shikiho_periods_1": "",
        }, False),
    ])
    def test_save_shikiho_analysis_date(self, populated_db, form, expect_today):
        """四季報の実変更時のみ分析日を当日へ自動更新する"""
        helpers.save_shikiho("3496", form)
        rec = helpers.get_research_detail("3496")
        expected = helpers._today_analysis_date() if expect_today else "11/13"
        assert rec["analysis_date_raw"] == expected


class TestSaveIrComments:
    """save_ir_comments のテスト"""

    def test_save_ir_comments_updates(self, populated_db):
        form = {
            "ir_comment_26.4": "更新コメント26.4",
            "ir_comment_26.1": "更新コメント26.1",
        }
        helpers.save_ir_comments("3496", form)

        rec = helpers.get_research_detail("3496")
        snaps = rec["snapshots"]
        # 降順ソートなので 26.4 が先頭
        assert snaps[0]["ir_comment"] == "更新コメント26.4"
        assert snaps[1]["ir_comment"] == "更新コメント26.1"

    def test_save_ir_comments_partial(self, populated_db):
        """一部のスナップショットのみ更新"""
        form = {"ir_comment_26.4": "26.4のみ更新"}
        helpers.save_ir_comments("3496", form)

        rec = helpers.get_research_detail("3496")
        snaps = rec["snapshots"]
        assert snaps[0]["ir_comment"] == "26.4のみ更新"
        assert snaps[1]["ir_comment"] == "順調"  # 未変更

    @pytest.mark.parametrize("form,expect_today", [
        ({"ir_comment_26.4": "新コメント"}, True),   # 変更あり → 分析日を当日に
        ({"ir_comment_26.4": "好調"}, False),        # 無変更再保存 → 分析日は不変
    ])
    def test_save_ir_comments_analysis_date(self, populated_db, form, expect_today):
        """IR分析コメントの実変更時のみ分析日を当日へ自動更新する"""
        helpers.save_ir_comments("3496", form)
        rec = helpers.get_research_detail("3496")
        expected = helpers._today_analysis_date() if expect_today else "11/13"
        assert rec["analysis_date_raw"] == expected


class TestHasRecentDisclosure:
    """has_recent_disclosure のテスト"""

    @staticmethod
    def _today():
        from datetime import datetime
        from ks_util import get_price_day
        return get_price_day(datetime.today())

    def test_empty_list(self):
        assert helpers.has_recent_disclosure([]) is False

    def test_within_7days(self):
        today = self._today()
        date_str = today.strftime("%m/%d")
        disclosures = [(date_str, "決算", "タイトル", "http://example.com")]
        assert helpers.has_recent_disclosure(disclosures, days=7) is True

    def test_exactly_7days_ago(self):
        from datetime import timedelta
        d = self._today() - timedelta(days=7)
        disclosures = [(d.strftime("%m/%d"), "決算", "タイトル", "http://example.com")]
        assert helpers.has_recent_disclosure(disclosures, days=7) is True

    def test_older_than_7days(self):
        from datetime import timedelta
        d = self._today() - timedelta(days=10)
        disclosures = [(d.strftime("%m/%d"), "決算", "タイトル", "http://example.com")]
        assert helpers.has_recent_disclosure(disclosures, days=7) is False

    def test_mixed_recent_and_old(self):
        from datetime import timedelta
        today = self._today()
        old = today - timedelta(days=20)
        recent = today - timedelta(days=3)
        disclosures = [
            (old.strftime("%m/%d"), "決算", "古い", "http://example.com"),
            (recent.strftime("%m/%d"), "決算", "新しい", "http://example.com"),
        ]
        assert helpers.has_recent_disclosure(disclosures, days=7) is True

    def test_invalid_date_skipped(self):
        disclosures = [("invalid", "決算", "タイトル", "http://example.com")]
        assert helpers.has_recent_disclosure(disclosures, days=7) is False

    def test_year_boundary(self, monkeypatch):
        """年跨ぎ: 今日より未来の MM/DD は前年扱い"""
        import webapp.helpers as h
        from datetime import date
        # 今日を 2026/1/3 に固定
        class _FakeDatetime:
            @staticmethod
            def today():
                class _D:
                    def __init__(self, y, m, d):
                        self._d = date(y, m, d)
                    def date(self):
                        return self._d
                return _D(2026, 1, 3)
        monkeypatch.setattr(h, "datetime", _FakeDatetime)
        monkeypatch.setattr(h, "get_price_day", lambda _: date(2026, 1, 3))
        # 12/28 は昨年扱いで6日前 → True
        disclosures = [("12/28", "決算", "昨年末", "http://example.com")]
        assert helpers.has_recent_disclosure(disclosures, days=7) is True


class TestSaveKessanCommentMatagi:
    """save_kessan_comment の held_before/after + kessan_matagi AND 判定 (issue #138)"""

    @pytest.fixture
    def setup_db(self, db_path, monkeypatch):
        """RESEARCH_SHELVE を tmp_path に差し替えて初期レコードを 1 件入れる"""
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr(helpers, "RESEARCH_SHELVE", db_path, raising=False)
        rec = rs.create_research_record("5032", "ANYCOLOR")
        rs.upsert_research_record(rec, db_path=db_path)
        # price_log は未登録でOK
        # calc_price_reaction (旧API) と calc_price_reactions (新API) の両方を差し替え。
        # 実コードは calc_price_reactions を呼ぶが、互換ラッパ経由を含めて空に固定する。
        monkeypatch.setattr(helpers, "calc_price_reaction", lambda c, k: "")
        monkeypatch.setattr(
            helpers,
            "calc_price_reactions",
            lambda c, k: {key: "" for key, _ in helpers.KESSAN_REACTION_PERIODS},
        )
        return db_path

    @pytest.fixture
    def today_2026_03_15(self, monkeypatch):
        """テスト用に get_price_day を 2026/3/15 に固定"""
        from datetime import date as _date
        monkeypatch.setattr(helpers, "get_price_day", lambda _: _date(2026, 3, 15))

    def _form(self, **overrides):
        base = {
            "kessanbi": "2026/03/11",  # today より前 → 決算後
            "quarter": "3",
            "pre_expectation": "○",
            "pre_outlook": "事前",
            "post_comment": "",
        }
        base.update(overrides)
        return base

    def test_past_entry_with_possess_sets_held_after_only(
        self, setup_db, today_2026_03_15, monkeypatch
    ):
        """過去の決算 + 現在保有 → held_after_kessan のみ True (before は False のまま)"""
        monkeypatch.setattr(helpers, "_is_possess_now", lambda c: True)
        entry = helpers.save_kessan_comment("5032", self._form())
        assert entry["held_before_kessan"] is False
        assert entry["held_after_kessan"] is True
        # AND 判定なので kessan_matagi は False
        assert entry["kessan_matagi"] is False

    def test_future_entry_with_possess_sets_held_before_only(
        self, setup_db, today_2026_03_15, monkeypatch
    ):
        """未来の決算 + 現在保有 → held_before_kessan のみ True"""
        monkeypatch.setattr(helpers, "_is_possess_now", lambda c: True)
        form = self._form(kessanbi="2026/04/20")
        entry = helpers.save_kessan_comment("5032", form)
        assert entry["held_before_kessan"] is True
        assert entry["held_after_kessan"] is False
        assert entry["kessan_matagi"] is False

    def test_new_entry_without_possess_sets_both_false(
        self, setup_db, today_2026_03_15, monkeypatch
    ):
        """新規作成時、保有してなければ held フラグは両方 False"""
        monkeypatch.setattr(helpers, "_is_possess_now", lambda c: False)
        entry = helpers.save_kessan_comment("5032", self._form())
        assert entry["held_before_kessan"] is False
        assert entry["held_after_kessan"] is False
        assert entry["kessan_matagi"] is False

    def test_two_phase_save_flips_matagi_by_and(
        self, setup_db, today_2026_03_15, monkeypatch
    ):
        """
        決算前に保有で保存 → held_before=True、
        時間を進めて決算後に保有で再保存 → held_after=True で AND で kessan_matagi=True
        """
        monkeypatch.setattr(helpers, "_is_possess_now", lambda c: True)
        # フェーズ1: today=2026/3/15, kessanbi=2026/4/20 (未来)
        from datetime import date as _date
        monkeypatch.setattr(helpers, "get_price_day", lambda _: _date(2026, 3, 15))
        form = self._form(kessanbi="2026/04/20")
        helpers.save_kessan_comment("5032", form)

        # フェーズ2: 時計進行、today=2026/4/25 で同じ kessanbi は過去に変わる
        monkeypatch.setattr(helpers, "get_price_day", lambda _: _date(2026, 4, 25))
        entry = helpers.save_kessan_comment("5032", form)
        assert entry["held_before_kessan"] is True
        assert entry["held_after_kessan"] is True
        assert entry["kessan_matagi"] is True

    def test_existing_true_is_not_downgraded(
        self, setup_db, today_2026_03_15, monkeypatch
    ):
        """既存 held_after=True / kessan_matagi=True は現在非保有でも下げない"""
        monkeypatch.setattr(helpers, "_is_possess_now", lambda c: True)
        # 1回目: 保有中で held_after を立てる
        helpers.save_kessan_comment("5032", self._form(pre_outlook="init"))
        # matagi を手動で True にしておく (二相統合の代用)
        monkeypatch.setattr(helpers, "_is_possess_now", lambda c: False)
        entry2 = helpers.save_kessan_comment(
            "5032", self._form(pre_outlook="update"),
        )
        # held_after が False に下がっていないこと
        assert entry2["held_after_kessan"] is True

    def test_form_override_wins(self, setup_db, today_2026_03_15, monkeypatch):
        """form 明示の kessan_matagi が最優先"""
        monkeypatch.setattr(helpers, "_is_possess_now", lambda c: True)
        form = self._form(kessan_matagi="1")
        entry = helpers.save_kessan_comment("5032", form)
        # held_after しか True にならないが、form override で kessan_matagi=True
        assert entry["kessan_matagi"] is True


class TestPersistKessanHeldFlags:
    """_persist_kessan_held_flags の挙動 (並行書き込み安全対応)"""

    @pytest.fixture
    def setup_db(self, db_path, monkeypatch):
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        rec = rs.create_research_record("5032", "ANYCOLOR")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/03/11",
                "quarter": 3,
                "pre_expectation": "○",
                "pre_outlook": "既存見通し",
                "post_price_change": "-15",
                "post_comment": "[E] -15% x",
                "kessan_matagi": False,
                "held_before_kessan": False,
                "held_after_kessan": False,
            },
        ]
        rs.upsert_research_record(rec, db_path=db_path)
        return db_path

    def test_promotes_held_after_only(self, setup_db):
        """held_after=True のみ指定すれば後側だけが True 化、matagi は False"""
        helpers._persist_kessan_held_flags([
            ("5032", "2026/03/11", 3, {"held_after_kessan": True}),
        ])
        loaded = rs.get_research_record("5032")
        entry = loaded["kessan_comments"][0]
        assert entry["held_after_kessan"] is True
        assert entry["held_before_kessan"] is False
        assert entry["kessan_matagi"] is False
        # 他フィールドは温存
        assert entry["pre_outlook"] == "既存見通し"

    def test_and_promotion_activates_matagi(self, setup_db):
        """held_before=True と held_after=True が両方立てば kessan_matagi も True"""
        # 先に held_before を立て、
        helpers._persist_kessan_held_flags([
            ("5032", "2026/03/11", 3, {"held_before_kessan": True}),
        ])
        # 次に held_after を立てる → AND で kessan_matagi=True
        helpers._persist_kessan_held_flags([
            ("5032", "2026/03/11", 3, {"held_after_kessan": True}),
        ])
        loaded = rs.get_research_record("5032")
        entry = loaded["kessan_comments"][0]
        assert entry["held_before_kessan"] is True
        assert entry["held_after_kessan"] is True
        assert entry["kessan_matagi"] is True

    def test_noop_when_no_match(self, setup_db):
        """未マッチのターゲットは黙ってスキップ"""
        helpers._persist_kessan_held_flags([
            ("5032", "2099/01/01", 1, {"held_after_kessan": True}),
        ])
        loaded = rs.get_research_record("5032")
        assert loaded["kessan_comments"][0]["held_after_kessan"] is False
        assert len(loaded["kessan_comments"]) == 1


class TestPriceReactionFromLog:
    """_price_reaction_from_log の N営業日後計算 (issue #133)"""

    def _make_log(self, kessan_dt, before_pr, after_prs):
        """決算日以下の終値 + 決算日より後の営業日終値リストから price_log を作る"""
        from datetime import timedelta as _td
        log = [(kessan_dt - _td(days=1), before_pr)]
        for i, pr in enumerate(after_prs, start=1):
            log.append((kessan_dt + _td(days=i), pr))
        return log

    def test_returns_1d_change_when_n_is_1(self):
        from datetime import date
        kessan = date(2026, 4, 1)
        log = self._make_log(kessan, 1000, [1032])
        assert helpers._price_reaction_from_log(log, kessan, n_business_days=1) == "+3.2"

    def test_returns_5d_change_when_n_is_5(self):
        from datetime import date
        kessan = date(2026, 4, 1)
        # 1000 → 1d後 1032, ..., 5d後 1051 (=+5.1%)
        log = self._make_log(kessan, 1000, [1032, 1040, 1045, 1048, 1051])
        assert helpers._price_reaction_from_log(log, kessan, n_business_days=5) == "+5.1"

    def test_returns_empty_when_n5_not_enough_log(self):
        from datetime import date
        kessan = date(2026, 4, 1)
        # 後ろが4本しか無い → n=5 で取得不可
        log = self._make_log(kessan, 1000, [1010, 1020, 1030, 1040])
        assert helpers._price_reaction_from_log(log, kessan, n_business_days=5) == ""

    def test_returns_empty_when_no_before_price(self):
        from datetime import date, timedelta
        kessan = date(2026, 4, 1)
        # 決算日以下の log が無い (全部 future)
        log = [(kessan + timedelta(days=i), 1000 + i) for i in range(1, 6)]
        assert helpers._price_reaction_from_log(log, kessan, n_business_days=1) == ""

    def test_negative_change_format(self):
        from datetime import date
        kessan = date(2026, 4, 1)
        log = self._make_log(kessan, 1000, [985])
        assert helpers._price_reaction_from_log(log, kessan, n_business_days=1) == "-1.5"

    def test_invalid_n_returns_empty(self):
        from datetime import date
        kessan = date(2026, 4, 1)
        log = self._make_log(kessan, 1000, [1032])
        assert helpers._price_reaction_from_log(log, kessan, n_business_days=0) == ""


class TestFormatReactionDigits:
    """_format_reaction の桁数ルール: |x|>=10 は整数 / <10 は小数1桁"""

    @pytest.mark.parametrize("before,after,expected", [
        # |x| < 10 → 小数1桁
        (1000, 1032, "+3.2"),
        (1000, 985, "-1.5"),
        (1000, 1099, "+9.9"),
        (1000, 999, "-0.1"),
        # |x| >= 10 → 整数
        (1000, 1100, "+10"),
        (1000, 899, "-10"),
        (1000, 1162, "+16"),
        (1000, 1513, "+51"),
        (1000, 700, "-30"),
    ])
    def test_format_rule(self, before, after, expected):
        assert helpers._format_reaction(before, after) == expected


class TestCalcPriceReactions:
    """calc_price_reactions の dict 返却 (issue #133)"""

    def test_returns_dict_with_all_periods(self, monkeypatch):
        from datetime import date, timedelta
        kessan = date(2026, 4, 1)
        log = [(kessan - timedelta(days=1), 1000)]
        # 1d=+3.2, 5d=+5.1, 20d=+12 (>=10 で整数表記)
        prs = [1032, 1040, 1045, 1048, 1051,
               1055, 1060, 1062, 1065, 1070,
               1075, 1078, 1082, 1085, 1090,
               1095, 1100, 1105, 1110, 1120]
        for i, pr in enumerate(prs, start=1):
            log.append((kessan + timedelta(days=i), pr))
        monkeypatch.setattr(helpers, "get_stock_data", lambda c: {"price_log": log})
        result = helpers.calc_price_reactions("5032", "2026/04/01")
        assert result == {"1d": "+3.2", "5d": "+5.1", "20d": "+12"}

    def test_invalid_kessanbi_returns_empty_dict(self):
        result = helpers.calc_price_reactions("5032", "invalid-date")
        assert result == {"1d": "", "5d": "", "20d": ""}

    def test_partial_log_returns_partial_dict(self, monkeypatch):
        from datetime import date, timedelta
        kessan = date(2026, 4, 1)
        # 後ろ1本しか無い → 1d は取れて 5d / 20d は ""
        log = [(kessan - timedelta(days=1), 1000), (kessan + timedelta(days=1), 1050)]
        monkeypatch.setattr(helpers, "get_stock_data", lambda c: {"price_log": log})
        result = helpers.calc_price_reactions("5032", "2026/04/01")
        assert result["1d"] == "+5.0"
        assert result["5d"] == ""
        assert result["20d"] == ""


class TestNormalizePostPriceChanges:
    """normalize_kessan_post_price_changes の後方互換正規化 (issue #133)"""

    def test_new_format_passthrough(self):
        entry = {"post_price_changes": {"1d": "+3", "5d": "+5", "20d": "+12"}}
        result = rs.normalize_kessan_post_price_changes(entry)
        assert result == {"1d": "+3", "5d": "+5", "20d": "+12"}

    def test_old_format_lifts_to_1d(self):
        entry = {"post_price_change": "-15"}
        result = rs.normalize_kessan_post_price_changes(entry)
        assert result == {"1d": "-15", "5d": "", "20d": ""}

    def test_both_present_prefers_new(self):
        entry = {
            "post_price_change": "-15",
            "post_price_changes": {"1d": "+2", "5d": "+3", "20d": "+5"},
        }
        result = rs.normalize_kessan_post_price_changes(entry)
        assert result == {"1d": "+2", "5d": "+3", "20d": "+5"}

    def test_neither_present_returns_empty(self):
        result = rs.normalize_kessan_post_price_changes({})
        assert result == {"1d": "", "5d": "", "20d": ""}

    def test_partial_new_format_filled_with_empty(self):
        entry = {"post_price_changes": {"1d": "+3"}}  # 5d / 20d 欠落
        result = rs.normalize_kessan_post_price_changes(entry)
        assert result == {"1d": "+3", "5d": "", "20d": ""}


class TestSaveKessanCommentMultiPeriod:
    """save_kessan_comment の dict 化 + 期間別ガード (issue #133)"""

    @pytest.fixture
    def setup_db(self, db_path, monkeypatch):
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr(helpers, "RESEARCH_SHELVE", db_path, raising=False)
        rec = rs.create_research_record("5032", "ANYCOLOR")
        rs.upsert_research_record(rec, db_path=db_path)
        from datetime import date as _date
        monkeypatch.setattr(helpers, "get_price_day", lambda _: _date(2026, 4, 25))
        monkeypatch.setattr(helpers, "_is_possess_now", lambda c: False)
        return db_path

    def _form(self, **overrides):
        base = {
            "kessanbi": "2026/03/11",
            "quarter": "3",
            "pre_expectation": "○",
            "pre_outlook": "事前",
            "post_comment": "",
        }
        base.update(overrides)
        return base

    def test_new_entry_saves_post_price_changes_dict(self, setup_db, monkeypatch):
        """新規保存時、post_price_changes が dict で保存され post_price_change は含まれない"""
        monkeypatch.setattr(
            helpers, "calc_price_reactions",
            lambda c, k: {"1d": "+3.2", "5d": "+5.1"},
        )
        entry = helpers.save_kessan_comment("5032", self._form())
        assert entry["post_price_changes"] == {"1d": "+3.2", "5d": "+5.1"}
        # 旧キーは新規エントリには含めない
        assert "post_price_change" not in entry

    def test_overwrite_keeps_existing_5d_when_new_calc_fails(self, setup_db, monkeypatch):
        """既存に 5d=+5.1 がある状態で再計算が 5d="" を返したら、5d は既存値を保持"""
        # フェーズ1: 両期間取れる
        monkeypatch.setattr(
            helpers, "calc_price_reactions",
            lambda c, k: {"1d": "+3.2", "5d": "+5.1"},
        )
        helpers.save_kessan_comment("5032", self._form())
        # フェーズ2: 5d だけ取れず "" になる
        monkeypatch.setattr(
            helpers, "calc_price_reactions",
            lambda c, k: {"1d": "+4.0", "5d": ""},
        )
        entry = helpers.save_kessan_comment("5032", self._form())
        assert entry["post_price_changes"]["1d"] == "+4.0"
        # 既存の +5.1 が保持されている
        assert entry["post_price_changes"]["5d"] == "+5.1"

    def test_overwrite_legacy_record_lifts_1d_value(self, setup_db, monkeypatch):
        """既存が旧 post_price_change のみ持つレコードを上書きする時、1d 既存値が保持される"""
        # 旧形式のみのレコードを直接挿入
        rec = rs.get_research_record("5032")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/03/11",
                "quarter": 3,
                "pre_expectation": "○",
                "pre_outlook": "init",
                "post_price_change": "-7.5",  # 旧形式のみ
                "post_comment": "",
                "kessan_matagi": False,
                "held_before_kessan": False,
                "held_after_kessan": False,
            },
        ]
        rs.upsert_research_record(rec)
        # 新計算が両方 "" を返す → 既存 1d="-7.5" が保持されるはず
        monkeypatch.setattr(
            helpers, "calc_price_reactions",
            lambda c, k: {"1d": "", "5d": ""},
        )
        entry = helpers.save_kessan_comment("5032", self._form(pre_outlook="updated"))
        assert entry["post_price_changes"]["1d"] == "-7.5"
        assert entry["post_price_changes"]["5d"] == ""

    def test_overwrite_preserves_pts_key(self, setup_db, monkeypatch):
        """既存エントリに PTS キーがある状態で save_kessan_comment しても消えない (issue #154)"""
        # 既存に PTS 入りで 1 件
        rec = rs.get_research_record("5032")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/03/11",
                "quarter": 3,
                "pre_expectation": "○",
                "pre_outlook": "init",
                "post_price_changes": {"pts": "+2.5", "1d": "+3.2", "5d": ""},
                "post_comment": "",
                "kessan_matagi": False,
                "held_before_kessan": False,
                "held_after_kessan": False,
            },
        ]
        rs.upsert_research_record(rec)
        # webapp で再保存 (calc_price_reactions は 1d/5d だけ返す)
        monkeypatch.setattr(
            helpers, "calc_price_reactions",
            lambda c, k: {"1d": "+4.0", "5d": "+5.1"},
        )
        entry = helpers.save_kessan_comment("5032", self._form(pre_outlook="updated"))
        # 1d/5d は新値で更新、PTS キーは既存値を維持
        assert entry["post_price_changes"]["1d"] == "+4.0"
        assert entry["post_price_changes"]["5d"] == "+5.1"
        assert entry["post_price_changes"]["pts"] == "+2.5"


class TestUpsertKessanPtsChange:
    """upsert_kessan_pts_change のテスト (issue #154)"""

    @pytest.fixture
    def setup_db(self, db_path, monkeypatch):
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr(helpers, "RESEARCH_SHELVE", db_path, raising=False)
        return db_path

    def test_creates_new_entry_when_no_kessan_comment(self, setup_db, monkeypatch):
        """既存 kessan_comments が空の銘柄に PTS を upsert → 新規エントリ作成"""
        rec = rs.create_research_record("5032", "ANYCOLOR")
        rs.upsert_research_record(rec)
        entry = helpers.upsert_kessan_pts_change("5032", "2026/04/30", 4, "+2.5")
        assert entry["kessanbi"] == "2026/04/30"
        assert entry["quarter"] == 4
        assert entry["post_price_changes"] == {"pts": "+2.5"}
        # 永続化されていること
        loaded = rs.get_research_record("5032")
        assert loaded["kessan_comments"][0]["post_price_changes"]["pts"] == "+2.5"

    def test_updates_existing_entry_pts_only(self, setup_db, monkeypatch):
        """既存 (kessanbi, quarter) エントリの PTS のみ更新、他キーは保持"""
        rec = rs.create_research_record("5032", "ANYCOLOR")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/04/30",
                "quarter": 4,
                "pre_expectation": "◎",
                "pre_outlook": "強気",
                "post_price_changes": {"1d": "", "5d": ""},
                "post_comment": "",
                "kessan_matagi": False,
                "held_before_kessan": False,
                "held_after_kessan": False,
            },
        ]
        rs.upsert_research_record(rec)
        entry = helpers.upsert_kessan_pts_change("5032", "2026/04/30", 4, "-1.8")
        assert entry["post_price_changes"]["pts"] == "-1.8"
        # 他フィールドは保持
        assert entry["pre_expectation"] == "◎"
        assert entry["pre_outlook"] == "強気"

    def test_creates_record_when_research_record_missing(
        self, setup_db, monkeypatch
    ):
        """research_shelve に未登録 → add_stock 経由で先行登録される"""
        # add_stock の中身は stocks_shelve に依存するためモック
        called = {"add_stock": 0}

        def fake_add_stock(code_s):
            # add_stock が呼ばれたら、空レコードを直接作る
            r = rs.create_research_record(code_s, "TEST")
            rs.upsert_research_record(r)
            called["add_stock"] += 1
            return code_s

        monkeypatch.setattr(helpers, "add_stock", fake_add_stock)
        entry = helpers.upsert_kessan_pts_change("5032", "2026/04/30", 4, "+2.5")
        assert called["add_stock"] == 1
        assert entry["post_price_changes"]["pts"] == "+2.5"

    def test_rejects_invalid_kessanbi(self, setup_db):
        rec = rs.create_research_record("5032", "ANYCOLOR")
        rs.upsert_research_record(rec)
        with pytest.raises(ValueError):
            helpers.upsert_kessan_pts_change("5032", "2026-04-30", 4, "+2.5")

    def test_separate_quarter_creates_new_entry(self, setup_db):
        """同じ kessanbi でも quarter が違えば別エントリ"""
        rec = rs.create_research_record("5032", "ANYCOLOR")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/04/30",
                "quarter": 4,
                "pre_expectation": "",
                "pre_outlook": "",
                "post_price_changes": {"pts": "+2.5"},
                "post_comment": "",
                "kessan_matagi": False,
                "held_before_kessan": False,
                "held_after_kessan": False,
            },
        ]
        rs.upsert_research_record(rec)
        helpers.upsert_kessan_pts_change("5032", "2026/04/30", 1, "+5.0")
        loaded = rs.get_research_record("5032")
        # 2 エントリある (q=4 と q=1)
        assert len(loaded["kessan_comments"]) == 2
        quarters = sorted(int(e["quarter"]) for e in loaded["kessan_comments"])
        assert quarters == [1, 4]


class TestUpsertKessanPtsChangeFallback:
    """issue #207: quarter=0 引数のフォールバックマッチング (本番経路 make_stock_db.py:1708)。

    cron で kessan_quarter 取得失敗 → q=0 で呼ばれたとき、同 kessanbi の
    最大 quarter エントリにマージし重複 append を防ぐ。
    """

    @pytest.fixture
    def setup_db(self, db_path, monkeypatch):
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr(helpers, "RESEARCH_SHELVE", db_path, raising=False)
        return db_path

    def test_quarter_zero_merges_into_existing_quarter4(self, setup_db):
        """q=4 メモ既存 → q=0 PTS upsert で同エントリに pts 追記、append されない"""
        rec = rs.create_research_record("7717", "ブイ・テクノロジー")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/05/12", "quarter": 4,
                "pre_expectation": "◎", "pre_outlook": "強気",
                "post_price_changes": {"1d": "", "5d": ""},
                "post_comment": "[B] 好決算", "kessan_matagi": False,
                "held_before_kessan": False, "held_after_kessan": False,
            },
        ]
        rs.upsert_research_record(rec)
        helpers.upsert_kessan_pts_change("7717", "2026/05/12", 0, "+11.82")
        loaded = rs.get_research_record("7717")
        assert len(loaded["kessan_comments"]) == 1
        e = loaded["kessan_comments"][0]
        assert e["quarter"] == 4  # q=4 のまま
        assert e["pre_outlook"] == "強気"
        assert e["post_comment"] == "[B] 好決算"
        assert e["post_price_changes"]["pts"] == "+11.82"

    def test_pts_only_overwrites_pts_field(self, setup_db):
        """q=0 フォールバックマージで post_comment 等は変更されない"""
        rec = rs.create_research_record("7717", "TEST")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/05/12", "quarter": 4,
                "pre_outlook": "メモ", "post_comment": "コメ",
                "post_price_changes": {"pts": "+1.0", "1d": "+0.5", "5d": ""},
            },
        ]
        rs.upsert_research_record(rec)
        helpers.upsert_kessan_pts_change("7717", "2026/05/12", 0, "+11.82")
        loaded = rs.get_research_record("7717")
        e = loaded["kessan_comments"][0]
        assert e["pre_outlook"] == "メモ"
        assert e["post_comment"] == "コメ"
        # 1d は保持、pts のみ上書き
        assert e["post_price_changes"]["1d"] == "+0.5"
        assert e["post_price_changes"]["pts"] == "+11.82"

    def test_quarter_zero_picks_max_quarter_when_multiple(self, setup_db):
        """同 kessanbi で q=2 と q=4 がある時 q=4 を選ぶ"""
        rec = rs.create_research_record("7717", "TEST")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/05/12", "quarter": 2,
                "pre_outlook": "Q2", "post_price_changes": {},
            },
            {
                "kessanbi": "2026/05/12", "quarter": 4,
                "pre_outlook": "Q4", "post_price_changes": {},
            },
        ]
        rs.upsert_research_record(rec)
        helpers.upsert_kessan_pts_change("7717", "2026/05/12", 0, "+9.99")
        loaded = rs.get_research_record("7717")
        # q=2 と q=4 は維持 (新規 append しない)
        assert len(loaded["kessan_comments"]) == 2
        # q=4 に pts が入っている
        for e in loaded["kessan_comments"]:
            if int(e["quarter"]) == 4:
                assert e["post_price_changes"]["pts"] == "+9.99"
                assert e["pre_outlook"] == "Q4"
            elif int(e["quarter"]) == 2:
                assert e["post_price_changes"].get("pts", "") == ""

    def test_quarter_zero_appends_when_no_kessanbi_match(self, setup_db):
        """該当 kessanbi のエントリなし → 新規 append (従来挙動互換)"""
        rec = rs.create_research_record("7717", "TEST")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2025/02/14", "quarter": 4,
                "pre_outlook": "別決算日メモ",
            },
        ]
        rs.upsert_research_record(rec)
        helpers.upsert_kessan_pts_change("7717", "2026/05/12", 0, "+1.5")
        loaded = rs.get_research_record("7717")
        assert len(loaded["kessan_comments"]) == 2
        # 新規 append された方
        new_entry = next(
            e for e in loaded["kessan_comments"] if e["kessanbi"] == "2026/05/12"
        )
        assert int(new_entry["quarter"]) == 0
        assert new_entry["post_price_changes"]["pts"] == "+1.5"

    def test_explicit_quarter_appends_when_no_match(self, setup_db):
        """quarter=2 引数で完全一致なし → 従来通り新規 append (フォールバックしない)"""
        rec = rs.create_research_record("7717", "TEST")
        rec["kessan_comments"] = [
            {
                "kessanbi": "2026/05/12", "quarter": 4,
                "pre_outlook": "Q4 メモ",
            },
        ]
        rs.upsert_research_record(rec)
        helpers.upsert_kessan_pts_change("7717", "2026/05/12", 2, "+3.3")
        loaded = rs.get_research_record("7717")
        # フォールバックせず q=4 と q=2 の 2 件
        assert len(loaded["kessan_comments"]) == 2
        quarters = sorted(int(e["quarter"]) for e in loaded["kessan_comments"])
        assert quarters == [2, 4]


# ==================================================
# 条件付き書式 (issue #177)
# ==================================================
from datetime import date  # noqa: E402

C = helpers.PORTFOLIO_COLORS  # 短縮エイリアス
TODAY = date(2026, 5, 10)    # テスト用固定基準日


class TestComputeCellStyles:
    """compute_cell_styles のユニットテスト (issue #177)

    各ルールの「色が付く代表値」「色が付かない境界値」を parametrize テーブルで集約。
    複雑な特殊ケース (優先順位、空欄処理、未来日処理など) は別関数で個別検証。
    """

    # ----- 数値しきい値系: 1ルール = (色付く代表, 色つかない境界) -----
    @pytest.mark.parametrize(
        "row, field, expected",
        [
            # 順位 (rank<300 で 濃黄、=300 で色なし)
            ({"rank": 299}, "rank", f"background:{C['濃黄']}"),
            ({"rank": 300}, "rank", None),
            ({"rank": None}, "rank", None),
            # 売上成長 (>=30 で 薄黄)
            ({"sales_growth_raw": 30}, "sales_growth", f"background:{C['薄黄']}"),
            ({"sales_growth_raw": 29}, "sales_growth", None),
            # 利益成長 (>=30 で 薄黄)
            ({"profit_growth_raw": 30}, "profit_growth", f"background:{C['薄黄']}"),
            ({"profit_growth_raw": 29}, "profit_growth", None),
            # 理論株価乖離 (>50)
            ({"theoretical_diff_raw": 51}, "theoretical_diff", f"background:{C['薄黄']}"),
            ({"theoretical_diff_raw": 50}, "theoretical_diff", None),
            # 配当 (>=5 濃黄 / >3 薄黄 / =3 色なし)
            ({"dividend_raw": 5.0}, "dividend", f"background:{C['濃黄']}"),
            ({"dividend_raw": 4.0}, "dividend", f"background:{C['薄黄']}"),
            ({"dividend_raw": 3.0}, "dividend", None),
            # RS (>80 濃黄 / >=70 薄黄 / 80 ちょうどは薄黄)
            ({"rs_raw": 81}, "rs", f"background:{C['濃黄']}"),
            ({"rs_raw": 80}, "rs", f"background:{C['薄黄']}"),
            ({"rs_raw": 70}, "rs", f"background:{C['薄黄']}"),
            ({"rs_raw": 69}, "rs", None),
            # 進捗率乖離 (営利>=20 で 濃黄、<20 で色なし)
            ({"progress_diff_eiri_raw": 20, "gyoseki_quarity_expr": ""}, "progress_diff",
             f"background:{C['濃黄']}"),
            ({"progress_diff_eiri_raw": 19, "gyoseki_quarity_expr": ""}, "progress_diff", None),
            # ステージ (2S=濃黄 単色 / 3S=水色 単色 / 4S=青 単色 + 白文字)
            ({"memo": {"stage": "2S(3T)"}}, "stage", f"background:{C['濃黄']}"),
            ({"memo": {"stage": "3S"}}, "stage", f"background:{C['水色']}"),
            ({"memo": {"stage": "4S"}}, "stage", f"background:{C['青']};color:#fff"),
            ({"memo": {"stage": ""}}, "stage", None),
            # 時価総額 (カテゴリ "中"/"大" → 薄黄、それ以外なし)
            ({"market_cap_category": "中"}, "market_cap", f"background:{C['薄黄']}"),
            ({"market_cap_category": "大"}, "market_cap", f"background:{C['薄黄']}"),
            ({"market_cap_category": "極小"}, "market_cap", None),
            ({"market_cap_category": "特大"}, "market_cap", None),  # "大" 完全一致のみ
            ({"market_cap_category": None}, "market_cap", None),
        ],
    )
    def test_simple_threshold_rules(self, row, field, expected):
        """単純な数値しきい値・カテゴリマッチング系のルール。"""
        styles = helpers.compute_cell_styles(row, today=TODAY)
        if expected is None:
            assert field not in styles
        else:
            assert styles[field] == expected

    # ----- PER の PEG 的指標 (利益成長 + 配当)/PER > 1 → 薄黄 -----
    @pytest.mark.parametrize(
        "per, growth, dividend, expected_color",
        [
            (20, 30, 1.0, f"background:{C['薄黄']}"),    # (30+1)/20 = 1.55 > 1
            (20, 20, 0.0, None),                          # (20+0)/20 = 1.0 (> なので no color)
            (0, 30, 1.0, None),                           # PER 0 → no color
            (20, None, 1.0, None),                        # 成長 None → no color
            (3.3, 232, None, f"background:{C['薄黄']}"),  # 配当 None は 0 扱い: (232+0)/3.3 > 1
            (30, 25, None, None),                         # 配当 None × 低成長 → 色なし
        ],
    )
    def test_per_peg_rule(self, per, growth, dividend, expected_color):
        styles = helpers.compute_cell_styles(
            {"per_raw": per, "profit_growth_raw": growth, "dividend_raw": dividend},
            today=TODAY,
        )
        if expected_color is None:
            assert "per" not in styles
        else:
            assert styles["per"] == expected_color

    # ----- トレンド (Stage 2コア未達は記号表示より優先) -----
    @pytest.mark.parametrize(
        "row, expected",
        [
            ({"trend_template": "◎pr>ma10", "trend_template_misses": []}, f"background:{C['濃黄']}"),
            ({"trend_template": "◯RS", "trend_template_misses": []}, f"background:{C['薄黄']}"),
            (
                {"trend_template": "◯", "trend_template_misses": ["pr>ma30,40"]},
                f"background:{C['水色']}",
            ),
            (
                {"trend_template": "◯", "trend_template_misses": ["pr>ma30,40", "ma40Up"]},
                f"background:{C['水色']}",
            ),
            (
                {"trend_template": "▲", "trend_template_misses": ["pr>ma30,40", "ma30>ma40", "ma40Up"]},
                f"background:{C['青']}",
            ),
            (
                {"trend_template": "", "trend_template_misses": [
                    "pr>ma10", "pr>ma30,40", "ma30>ma40", "ma40Up",
                    "ma10>ma30,40", "high(low)52", "RS",
                ]},
                f"background:{C['青']}",
            ),
            (
                {"trend_template": "◯", "trend_template_misses": ["RS"]},
                f"background:{C['薄黄']}",
            ),
            ({"trend_template": "×", "trend_template_misses": []}, None),
            ({"trend_template": "—"}, f"background:{C['赤']}"),       # 未評価/データ欠損
            ({"trend_template": ""}, f"background:{C['赤']}"),
            ({"trend_template": "◎◯", "trend_template_misses": ["pr>ma30,40", "ma40Up"]}, f"background:{C['水色']}"),
            ({"trend_template": "▲", "trend_template_misses": []}, None),  # 対象外記号
        ],
    )
    def test_trend_template_rule(self, row, expected):
        styles = helpers.compute_cell_styles(row, today=TODAY)
        if expected is None:
            assert "trend_template" not in styles
        else:
            assert styles["trend_template"] == expected

    # ----- シグナル (赤 > 青背景 > 青文字色 の優先順位) -----
    @pytest.mark.parametrize(
        "tags, expected",
        [
            ("最", f"background:{C['赤']};color:#fff"),
            ("早売", f"background:{C['青']};color:#fff"),
            ("押", f"color:{C['青']}"),
            ("早売/押", f"background:{C['青']};color:#fff"),   # 早売背景 > 押し目文字
            ("", None),
        ],
    )
    def test_signal_priority(self, tags, expected):
        styles = helpers.compute_cell_styles({"tags": tags}, today=TODAY)
        if expected is None:
            assert "tags" not in styles
        else:
            assert styles["tags"] == expected

    def test_signal_cell_uses_signal_display_style(self):
        """ポ/ブの赤背景は新シグナル列に移す"""
        style = "background:rgba(234,67,53,0.85);color:#fff"
        styles = helpers.compute_cell_styles(
            {"tags": "高", "signal_mark": "ポ/ブ", "signal_display": {"style": style}},
            today=TODAY,
        )
        assert "tags" not in styles
        assert styles["signal"] == style


class TestFormatTagsTooltip:
    """タグ列 tooltip の補助文言"""

    # tooltip の理由は make_signal が判定時点で書き出すので、表示側だけでなく
    # 判定側を通して「タグが出た条件と文言が一致するか」まで検証する。
    @pytest.mark.parametrize(
        "tags, reasons, include_monthly, expected_parts, excluded_parts",
        [
            # 理由を持たないタグ (押/早売) も TAG_DESCRIPTIONS の説明が出る
            (["押", "早売"], {}, False,
             [helpers.TAG_DESCRIPTIONS["押"], helpers.TAG_DESCRIPTIONS["早売"]], []),
            # new_high 由来の結合トークン (直最) は個別の説明へ展開する
            (["直最"], {}, False,
             [helpers.TAG_DESCRIPTIONS["直"], helpers.TAG_DESCRIPTIONS["最"]], []),
            # 複数まとめ理由 (高/出) は説明に加えて掲載日行も残す
            (["高", "出"], {"高/出": "株探リスト掲載 2026-11-30"}, False,
             [helpers.TAG_DESCRIPTIONS["高"], helpers.TAG_DESCRIPTIONS["出"],
              "高/出: 株探リスト掲載 2026-11-30"], []),
            # 月足タグは include_monthly=False (一覧) では除外、True (詳細) では含める
            (["押", "月破"], {}, False,
             [helpers.TAG_DESCRIPTIONS["押"]], ["月破:"]),
            (["押", "月破"], {}, True,
             [helpers.TAG_DESCRIPTIONS["押"], helpers.MONTHLY_TAG_DESCRIPTIONS["月破"]], []),
        ],
    )
    def test_format_tags_tooltip_expands_descriptions(
        self, tags, reasons, include_monthly, expected_parts, excluded_parts,
    ):
        tip = helpers._format_tags_tooltip(reasons, tags=tags, include_monthly=include_monthly)
        for part in expected_parts:
            assert part in tip
        for part in excluded_parts:
            assert part not in tip

    def test_rank_jump_reason_shows_actual_compared_date(self):
        """昇の比較相手は「5日以上前の最初のログ」なので、説明に実日付を併記する。"""
        from make_stock_db import make_signal, recent_weekday

        latest = recent_weekday(_dt.datetime.today())
        old_day = latest - _dt.timedelta(days=7)  # 5日前のログが欠けている状況
        stock = {
            "trend_template": [],
            "stock_rank_log": [
                (latest, 50), (latest - _dt.timedelta(days=1), 55), (old_day, 200),
            ],
        }
        reasons = {}
        _signal, tags = make_signal(stock, reasons=reasons)
        assert tags == ["昇"]
        assert helpers._format_tags_tooltip(reasons, tags=tags) == (
            "%s (順位 200位(%s) → 50位)"
            % (helpers.TAG_DESCRIPTIONS["昇"], old_day.strftime("%m/%d"))
        )

    def test_extract_indicators_populates_readable_tag_and_signal_tooltips(self):
        """一覧用の抽出結果に早売の説明と人間向けシグナル tooltip が入る。"""
        now = _dt.datetime.now()
        po_day = (now - _dt.timedelta(days=1)).strftime("%m/%d")
        stock = {
            "ma10_break_confirmed": True,
            "pocket_pivot": [f"{po_day},0"],
            "trend_template": [],
            "access_date_price": now,
            "rs_raw": 0.5,
        }
        ind = helpers._extract_indicators_for_portfolio(stock)
        assert helpers.TAG_DESCRIPTIONS["早売"] in ind["tags_tooltip"]
        assert "押し目買い圧" in ind["signal_full"]

    @pytest.mark.parametrize(
        "tags, expected_tags, expected_monthly",
        [
            # 月足タグはタグ列から除かれ、月足列に回る
            (["押", "月破"], "押", "月破"),
            (["月高"], "—", "月高"),
            # 月足タグが無ければ月足列は "—"、タグ列はそのまま
            (["押", "早売"], "押/早売", "—"),
            ([], "—", "—"),
        ],
    )
    def test_monthly_tags_split_out_of_tags_column(self, tags, expected_tags, expected_monthly):
        assert helpers._format_tags({"code_s": "1234"}, tags) == expected_tags
        assert helpers._format_monthly_tag(tags) == expected_monthly

    # ----- 進捗率乖離: 収と利が両方=赤(注目) 単独 / eiri≧20 = 濃黄 単独 / 両該当=左右分割 -----
    @pytest.mark.parametrize("tags,expected", [
        ("<収利>", f"background:{C['赤']};color:#fff"),
        ("<収利率>", f"background:{C['赤']};color:#fff"),
        ("<収率>", None),  # 収と利がそろわなければ色を付けない (issue #121)
        ("", None),
    ])
    def test_progress_diff_sales_and_profit(self, tags, expected):
        """売上と利益がそろって3Q加速 (タグに収と利) で eiri 不該当: 赤 (注目) 単色 + 白文字"""
        styles = helpers.compute_cell_styles(
            {"progress_diff_eiri_raw": 10,
             "gyoseki_quarity_expr": "[A]5±8%,2±6%[Q]-5±12%,1±8%" + tags},
            today=TODAY,
        )
        assert styles.get("progress_diff") == expected

    def test_progress_diff_c3_and_eiri_split(self):
        """収と利 + eiri≧20 両該当: 左半分=赤 / 右半分=濃黄 の linear-gradient"""
        styles = helpers.compute_cell_styles(
            {"progress_diff_eiri_raw": 30, "gyoseki_quarity_expr": "[A]5±8%,2±6%[Q]-5±12%,1±8%<収利>"},
            today=TODAY,
        )
        assert styles["progress_diff"] == (
            f"background:linear-gradient(to right,"
            f"{C['赤']} 50%,{C['濃黄']} 50%)"
        )

    # ----- ステージ: 2 つ併存は強い順に左 -----
    @pytest.mark.parametrize(
        "stage, expected",
        [
            # 2S + 3S → 左 2S(濃黄) / 右 3S(水色) (注: 強い=数字大の S なので 3S が左)
            ("2S/3S", (
                f"background:linear-gradient(to right,"
                f"{C['水色']} 50%,{C['濃黄']} 50%)"
            )),
            # 3S + 4S → 左 4S(青) / 右 3S(水色)
            ("3S/4S", (
                f"background:linear-gradient(to right,"
                f"{C['青']} 50%,{C['水色']} 50%)"
            )),
            # 2S + 4S → 左 4S(青) / 右 2S(濃黄)
            ("2S/4S", (
                f"background:linear-gradient(to right,"
                f"{C['青']} 50%,{C['濃黄']} 50%)"
            )),
        ],
    )
    def test_stage_split_two_marks(self, stage, expected):
        styles = helpers.compute_cell_styles({"memo": {"stage": stage}}, today=TODAY)
        assert styles["stage"] == expected

    # ----- 決算日 ±1ヶ月 + 3Q → 濃黄、それ以外 → 薄黄/色なし -----
    @pytest.mark.parametrize(
        "kessanbi, today, quarter, expected",
        [
            # 内: 更新日 4/26 ± 1ヶ月以内 (5/14)
            (date(2026, 5, 14), TODAY, "3Q", f"background:{C['濃黄']}"),  # 3Q → 濃黄
            (date(2026, 5, 14), TODAY, "1Q", f"background:{C['薄黄']}"),  # 1Q → 薄黄
            # 内: 決算日が更新日より前 (5/20 - 5/10 = 10日)
            (date(2026, 5, 10), date(2026, 6, 15), "1Q", f"background:{C['薄黄']}"),
            # 外: 1ヶ月超
            (date(2026, 6, 30), TODAY, "3Q", None),
            (date(2026, 4, 10), date(2026, 6, 15), "1Q", None),  # 40日前
            # データなし
            (None, TODAY, "3Q", None),
        ],
    )
    def test_kessanbi_rule(self, kessanbi, today, quarter, expected):
        update_md = "4/26" if today == TODAY else "5/20"
        row = {
            "kessanbi_raw": kessanbi,
            "memo": {"last_research_update": update_md},
            "quarter": quarter,
        }
        styles = helpers.compute_cell_styles(row, today=today)
        if expected is None:
            assert "kessanbi_md" not in styles
        else:
            assert styles["kessanbi_md"] == expected

    # ----- 更新日 (14日前 薄灰 / 30日前 濃灰 / 未来日は前年扱い) -----
    @pytest.mark.parametrize(
        "md, expected",
        [
            ("4/26", f"background:{C['薄灰']}"),   # 14日前
            ("4/10", f"background:{C['濃灰']}"),   # 30日前
            ("5/5", None),                          # 5日前 → 色なし
            ("6/1", f"background:{C['濃灰']}"),    # 未来日 → 前年扱い (約11ヶ月前)
            ("—", None),
        ],
    )
    def test_last_research_update_rule(self, md, expected):
        styles = helpers.compute_cell_styles(
            {"memo": {"last_research_update": md}}, today=TODAY,
        )
        if expected is None:
            assert "last_research_update" not in styles
        else:
            assert styles["last_research_update"] == expected

    # ----- 統合: 空 row / today デフォルト -----
    def test_empty_row_only_trend_data_missing_red(self):
        """空 row では trend_template が欠損扱いで赤のみ付く"""
        styles = helpers.compute_cell_styles({}, today=TODAY)
        assert styles == {"trend_template": f"background:{C['赤']}"}

    def test_default_today_uses_date_today(self):
        """today 省略時は date.today() を使う (落ちないことの確認)"""
        styles = helpers.compute_cell_styles({"rank": 100})
        assert styles["rank"] == f"background:{C['濃黄']}"


class TestMarketCapCategory:
    """_market_cap_category のユニットテスト

    境界値 (99/100/399/400/999/1000/2999/3000) と異常値を parametrize で集約。
    """

    @pytest.mark.parametrize(
        "billion_yen, expected",
        [
            (99, "極小"),       # 100 未満
            (100, "小"),         # 境界
            (399, "小"),
            (400, "中"),         # 境界
            (999, "中"),
            (1000, "大"),        # 境界
            (2999, "大"),
            (3000, "特大"),      # 境界
            (None, None),
            ("abc", None),       # 非数値
        ],
    )
    def test_category(self, billion_yen, expected):
        assert helpers._market_cap_category(billion_yen) == expected


class TestFormatPer:
    """_format_per のユニットテスト (二桁以上は整数、一桁は小数1桁)

    境界 10 / 一桁 / 二桁 / 不正値 を parametrize で集約。
    """

    @pytest.mark.parametrize(
        "value, expected",
        [
            (10, "10"),       # 境界 (二桁扱い)
            (10.0, "10"),
            (25.6, "26"),     # 四捨五入
            (9.9, "9.9"),     # 一桁
            (3, "3.0"),       # 整数でも一桁は小数表記
            (0, "0.0"),
            (-3.5, "-3.5"),   # 負値
            (None, "—"),
            ("25", "—"),      # 不正値
        ],
    )
    def test_format(self, value, expected):
        assert helpers._format_per(value) == expected


class TestProgressQuarterAndDiff:
    """_progress_quarter_and_diff の quarter_label 表示テスト"""

    def test_quarter_zero_returns_0q(self, monkeypatch):
        """1Q 未発表 (quarter=0) は '0Q' を表示する (旧仕様の '—' から変更)"""
        # calc_progress_rate が {"quarter": 0} だけ返すケース (1Q 未発表 / 新年度初期)
        import gyoseki
        monkeypatch.setattr(gyoseki, "calc_progress_rate", lambda stock: {"quarter": 0})
        label, diff = helpers._progress_quarter_and_diff({"code_s": "0001"})
        assert label == "0Q"
        assert diff == "—"  # sales/profit が無いので diff は "—"

    def test_quarter_3_with_full_data(self, monkeypatch):
        """3Q + 全数値あり -> '3Q' + diff 文字列"""
        import gyoseki
        monkeypatch.setattr(
            gyoseki, "calc_progress_rate",
            lambda stock: {
                "quarter": 3,
                "sales": 70.0, "sales_pre": 72.0,
                "profit": 62.0, "profit_pre": 44.0,
            },
        )
        label, diff = helpers._progress_quarter_and_diff({"code_s": "0001"})
        assert label == "3Q"
        assert diff == "-2/18"

    def test_no_progress_dict_returns_dash(self, monkeypatch):
        """calc_progress_rate がデータ不足で {} を返すときは '—'"""
        import gyoseki
        monkeypatch.setattr(gyoseki, "calc_progress_rate", lambda stock: {})
        label, diff = helpers._progress_quarter_and_diff({"code_s": "0001"})
        assert label == "—"
        assert diff == "—"

    def test_empty_stock_returns_dash(self):
        label, diff = helpers._progress_quarter_and_diff({})
        assert label == "—"
        assert diff == "—"

    def test_calc_raises_returns_dash(self, monkeypatch):
        """calc_progress_rate が例外を投げても '—' で安全にフォールバック"""
        import gyoseki
        def boom(stock):
            raise RuntimeError("boom")
        monkeypatch.setattr(gyoseki, "calc_progress_rate", boom)
        label, diff = helpers._progress_quarter_and_diff({"code_s": "0001"})
        assert label == "—"
        assert diff == "—"


class TestListPortfolioWithIndicators:
    """list_portfolio_with_indicators のソート / status_query / status_label 検証。

    外部参照 (_bulk_get_stock_data, _bulk_resolve_stock_names, compute_cell_styles) は
    monkeypatch でスタブし、並び順とフィールド埋めだけを検証する。
    """

    @pytest.fixture
    def stub_externals(self, monkeypatch):
        """rank を rec から直接読めるよう _extract_indicators_for_portfolio もスタブ。"""
        monkeypatch.setattr(helpers, "_bulk_get_stock_data", lambda codes: {c: {} for c in codes})
        monkeypatch.setattr(helpers, "_bulk_resolve_stock_names", lambda codes: {c: f"name_{c}" for c in codes})
        monkeypatch.setattr(helpers, "_bulk_resolve_stock_name_prevs", lambda codes: {c: None for c in codes})
        monkeypatch.setattr(helpers, "_bulk_resolve_overall_ratings", lambda codes: {c: "" for c in codes})
        monkeypatch.setattr(helpers, "compute_cell_styles", lambda row, today: {})
        # _extract_indicators_for_portfolio は rec の rank を上書きしないよう空 dict を返す
        monkeypatch.setattr(helpers, "_extract_indicators_for_portfolio", lambda stock: {})

    def _make(self, code_s, status, rank=None, themes=None):
        return {
            "code_s": code_s,
            "status": status,
            "rank": rank,
            "memo": {"gyoutai_themes": themes or []},
        }

    def test_sort_by_gyoutai_then_rank(self, stub_externals):
        records = [
            self._make("0001", "1保", rank=30, themes=["人材"]),
            self._make("0002", "1保", rank=10, themes=["半導体"]),
            self._make("0003", "1保", rank=5, themes=["人材"]),
        ]
        rows = helpers.list_portfolio_with_indicators(records, sort_key="gyoutai")
        # 業態順 (人材→半導体) かつ業態内は rank 昇順
        assert [r["code_s"] for r in rows] == ["0003", "0001", "0002"]

    def test_empty_gyoutai_goes_to_end(self, stub_externals):
        records = [
            self._make("0001", "1保", rank=10, themes=[]),
            self._make("0002", "1保", rank=20, themes=["半導体"]),
            self._make("0003", "1保", rank=5, themes=None),
        ]
        rows = helpers.list_portfolio_with_indicators(records, sort_key="gyoutai")
        # 半導体が先頭、空 themes は末尾 (末尾内は rank 昇順)
        assert [r["code_s"] for r in rows] == ["0002", "0003", "0001"]

    def test_gyoutai_uses_first_line_only(self, stub_externals):
        """themes[0] のみで判定 (themes[1] 以降は無視)"""
        records = [
            self._make("0001", "1保", rank=10, themes=["AI", "人材"]),
            self._make("0002", "1保", rank=20, themes=["人材", "AI"]),
        ]
        rows = helpers.list_portfolio_with_indicators(records, sort_key="gyoutai")
        # 0001 の themes[0]=AI が先、0002 の themes[0]=人材 が後
        assert [r["code_s"] for r in rows] == ["0001", "0002"]

    def test_status_query_label_filled(self, stub_externals):
        records = [
            self._make("0001", "1保", rank=1, themes=["A"]),
            self._make("0002", "2準", rank=2, themes=["B"]),
            self._make("0003", "3監", rank=3, themes=["C"]),
        ]
        rows = helpers.list_portfolio_with_indicators(records)
        by_code = {r["code_s"]: r for r in rows}
        assert by_code["0001"]["status_query"] == "hold"
        assert by_code["0001"]["status_label"] == "保有"
        assert by_code["0002"]["status_query"] == "semi"
        assert by_code["0002"]["status_label"] == "準保有"
        assert by_code["0003"]["status_query"] == "watch"
        assert by_code["0003"]["status_label"] == "監視"

    def test_overall_rating_filled_from_research_shelve(self, populated_db, monkeypatch):
        rec = rs.get_research_record("3496")
        rec["overall_rating"] = "S"
        rs.upsert_research_record(rec)
        rs.upsert_research_record(rs.create_research_record("1234", "空評価"))

        monkeypatch.setattr(helpers, "_bulk_get_stock_data", lambda codes: {c: {} for c in codes})
        monkeypatch.setattr(helpers, "_bulk_resolve_stock_names", lambda codes: {c: "" for c in codes})
        monkeypatch.setattr(helpers, "_bulk_resolve_stock_name_prevs", lambda codes: {c: None for c in codes})
        monkeypatch.setattr(helpers, "compute_cell_styles", lambda row, today: {})
        monkeypatch.setattr(helpers, "_extract_indicators_for_portfolio", lambda stock: {})
        monkeypatch.setattr(helpers, "build_stock_chart_payload", lambda stock, market_db, mode: {"svg": "", "tooltip": ""})

        records = [
            self._make("3496", "3監"),
            self._make("1234", "3監"),
            self._make("9999", "3監"),
        ]
        rows = helpers.list_portfolio_with_indicators(records)
        by_code = {r["code_s"]: r for r in rows}

        assert by_code["3496"]["overall_rating"] == "S"
        assert by_code["1234"]["overall_rating"] == ""
        assert by_code["9999"]["overall_rating"] == ""

    @pytest.mark.parametrize(
        "sort_key, expected",
        [
            ("position", ["0003", "0001", "0004", "0002"]),
            ("rank", ["0002", "0003", "0001", "0004"]),
            ("gyoutai", ["0003", "0001", "0002", "0004"]),
            ("rating", ["0002", "0003", "0001", "0004"]),
            ("rs", ["0003", "0001", "0002", "0004"]),
        ],
        ids=["position", "rank", "gyoutai", "rating", "rs"],
    )
    def test_sort_key_switches_order(self, monkeypatch, sort_key, expected):
        prices = {"0001": 1000, "0003": 500, "0004": 10000}
        monkeypatch.setattr(
            helpers, "_bulk_get_stock_data",
            lambda codes: {c: {"price": prices[c]} for c in codes if c in prices},
        )
        monkeypatch.setattr(helpers, "_bulk_resolve_stock_names", lambda codes: {c: "" for c in codes})
        monkeypatch.setattr(helpers, "_bulk_resolve_stock_name_prevs", lambda codes: {c: None for c in codes})
        monkeypatch.setattr(
            helpers,
            "_bulk_resolve_overall_ratings",
            lambda codes: {"0001": "B", "0002": "S", "0003": "A", "0004": ""},
        )
        monkeypatch.setattr(helpers, "compute_cell_styles", lambda row, today: {})
        monkeypatch.setattr(helpers, "_extract_indicators_for_portfolio", lambda stock: {})

        records = [
            {**self._make("0001", "1保", rank=30, themes=["人材"]), "qty": 100, "rs_raw": 80},
            {**self._make("0002", "2準", rank=5, themes=["半導体"]), "qty": 100, "rs_raw": 70},
            {**self._make("0003", "1保", rank=10, themes=["AI"]), "qty": 300, "rs_raw": 90},
            {**self._make("0004", "1保", rank=None, themes=[]), "qty": 0, "rs_raw": None},
        ]
        rows = helpers.list_portfolio_with_indicators(records, sort_key=sort_key)
        assert [r["code_s"] for r in rows] == expected

    def test_sort_by_rs_change_1d_desc_none_last(self, monkeypatch, stub_externals):
        """issue #332: 前日比RSライン騰落率 降順、None は末尾、同値はコード順。"""
        import make_stock_db
        import make_market_db
        # market_db / topix_map を truthy にして compute_rs_line 経路を通す
        # (helpers は make_market_db / make_stock_db から遅延 import するため両モジュールを差し替え)
        monkeypatch.setattr(make_market_db, "get_market_db", lambda: {"_": 1})
        monkeypatch.setattr(make_stock_db, "_topix_close_map", lambda mdb: {"_": 1})
        rs_lines = {
            "0001": [(date(2026, 6, 23), 102.0), (date(2026, 6, 22), 100.0)],
            "0002": [(date(2026, 6, 23), 99.0), (date(2026, 6, 22), 100.0)],
            "0003": [(date(2026, 6, 23), 102.0), (date(2026, 6, 22), 100.0)],
            "0004": [(date(2026, 6, 23), 100.0)],
        }
        monkeypatch.setattr(
            make_stock_db, "compute_rs_line",
            lambda stock, mdb, topix_map=None: rs_lines[stock["code_s"]],
        )
        monkeypatch.setattr(
            helpers, "_bulk_get_stock_data",
            lambda codes: {c: {"code_s": c} for c in codes},
        )
        records = [
            self._make("0002", "1保", rank=1),  # -1.0
            self._make("0004", "1保", rank=2),  # None → 末尾
            self._make("0003", "1保", rank=3),  # 2.0 (0001 と同値、コード順で後)
            self._make("0001", "1保", rank=4),  # 2.0
        ]
        rows = helpers.list_portfolio_with_indicators(records, sort_key="rs_change_1d")
        # 降順: 2.0 (0001, 0003 コード順) → -1.0 (0002) → None (0004) 末尾
        assert [r["code_s"] for r in rows] == ["0001", "0003", "0002", "0004"]

    # ===== issue #269: position_ratio 集計 =====
    @pytest.mark.parametrize(
        "records, prices, expected",
        [
            # ケース1: 1保 2銘柄、最大ポジションが 100%、もう1つが 25%
            (
                [
                    ("0001", "1保", 100),   # 1000 * 100 = 100000
                    ("0002", "1保", 25),    # 1000 * 25  = 25000
                ],
                {"0001": 1000, "0002": 1000},
                {"0001": 100.0, "0002": 25.0},
            ),
            # ケース2: 1保 と 2準 が混在 → 2準 は集計外、ratio=0
            (
                [
                    ("0001", "1保", 100),
                    ("0002", "2準", 100),
                ],
                {"0001": 500, "0002": 9999},
                {"0001": 100.0, "0002": 0.0},
            ),
            # ケース3: qty=0 / price=None → position_value=0、ratio=0
            (
                [
                    ("0001", "1保", 0),
                    ("0002", "1保", 100),
                ],
                {"0001": 1000, "0002": None},  # 0002 は price なし
                {"0001": 0.0, "0002": 0.0},
            ),
            # ケース4: 全 1保 が qty=0 → max=0 で全 ratio=0
            (
                [
                    ("0001", "1保", 0),
                    ("0002", "1保", 0),
                ],
                {"0001": 1000, "0002": 1000},
                {"0001": 0.0, "0002": 0.0},
            ),
        ],
        ids=["two-1ho-25pct", "exclude-2jun", "qty0-or-no-price", "all-zero"],
    )
    def test_position_ratio_computed(self, monkeypatch, records, prices, expected):
        # _bulk_get_stock_data を price 付き dict 返却に差し替え
        monkeypatch.setattr(
            helpers, "_bulk_get_stock_data",
            lambda codes: {c: ({"price": prices.get(c)} if prices.get(c) is not None else {}) for c in codes},
        )
        monkeypatch.setattr(helpers, "_bulk_resolve_stock_names", lambda codes: {c: "" for c in codes})
        monkeypatch.setattr(helpers, "_bulk_resolve_stock_name_prevs", lambda codes: {c: None for c in codes})
        monkeypatch.setattr(helpers, "_bulk_resolve_overall_ratings", lambda codes: {c: "" for c in codes})
        monkeypatch.setattr(helpers, "compute_cell_styles", lambda row, today: {})
        monkeypatch.setattr(helpers, "_extract_indicators_for_portfolio", lambda stock: {})

        recs = [
            {"code_s": c, "status": s, "qty": q, "rank": None, "memo": {"gyoutai_themes": []}}
            for (c, s, q) in records
        ]
        rows = helpers.list_portfolio_with_indicators(recs)
        by_code = {r["code_s"]: r for r in rows}
        for code, exp_ratio in expected.items():
            assert by_code[code]["position_ratio"] == pytest.approx(exp_ratio), (
                f"{code}: expected ratio {exp_ratio}, got {by_code[code]['position_ratio']}"
            )


class TestMarkdownToHtml:
    """_markdown_to_html: *太字* / **赤字** 変換"""

    def test_single_asterisk_becomes_bold(self):
        assert helpers._markdown_to_html("*強調*") == "<b>強調</b>"

    def test_double_asterisk_becomes_red(self):
        assert (
            helpers._markdown_to_html("**重要**")
            == '<span style="color:#ff0000">重要</span>'
        )

    def test_mixed_in_one_text(self):
        result = helpers._markdown_to_html("**赤** と *太* を混在")
        assert '<span style="color:#ff0000">赤</span>' in result
        assert "<b>太</b>" in result

    def test_empty_returns_empty(self):
        assert helpers._markdown_to_html("") == ""

    def test_url_still_linkified(self):
        result = helpers._markdown_to_html("see https://example.com")
        assert '<a href="https://example.com" target="_blank">' in result


class TestPriceRsSparkline:
    """株価 + RSライン 統合スパークライン (issue #227)"""

    # --- compute_slope_per_day ---

    def test_slope_positive_linear_series(self):
        # 等差 100 → 110: 傾き 1/日, 末尾110で正規化 → ≒ 0.91%/日
        values = list(range(100, 111))  # 11点
        slope = helpers.compute_slope_per_day(values)
        assert slope is not None
        assert 0.85 < slope < 0.95

    def test_slope_negative_linear_series(self):
        values = list(range(110, 99, -1))  # 110→100
        slope = helpers.compute_slope_per_day(values)
        assert slope is not None
        assert slope < 0

    def test_slope_constant_series_is_zero(self):
        slope = helpers.compute_slope_per_day([100, 100, 100, 100])
        assert slope == 0.0

    def test_slope_too_few_points_returns_none(self):
        assert helpers.compute_slope_per_day([100]) is None
        assert helpers.compute_slope_per_day([]) is None

    # --- normalize_minmax ---

    def test_normalize_range_is_within_height(self):
        ys = helpers.normalize_minmax([1.0, 2.0, 3.0, 4.0], height=20)
        assert min(ys) == 0.0
        assert max(ys) == 20.0
        # 昇順入力 → SVG y は降順 (top = 0 が最大値)
        assert ys[0] > ys[-1]

    def test_normalize_constant_series_centers(self):
        ys = helpers.normalize_minmax([5.0, 5.0, 5.0], height=20)
        assert ys == [10.0, 10.0, 10.0]

    def test_normalize_empty_returns_empty(self):
        assert helpers.normalize_minmax([], height=20) == []

    # --- to_log_scale ---

    def test_log_scale_returns_natural_log(self):
        import math
        result = helpers.to_log_scale([100, 200, 400])
        assert abs(result[0] - math.log(100)) < 1e-9
        assert abs(result[1] - math.log(200)) < 1e-9
        assert abs(result[2] - math.log(400)) < 1e-9
        # 100→200 と 200→400 (どちらも +100%) は log 空間で同じ距離になる
        assert abs((result[1] - result[0]) - (result[2] - result[1])) < 1e-9

    def test_log_scale_empty_or_nonpositive_returns_empty(self):
        assert helpers.to_log_scale([]) == []
        assert helpers.to_log_scale([100, 0, 200]) == []
        assert helpers.to_log_scale([-1, 100]) == []

    # --- to_base_index ---

    def test_base_index_first_is_one(self):
        result = helpers.to_base_index([100, 110, 105, 120])
        assert result[0] == 1.0
        assert result[1] == 1.1
        assert abs(result[2] - 1.05) < 1e-9
        assert result[3] == 1.2

    def test_base_index_empty_or_zero_returns_empty(self):
        assert helpers.to_base_index([]) == []
        assert helpers.to_base_index([0, 10, 20]) == []
        assert helpers.to_base_index([-5, 10]) == []

    # --- normalize_shared_y ---

    def test_shared_y_aligns_start_points(self):
        # 株価: +20% 上昇, RS: +5% 上昇 → 同じ起点から終点が大きく乖離
        price = [100.0, 110.0, 120.0]
        rs = [1.0, 1.025, 1.05]
        ys = helpers.normalize_shared_y([price, rs], height=20)
        # 起点 (index=0) は両者とも先頭=1.0 に揃うので、共通スケール上で同じ y 座標
        assert ys[0][0] == ys[1][0]
        # 終点は乖離する (株価が 1.20、RSが 1.05)
        assert ys[0][-1] != ys[1][-1]
        # 株価の方が大きく上昇 → SVG y が小さい (上に伸びる)
        assert ys[0][-1] < ys[1][-1]

    def test_shared_y_constant_series_returns_center(self):
        ys = helpers.normalize_shared_y([[100, 100, 100], [1.0, 1.0, 1.0]], height=20)
        assert ys[0] == [10.0, 10.0, 10.0]
        assert ys[1] == [10.0, 10.0, 10.0]

    def test_shared_y_empty_input_returns_empty_each(self):
        ys = helpers.normalize_shared_y([[], []], height=20)
        assert ys == [[], []]

    # --- build_price_rs_chart_mini ---

    def _make_log(self, values, base_date=None):
        """新しい順の (date, value) タプル列を組み立てる (テスト用)"""
        from datetime import date as _d, timedelta
        if base_date is None:
            base_date = _d(2026, 5, 15)
        return [(base_date - timedelta(days=i), v) for i, v in enumerate(values)]

    def test_mini_chart_returns_svg_for_sufficient_data(self):
        price_log = self._make_log([110, 108, 106, 104, 102, 100])  # 新しい順
        rs_line = self._make_log([1.10, 1.08, 1.06, 1.04, 1.02, 1.00])
        svg, tooltip = helpers.build_price_rs_chart_mini(price_log, rs_line, has_blue_dot=False)
        assert "<svg" in svg
        assert "</svg>" in svg
        assert "polyline" in svg
        assert "株価:" in tooltip
        assert "RSライン乖離:" in tooltip

    def test_mini_chart_insufficient_data_returns_dash(self):
        svg, _ = helpers.build_price_rs_chart_mini([], [], has_blue_dot=False)
        assert svg == "—"

    def test_mini_chart_blue_dot_uses_larger_circle(self):
        price_log = self._make_log([110, 108, 106, 104, 102, 100])
        rs_line = self._make_log([1.10, 1.08, 1.06, 1.04, 1.02, 1.00])
        svg_with, _ = helpers.build_price_rs_chart_mini(price_log, rs_line, has_blue_dot=True)
        svg_without, _ = helpers.build_price_rs_chart_mini(price_log, rs_line, has_blue_dot=False)
        # Blue Dot は #1976d2 (青) の大きい circle
        assert '#1976d2' in svg_with
        assert 'r="2.5"' in svg_with
        assert 'r="2.5"' not in svg_without

    def test_mini_chart_tooltip_includes_blue_dot_when_present(self):
        price_log = self._make_log([110, 108, 106, 104, 102, 100])
        rs_line = self._make_log([1.10, 1.08, 1.06, 1.04, 1.02, 1.00])
        _, tooltip = helpers.build_price_rs_chart_mini(price_log, rs_line, has_blue_dot=True)
        assert "新高値" in tooltip
        _, tooltip2 = helpers.build_price_rs_chart_mini(price_log, rs_line, has_blue_dot=False)
        assert "新高値" not in tooltip2

    # --- build_price_rs_chart_full ---

    def test_full_chart_renders_rs_line(self):
        """株価系列は廃止。RSライン (点線) のみ描画され tooltip は RSライン乖離を持つ。"""
        price_log = self._make_log(list(range(120, 100, -1)))  # 20点 (新しい順 = 降順)
        rs_line = self._make_log([1.20 - i * 0.01 for i in range(20)])
        svg, tooltip = helpers.build_price_rs_chart_full(price_log, rs_line, has_blue_dot=False)
        assert "<svg" in svg
        # RS点線 (全期間 + 末尾5週重ね描き) = polyline は 2 本以上
        assert svg.count("<polyline") >= 2
        assert "stroke-dasharray" in svg  # RSライン点線
        assert "株価:" not in tooltip  # 株価行は廃止
        assert "RSライン乖離:" in tooltip

    # --- issue #332: 前日比 (1日比) は mini (portfolio) のみ tooltip に出す ---

    def test_mini_chart_tooltip_includes_prev_change_but_full_does_not(self):
        # rs_line 末尾2点 (最新 1.10 / 前日 1.08) → 前日比 +1.9%。mini にだけ出る。
        price_log = self._make_log([110, 108, 106, 104, 102, 100])
        rs_line = self._make_log([1.10, 1.08, 1.06, 1.04, 1.02, 1.00])
        _, mini_tooltip = helpers.build_price_rs_chart_mini(price_log, rs_line, has_blue_dot=False)
        assert "前日比:" in mini_tooltip
        assert "+1.9%" in mini_tooltip
        # full (詳細ページ週足) には出さない (issue #332: 対象外への波及防止)
        _, full_tooltip = helpers.build_price_rs_chart_full(price_log, rs_line, has_blue_dot=False)
        assert "前日比:" not in full_tooltip

    @pytest.mark.parametrize("rs_values,expected", [
        ([1.00, 1.05], "+5.0%"),      # 古い順 [前日, 最新] → 上昇
        ([1.05, 1.00], "-4.8%"),      # 下落
        ([1.05], "—"),                # 2点未満
        ([0.0, 1.00], "—"),           # 前日値0 → 0除算回避
    ])
    def test_format_prev_change(self, rs_values, expected):
        assert helpers._format_prev_change(rs_values) == expected

    def test_change_from_desc_series_requires_exact_window(self):
        """N日比ソートは N+1 本未満なら短い期間で代替しない。"""
        series = [
            (date(2026, 6, 23), 110.0),
            (date(2026, 6, 22), 100.0),
            (date(2026, 6, 19), 90.0),
        ]
        assert helpers._change_from_desc_series(series, 1) == pytest.approx(10.0)
        assert helpers._change_from_desc_series(series, 2) == pytest.approx(22.2222222)
        assert helpers._change_from_desc_series(series, 5) is None

    def test_full_chart_includes_date_labels(self):
        price_log = self._make_log(list(range(120, 100, -1)))
        rs_line = self._make_log([1.20 - i * 0.01 for i in range(20)])
        svg, _ = helpers.build_price_rs_chart_full(price_log, rs_line, has_blue_dot=False)
        # 当日 = 5/15 ラベルが出る
        assert "05/15" in svg

    def test_build_payload_with_none_market_db_renders_rs_rank_history(self):
        """build_stock_chart_payload は market_db=None でも rs_rank_log があれば
        RSスコア（0〜100）履歴で SVG を返す (空チャート回帰を避ける)。

        株価系列廃止に伴い旧「価格のみフォールバック」契約を置き換える。
        market_db が無いと RSライン (対TOPIX) は算出できないが、rs_rank_log は
        stock 単体に持つので RS履歴 (右軸) は描ける。週足軸の土台に price_week_log を使う。
        """
        from datetime import date as _d, timedelta
        base = _d(2026, 5, 15)
        stock = {
            "price_log": [(base - timedelta(days=i), 100 + i) for i in range(20)],
            "price_week_log": [(base - timedelta(days=i * 7), 100 + i) for i in range(20)],
            # 直近 6 営業日分の RSスコア（0〜100） 履歴 (右軸に重畳される)
            "rs_rank_log": [(base - timedelta(days=i), 70 - i) for i in range(6)],
        }
        payload = helpers.build_stock_chart_payload(stock, market_db=None, mode="full")
        assert payload["svg"]  # 空文字でない
        assert "<svg" in payload["svg"]
        assert payload["blue_dot"] is False
        # RS履歴の右軸色 (紫) と 25 刻みスナップの軸目盛りが出る
        assert helpers._RS_RANK_COLOR in payload["svg"]
        assert "株価:" not in payload["tooltip"]  # 株価行は廃止
        # tooltip に RSスコア（0〜100） 現在値が出る (末尾 = 70)
        assert "RSスコア（0〜100）: 70" in payload["tooltip"]

    def test_rs_rank_history_drawn_beyond_daily_price_log(self):
        """RSスコア（0〜100）履歴は日足 price_log (30営業日) より古い点も週足窓内なら線で描く。
        分割は点間隔 7日超のみ (土日はつなぐ)。窓外の点は右軸レンジに影響しない。
        """
        from datetime import date as _d, timedelta
        base = _d(2026, 5, 15)  # 金曜
        weekdays = [base - timedelta(days=i) for i in range(140)
                    if (base - timedelta(days=i)).weekday() < 5]
        # 直近 80 営業日 (値 60~79) + 10日空けて古い 10 営業日 + 週足窓外の値 5
        recent, older = weekdays[:80], weekdays[88:98]
        rs_rank_log = ([(d, 60 + i % 20) for i, d in enumerate(recent)]
                       + [(d, 70) for d in older]
                       + [(base - timedelta(days=300), 5)])
        stock = {
            "price_log": [(d, 100) for d in weekdays[:30]],
            "price_week_log": [(base - timedelta(days=i * 7), 100) for i in range(20)],
            "rs_rank_log": rs_rank_log,
        }
        svg = helpers.build_stock_chart_payload(stock, market_db=None, mode="full")["svg"]
        polylines = [ln for ln in svg.split("<polyline")[1:] if helpers._RS_RANK_COLOR in ln]
        assert len(polylines) == 2  # 10日の空白でのみ分割
        assert max(len(p.split('points="')[1].split('"')[0].split()) for p in polylines) == 80
        assert ">0<" not in svg  # 窓外の値 5 で右軸下限が 0 に広がらない (50~99)

    @pytest.mark.parametrize("values,expected", [
        ([60, 72, 68, 94], (50, 99)),   # 50台~90台 → 50~99
        ([20, 35, 28, 40], (0, 50)),    # 0台~40台 → 0~50
        ([60, 70], (50, 75)),           # 1帯内 → 50~75 (1帯ぶん確保)
        ([95, 99], (75, 99)),           # 最上帯 → 75~99 (hi=99で上限clamp)
    ])
    def test_rs_rank_axis_bounds_snaps_to_25(self, values, expected):
        """右軸レンジは min-max を 25 刻み境界にスナップ。1帯内/最上帯も帯幅を確保。"""
        assert helpers._rs_rank_axis_bounds(values) == expected

    def test_full_chart_empty_when_no_rs_line_and_no_rs_rank(self):
        """株価線廃止後、RSライン不可 (rs_line 空) かつ RS履歴2点未満なら空SVG。
        週足 price_log が2本あっても軸・凡例だけのデータ無しチャート枠を出さない。
        """
        price_log = self._make_log(list(range(120, 100, -1)))  # 週足20点ぶん
        svg, tooltip = helpers.build_price_rs_chart_full(
            price_log, [], has_blue_dot=False, rs_rank_log=[])
        assert svg == ""
        assert tooltip == ""

    def test_full_chart_t20_label_matches_displayed_window(self):
        """price_log が _SPARK_LOOKBACK (20) を超える場合、左端ラベルは
        '表示窓内の最古日 (20日前)' であって '全履歴の最古日' ではない。
        (codex review 対応: 履歴が長い銘柄で左端ラベルがチャート期間とずれる回帰防止)
        """
        from datetime import date as _d, timedelta
        # 30営業日分の price_log (新しい順)。base_date=5/15
        base = _d(2026, 5, 15)
        price_log = [(base - timedelta(days=i), 100 + i) for i in range(30)]
        rs_line = [(base - timedelta(days=i), 1.0 + i * 0.01) for i in range(30)]
        svg, _ = helpers.build_price_rs_chart_full(price_log, rs_line, has_blue_dot=False)
        # 当日 = 5/15
        assert "05/15" in svg
        # 表示左端 = price_log[19] = 5/15 - 19日 = 4/26
        t20_date = (base - timedelta(days=19)).strftime("%m/%d")
        assert t20_date in svg
        # 全履歴最古 = price_log[29] = 5/15 - 29日 = 4/16 は出ないこと (回帰防止)
        t30_date = (base - timedelta(days=29)).strftime("%m/%d")
        assert t30_date not in svg

    def test_full_chart_blue_dot_renders_blue_circle(self):
        price_log = self._make_log(list(range(120, 100, -1)))
        rs_line = self._make_log([1.20 - i * 0.01 for i in range(20)])
        svg, _ = helpers.build_price_rs_chart_full(price_log, rs_line, has_blue_dot=True)
        # Blue Dot は r=4 の青円
        assert 'r="4.0"' in svg and '#1976d2' in svg

    def test_full_chart_empty_input_returns_empty(self):
        svg, tooltip = helpers.build_price_rs_chart_full([], [], has_blue_dot=False)
        assert svg == ""
        assert tooltip == ""

    def test_full_chart_renders_axis_labels(self):
        """左Y軸 = RSライン % (灰)、線・末尾現在値は RS系列色 (青)。株価系列は廃止。"""
        price_log = self._make_log(list(range(120, 100, -1)))  # 20点: 101..120
        rs_line = self._make_log([1.20 - i * 0.01 for i in range(20)])  # 1.01..1.20
        svg, _ = helpers.build_price_rs_chart_full(price_log, rs_line, has_blue_dot=False)
        # 左Y軸は % 表記
        assert "%" in svg
        # RS系列色 (青) が線・末尾ラベルに使われる
        assert "#1976d2" in svg
        # 凡例が新仕様 (RSライン左軸 / RS右軸) であること
        assert "RSライン" in svg and "RSスコア（右軸）" in svg

    # --- codex review 対応: 5日基準のずれ / 短期履歴ガイドはみ出し ---

    def test_total_change_5day_matches_six_point_window(self):
        """_format_total_change(values, 5) は「5営業日前→今日」の変化を返す。

        既存の (20,5) 指標 (offset=5) と一致するよう、6点窓 (tail[0]→tail[-1]) で算出する。
        従来は 5点窓 = 4営業日変化になっていた回帰の防止。
        """
        # 7 点: 末尾から 6 本目 (index=1) → 今日 (index=6) で +6.0%
        values = [100.0, 100.0, 101.0, 102.0, 103.0, 104.0, 106.0]
        result = helpers._format_total_change(values, 5)
        assert result == "+6.0%"

    def test_total_change_20day_uses_21_point_window_when_available(self):
        """_format_total_change(values, 20) は 20営業日変化として 21点窓を取る。

        20点しか無い場合は全 20点で計算する (= 19営業日変化, 既存実装維持)。
        """
        # 21 点ちょうど: index=0 → index=20 で +20.0%
        values = [100.0 + i for i in range(21)]
        result = helpers._format_total_change(values, 20)
        assert result == "+20.0%"

    def test_mini_chart_t5_point_uses_5_business_days_ago(self):
        """mini チャートの t-5 点は 5営業日前 (= asc[-6]) を参照する。

        従来は asc[-5] (= 4営業日前) を取っていた回帰の防止。
        中間 y 座標が「5営業日前の値」に対応していることを確認する。
        """
        # 7 点入力 (新しい順): t-0=106, t-1=104, ... , t-5=100, t-6=99
        # asc は古い順 = [99, 100, 101, 102, 103, 104, 106]
        # t5 = asc[-6] = 100 (= 5営業日前)。 asc[-5]=101 (= 4営業日前) ではない。
        price_log = self._make_log([106, 104, 103, 102, 101, 100, 99])
        rs_line = self._make_log([1.06, 1.04, 1.03, 1.02, 1.01, 1.00, 0.99])
        svg, _ = helpers.build_price_rs_chart_mini(price_log, rs_line, has_blue_dot=False)
        # polyline が描画されている = 3点取得が成功
        assert "polyline" in svg
        # 中間点の y 座標を検証: log(99)=4.595, log(100)=4.605, log(101)=4.615, log(106)=4.663
        # 5営業日前=100 を採用すれば log 空間で「下から 2 番目」相当 (asc-internal 0-1 で 0.147)
        # 4営業日前=101 を採用すれば 0.293
        # mini パネルは 60% inner_h = (24-6)*0.6 = 10.8 高さ
        # 違いは小さいので、ここでは t-5 点で計算した値と直接比較する
        import math
        log_price = [math.log(v) for v in [99, 100, 101, 102, 103, 104, 106]]
        t5_expected = log_price[-6]  # = log(100)
        t5_wrong = log_price[-5]     # = log(101)
        # 正規化後の y を再現
        lo, hi = min(log_price), max(log_price)
        # mini の panel: inner_h = 24-6 = 18, price_panel_h = (18-1)*0.6 = 10.2
        panel_h = (18 - 1) * 0.6
        pad_y = 3
        y_t5_expected = pad_y + panel_h * (hi - t5_expected) / (hi - lo)
        y_t5_wrong = pad_y + panel_h * (hi - t5_wrong) / (hi - lo)
        # SVG に「中間点」の y 座標が含まれることを polyline points から抽出
        # points="X1,Y1 X2,Y2 X3,Y3" の真ん中 Y2 が y_t5_expected に近いことを確認
        import re
        m = re.search(r'<polyline points="([^"]+)" fill="none"\s+stroke="#[0-9a-f]+" stroke-width="1.5"', svg)
        assert m is not None, f"price polyline not found: {svg[:300]}"
        pts = m.group(1).split()
        assert len(pts) == 3
        _, y2_str = pts[1].split(",")
        y2 = float(y2_str)
        # 正解側 (5営業日前=100) との差は小さく、誤り側 (4営業日前=101) より近い
        assert abs(y2 - y_t5_expected) < abs(y2 - y_t5_wrong), (
            f"中間点 y={y2} が 5営業日前 (期待 {y_t5_expected:.2f}) ではなく "
            f"4営業日前 ({y_t5_wrong:.2f}) に近い"
        )

    def test_full_chart_t5_guide_omitted_for_short_history(self):
        """短期履歴 (2 本) の銘柄でも 5日ガイドが viewBox 外に飛び出さない。

        従来は x_t5 = pad_x - 3*inner_w 等 SVG 左外側に出てレイアウトを壊していた。
        本数が _SPARK_RECENT+1 に満たない場合は 5日ガイドを省略し、
        本体チャートだけは描画する。
        """
        from datetime import date as _d, timedelta
        base = _d(2026, 5, 15)
        # たった 2 点 (新しい順)
        price_log = [(base, 100), (base - timedelta(days=1), 95)]
        rs_line = [(base, 1.0), (base - timedelta(days=1), 0.95)]
        svg, _ = helpers.build_price_rs_chart_full(price_log, rs_line, has_blue_dot=False)
        # 本体ポリラインは描画されている
        assert "<polyline" in svg
        # ガイド線の x1 がすべて pad_x (= 36, 左端) 以上、x_today (= 36+inner_w) 以下に収まる
        import re
        # viewBox 0 0 400 120 / pad_left=36 / pad_right=8 / inner_w = 400-44 = 356
        # (重ね描き化で右側軸ラベルが不要になり pad_right 縮小)
        pad_left = 36
        pad_right = 8
        inner_w = 400 - pad_left - pad_right
        x_today = pad_left + inner_w  # = 392
        guides = re.findall(r'<line x1="([-0-9.]+)" y1="[0-9.]+" x2="[-0-9.]+" y2="[0-9.]+"\s+stroke="#e0e0e0"', svg)
        assert len(guides) >= 2  # 少なくとも t20 と today のガイド
        for gx in guides:
            x = float(gx)
            assert pad_left - 0.5 <= x <= x_today + 0.5, f"ガイド線が viewBox 外: x={x}"

    def test_full_chart_t5_label_omitted_for_short_history(self):
        """短期履歴 (3本) で 5日ラベルも省略される (t20 と重なる位置に出ない)。"""
        from datetime import date as _d, timedelta
        base = _d(2026, 5, 15)
        # 3 本 = 2 営業日変化
        price_log = [(base - timedelta(days=i), 100 + i) for i in range(3)]
        rs_line = [(base - timedelta(days=i), 1.0 + i * 0.01) for i in range(3)]
        svg, _ = helpers.build_price_rs_chart_full(price_log, rs_line, has_blue_dot=False)
        # 5/15 (today) ラベルは出る
        assert "05/15" in svg
        # 左端 = price_log[2] = 5/13
        assert "05/13" in svg

    def test_full_chart_t5_guide_present_for_normal_history(self):
        """通常 20 本データでは 5日ガイド (t5) が描画される。"""
        price_log = self._make_log(list(range(120, 100, -1)))  # 20点
        rs_line = self._make_log([1.20 - i * 0.01 for i in range(20)])
        svg, _ = helpers.build_price_rs_chart_full(price_log, rs_line, has_blue_dot=False)
        # ガイド線 3 本 (t20, t5, today) 描画されること
        import re
        guides = re.findall(r'stroke="#e0e0e0" stroke-width="0.5"', svg)
        assert len(guides) == 3
        # t-5 営業日前のラベル: 5/15 - 5 = 5/10
        assert "05/10" in svg

    # ==================================================
    # 週足チャート (issue #239) 用テスト
    # ==================================================
    def _make_week_log(self, values, base_friday=None, week_step=7):
        """新しい順の (date, value) タプル列を週足金曜日付で組み立てる"""
        from datetime import date as _d, timedelta
        if base_friday is None:
            base_friday = _d(2026, 5, 15)  # 金曜
        return [(base_friday - timedelta(days=i * week_step), float(v))
                for i, v in enumerate(values)]

    @pytest.mark.parametrize("case_id,has_new_daily_stock,has_new_daily_topix,empty_weekly,topix_weekly_leads,expect_provisional,expect_empty_svg", [
        ("a_caseA_provisional", True, True, False, False, True, False),
        # TOPIX 日足が週足末尾と同 ISO 週でも、銘柄日足が新しければ最新化する (>= 緩和)
        ("b_topix_daily_same_week", True, False, False, False, True, False),
        ("c_both_daily_same_week", False, False, False, False, False, False),
        ("d_caseC_no_weekly", True, True, True, False, False, True),
        # TOPIX 週足が当日分まで進んでいる非対称ケース。銘柄週足を基準に provisional を許可
        ("e_topix_weekly_leads", True, True, False, True, True, False),
    ])
    def test_full_chart_payload_provisional_requires_both_daily_logs(
        self, case_id, has_new_daily_stock, has_new_daily_topix, empty_weekly,
        topix_weekly_leads, expect_provisional, expect_empty_svg,
    ):
        """build_stock_chart_payload の mode='full': 仮終値の最新化は銘柄週足基準で判定。

        日足 ISO 週が銘柄週足の最新 ISO 週「以上」なら最新化する (>= 緩和)。TOPIX 日足が
        週足末尾と同 ISO 週でも銘柄日足が新しければ最新化する (b_topix_daily_same_week)。
        Case C (銘柄週足空) は空 SVG を返す (build_price_rs_chart_full の 2 点未満
        早期 return 仕様と整合、初回更新サイクル後に Case A/B 経路で自動復帰)。
        TOPIX 週足が当日分を含む非対称ケース (e_topix_weekly_leads) でも、
        銘柄週足の最新 ISO 週より日足が新しければ provisional を追加する。
        """
        from datetime import date as _d, timedelta
        # 20 週分の週足 (週足金曜日付、降順、5/15 が最新)
        weekly_values = [100 + i * 1.0 for i in range(20)]
        topix_weekly_values = [1000 + i * 5.0 for i in range(20)]
        stock_week = [] if empty_weekly else self._make_week_log(weekly_values)
        # TOPIX 週足: topix_weekly_leads=True なら銘柄週足より1週進んだ位置で組む
        latest_friday = _d(2026, 5, 15)
        new_day = latest_friday + timedelta(days=4)  # 翌週火曜 (= 仮終値想定)
        if empty_weekly:
            topix_week = []
        elif topix_weekly_leads:
            topix_week = self._make_week_log(topix_weekly_values, base_friday=new_day)
        else:
            topix_week = self._make_week_log(topix_weekly_values)
        # 日足: stock は新日付 / topix は条件次第
        daily_stock = [(new_day, 200.0)] if has_new_daily_stock else [(latest_friday, 120.0)]
        daily_topix = [(new_day, 1100.0)] if has_new_daily_topix else [(latest_friday, 1095.0)]

        # 右上は RSスコアだけを描く (issue #624) ので、描ける RSスコア履歴を持たせる
        rank_log = [(latest_friday - timedelta(days=7 * i), 60.0 + i) for i in range(5)]
        stock = {"price_week_log": stock_week, "price_log": daily_stock, "rs_rank_log": rank_log}
        market_db = {"topix": {"price_week_log": topix_week, "price_log": daily_topix}}

        payload = helpers.build_stock_chart_payload(stock, market_db, mode="full")

        if expect_empty_svg:
            assert payload["svg"] == ""
            assert payload["tooltip"] == ""
            return
        assert payload["svg"] != ""
        assert "<svg" in payload["svg"]
        assert payload["tooltip"].startswith("RSスコア")
        assert "RSライン" not in payload["svg"]  # RSライン は2年の週足へ移した (issue #624)
        if expect_provisional:
            # 末尾日付ラベルが日足 new_day (5/19) の表記
            assert new_day.strftime("%m/%d") in payload["svg"]
        else:
            # 仮終値追加なし → 末尾日付ラベルは週足末尾 (5/15)
            assert latest_friday.strftime("%m/%d") in payload["svg"]

    @pytest.mark.parametrize("rs_values,expect_blue_dot", [
        # 末尾が過去 20 週中最大 (21 本、先頭が最大)
        ([1.50] + [1.40 - i * 0.01 for i in range(20)], True),
        # 末尾が最大ではない (先頭 < 過去のどれか)
        ([1.20] + [1.40 - i * 0.01 for i in range(20)], False),
    ])
    def test_full_chart_blue_dot_weekly_lookback_20(self, rs_values, expect_blue_dot):
        """Blue Dot は週足 21 本入力で「先頭 > max(過去 20 週)」のみ True"""
        price_log = self._make_week_log([100 + i for i in range(21)])
        rs_line = self._make_week_log(rs_values)
        svg, _ = helpers.build_price_rs_chart_full(price_log, rs_line, has_blue_dot=expect_blue_dot)
        # Blue Dot は r=4.0 の青円で描画される (helpers.py:_BLUE_DOT)
        if expect_blue_dot:
            assert 'r="4.0"' in svg
        else:
            assert 'r="4.0"' not in svg


class TestBuildTrendInfoMissing:
    """trend_template が欠損している銘柄を「完全通過 (◎)」と誤表示しないこと"""

    @pytest.mark.parametrize("stock,expected_expr", [
        # キー欠損 (DB に trend_template が無い既存銘柄)
        ({"price": 1000}, "—"),
        # 値が None (取得失敗で None が入っている)
        ({"trend_template": None}, "—"),
        # 旧フォーマットの文字列 "-" (移行残存)
        ({"trend_template": "-"}, "—"),
        # 正常: 空 list (= 不通過 0 件) は ◎ のまま
        ({"trend_template": []}, "◎"),
        # 正常: 1 件不通過は ◯
        ({"trend_template": ["RS"]}, "◯"),
    ])
    def test_missing_trend_returns_em_dash_not_circle(self, stock, expected_expr):
        info = helpers.build_trend_info(stock)
        assert info["expr"] == expected_expr


class TestExtractIndicatorsTrendTemplate:
    """portfolio 一覧用のトレンド表示加工を検証する"""

    def test_full_miss_x_is_blank_but_misses_are_kept(self):
        misses = [
            "pr>ma10", "pr>ma30,40", "ma30>ma40", "ma40Up",
            "ma10>ma30,40", "high(low)52", "RS",
        ]
        indicators = helpers._extract_indicators_for_portfolio({
            "trend_template": misses,
            "price_kairi_wma10": -5.0,
        })

        assert indicators["trend_template"] == ""
        assert indicators["trend_template_misses"] == misses
        assert ">×<" not in indicators["kairi_gauge_svg"]


class TestBuildTrendInfoGauge:
    """build_trend_info() の kairi_gauge_svg と tooltip 結合を検証する (issue portfolio-trend-gauge)"""

    @pytest.mark.parametrize(
        "kairi, misses, expect_marker, expect_marker_color, expect_unpass_tooltip",
        [
            # |kairi| < 10%: 中立 (黒)、不通過0件なので「不通過:」行なし (◎扱い)
            (5, [], True, "#000", False),
            # 健全帯 +12: 淡緑 (#9be29b)、不通過1件あるので「不通過:」行あり (◯扱い)
            (12, ["RS"], True, "#9be29b", True),
            # 小割れ -3: 中立 (黒)、不通過1件あるので「不通過:」行あり
            (-3, ["RS"], True, "#000", True),
            # +25 ちょうど: 濃緑 (#2e7d32)
            (25, [], True, "#2e7d32", False),
            # 範囲外 +30: クランプ + 濃緑
            (30, [], True, "#2e7d32", False),
            # マイナス -15: 淡薄赤 (#f4c7c3)
            (-15, ["RS"], True, "#f4c7c3", True),
            # マイナス -25: 濃薄赤 (#c62828)
            (-25, ["RS"], True, "#c62828", True),
            # データ無し: kairi=None、マーカーなし、記号のみ
            (None, [], False, None, False),
        ],
    )
    def test_gauge_svg_and_tooltip(
        self, kairi, misses, expect_marker, expect_marker_color, expect_unpass_tooltip,
    ):
        stock = {"price_kairi_wma10": kairi, "trend_template": misses}
        info = helpers.build_trend_info(stock)
        svg = info["kairi_gauge_svg"]
        # 必ず SVG が返る (kairi=None でも記号のみ表示)
        assert svg.startswith("<svg")
        # 記号は <text> として含まれる
        assert "<text" in svg
        # マーカー (現在値) の有無
        # SVG line 内訳: マーカー有りなら 2 本 (白縁 + 本体)、無しなら 0 本
        line_count = svg.count("<line")
        if expect_marker:
            assert line_count == 2
            assert expect_marker_color in svg
        else:
            assert line_count == 0
        # 廃止された overheat オレンジ色 (#e67e22) は出現しない
        assert "#e67e22" not in svg
        # tooltip は常に「10WMA乖離: ...」行を含む
        assert "10WMA乖離:" in info["tooltip"]
        # 不通過項目は ◯ のときのみ含まれる
        if expect_unpass_tooltip:
            assert "不通過:" in info["tooltip"]
        else:
            assert "不通過:" not in info["tooltip"]

    def test_triangle_down_tooltip_shows_passed_conditions(self):
        """△ は不通過ではなく、少数の通過項目を tooltip に出す"""
        misses = ["pr>ma10", "pr>ma30,40", "ma30>ma40", "ma40Up", "RS"]
        info = helpers.build_trend_info({"price_kairi_wma10": 0, "trend_template": misses})

        assert info["expr"] == "△"
        assert "通過: ma10>ma30,40,high(low)52" in info["tooltip"]

    def test_tooltip_shows_stage2_core_misses(self):
        """Stage 2コア未達は記号にかかわらず tooltip で確認できる。"""
        info = helpers.build_trend_info({
            "price_kairi_wma10": 0,
            "trend_template": ["pr>ma30,40", "ma30>ma40"],
        })

        assert "Stage2コア未達: pr>ma30,40,ma30>ma40" in info["tooltip"]


class TestBuildTmfGaugeForStock:
    """個別銘柄の TMF (21日 EMA) 中央起点ダイバージングバー生成テスト (issue #617)"""

    @pytest.mark.parametrize(
        "tmf, expected_bar, expected_head",
        [
            (50.0, None, "TMF(21日) 50.0 — 拮抗"),  # 中央: 偏りなし (背景トラック + 中央線のみ)
            (60.0, '<rect x="50" y="0" width="25" height="14" fill="#66bb6a"/>', "TMF(21日) 60.0 — 買い優勢"),
            (20.0, '<rect x="0" y="0" width="50" height="14" fill="#e57373"/>', "TMF(21日) 20.0 — 売り優勢"),   # 30未満は左端クリップ
            (85.5, '<rect x="50" y="0" width="50" height="14" fill="#66bb6a"/>', "TMF(21日) 85.5 — 買い優勢"),  # 70超は右端クリップ
        ],
    )
    def test_renders_diverging_bar_and_clips_range(self, tmf, expected_bar, expected_head):
        gauge = helpers._build_tmf_gauge_for_stock({"tmf": tmf})
        svg = gauge["svg"]
        assert svg.startswith("<svg")
        assert 'fill="#f0f0f0"' in svg
        assert 'x1="50" y1="0" x2="50" y2="14"' in svg
        if expected_bar is None:
            assert svg.count("<rect") == 1
        else:
            assert svg.count("<rect") == 2
            assert expected_bar in svg
        assert expected_head in svg
        assert gauge["tooltip"].startswith(expected_head + "\n")

    @pytest.mark.parametrize("stock", [{}, {"tmf": None}, {"tmf": float("nan")}, {"tmf": float("inf")}, {"tmf": True}])
    def test_missing_or_invalid_returns_em_dash(self, stock):
        gauge = helpers._build_tmf_gauge_for_stock(stock)
        assert gauge == {"svg": "—", "tooltip": ""}


class TestThemeNewsMdToHtml:
    """issue #165: theme-news markdown → HTML 変換 + サニタイズ"""

    def test_converts_markdown_and_sanitizes(self):
        """見出し / 箇条書き / 太字 / リンクが HTML 化され、危険タグはエスケープされる。"""
        src = (
            "## テーマA\n"
            "- **重要**: 業績好調\n"
            "- [出典](https://example.com)\n"
            "\n"
            "<script>alert(1)</script>\n"
        )
        out = helpers.theme_news_md_to_html(src)
        assert "<h2>テーマA</h2>" in out
        assert "<li><strong>重要</strong>: 業績好調</li>" in out
        assert '<a href="https://example.com">出典</a>' in out
        # script はエスケープされる (sanitize_html 経由)
        assert "<script>" not in out
        assert "&lt;script&gt;" in out

    def test_empty_input_returns_empty(self):
        assert helpers.theme_news_md_to_html("") == ""
        assert helpers.theme_news_md_to_html(None) == ""

    def test_middot_no_br_inserted(self):
        """・→<br> 変換は廃止 (SKILL.md 側で ・ 列挙禁止として根本解決)。
        ・ は <br> なしでそのまま li 内テキストに含まれる。"""
        src = "- 地合い: 日経4日続落・6万円割れ達成・米10年金利4.68%\n"
        out = helpers.theme_news_md_to_html(src)
        assert "日経4日続落・6万円割れ達成" in out
        assert "<br>" not in out

    def test_strips_leading_h1_title(self):
        """skill 出力先頭の `# 見出し` (h1) は /market summary 側で日付を出しているので
        冗長 + sanitize_html で許可外タグとしてエスケープされ生文字列が見える問題を防ぐ。"""
        src = "# テーマ急上昇ニュース要約（2026-05-20）\n\n## 市場全体\n- 本文\n"
        out = helpers.theme_news_md_to_html(src)
        assert "<h1>" not in out
        assert "&lt;h1&gt;" not in out
        # 後続の h2 は残る
        assert "<h2>市場全体</h2>" in out

    def test_sources_section_collapsed_in_details(self):
        """`## Sources` 以降は <details class="sources"> で折りたたまれる。"""
        src = (
            "## 1. 蓄電池\n- 材料\n\n"
            "## Sources\n- [link1](https://example.com/a)\n- [link2](https://example.com/b)\n"
        )
        out = helpers.theme_news_md_to_html(src)
        assert '<details class="sources">' in out
        assert "<summary>📎 Sources を表示</summary>" in out
        # Sources の中身 (リンク) は details の中に入っている
        i_details = out.index('<details class="sources">')
        i_link = out.index('https://example.com/a')
        assert i_details < i_link
        # 本編の h2 は details の外に残る
        assert "<h2>1. 蓄電池</h2>" in out

    def test_inserts_wbr_before_plus_and_arrow(self):
        """日本語/数字/% に続く `+` `→` の前に <wbr> を挟む (長文折返しヒント)。"""
        src = "- 反発+1.9%→翌日続伸\n"
        out = helpers.theme_news_md_to_html(src)
        assert "反発<wbr>+1.9%<wbr>→翌日続伸" in out

    @pytest.mark.parametrize(
        "src,must_contain,must_not_contain",
        [
            # 本文の ⟨N⟩ が anchor link 化され、Sources の <li>[N] に id が付く。
            # 旧履歴の [99] (構成銘柄数) は anchor 化されず素通りすることも同時確認。
            (
                "## 1. 半導体 (+3.8%, ↑1, [99])\n"
                "- 材料: 太陽誘電ストップ高 ⟨4⟩、SBG 40兆円 ⟨3⟩⟨8⟩\n\n"
                "## Sources\n"
                "- [3] [SBG40兆円](https://example.com/sbg)\n"
                "- [4] [太陽誘電](https://example.com/tau)\n"
                "- [8] [対中関税](https://example.com/tariff)\n",
                [
                    '<a href="#thn-src-4" class="thn-footnote">[4]</a>',
                    '<a href="#thn-src-3" class="thn-footnote">[3]</a>',
                    '<a href="#thn-src-8" class="thn-footnote">[8]</a>',
                    '<li id="thn-src-3">[3] ',
                    '<li id="thn-src-4">[4] ',
                    '<li id="thn-src-8">[8] ',
                    # 構成銘柄数 [99] は anchor 化されず素通り
                    "(+3.8%, ↑1, [99])",
                ],
                [
                    # 旧表記 [99] を anchor 化していない
                    "#thn-src-99",
                    'class="thn-footnote">[99]',
                ],
            ),
        ],
    )
    def test_inline_footnotes(self, src, must_contain, must_not_contain):
        """⟨N⟩ → anchor + Sources <li>[N] → id 付与。[99] (構成銘柄数) は影響なし。"""
        out = helpers.theme_news_md_to_html(src)
        for needle in must_contain:
            assert needle in out, f"expected {needle!r} in output: {out}"
        for needle in must_not_contain:
            assert needle not in out, f"unexpected {needle!r} in output: {out}"


class TestBuildGyosekiTooltips:
    """issue #204: gyoseki_quarity_expr から portfolio 列 tooltip を生成する。"""

    @pytest.mark.parametrize("expr,expected", [
        # 通常ケース (タグ無し)
        (
            "[A]5±8%,2±6%[Q]-5±12%,1±8%",
            {
                "sales_growth": "5年平均: 5±8%",
                "profit_growth": "5年平均: 2±6%",
                "progress_diff": "4Q平均: 売上-5±12% / 利益1±8%",
            },
        ),
        # 成長のタグ付き: 成り立った条件だけを並べる (issue #121)
        (
            "[A]5±8%,2±6%[Q]-5±12%,1±8%<収率>",
            {
                "sales_growth": "5年平均: 5±8%",
                "profit_growth": "5年平均: 2±6%",
                "progress_diff": "4Q平均: 売上-5±12% / 利益1±8% [3Q: 売上加速・利益率改善]",
            },
        ),
        # 空文字・パース失敗時は全空 (Jinja 側で title 属性が出ない想定)
        ("", {"sales_growth": "", "profit_growth": "", "progress_diff": ""}),
        ("invalid", {"sales_growth": "", "profit_growth": "", "progress_diff": ""}),
    ])
    def test_tooltip_format(self, expr, expected):
        assert helpers.build_gyoseki_tooltips(expr) == expected


class TestGetCurrentResearchData:
    """issue #219: get_current_research_data のテスト。

    stocks_shelve 未登録 / 必要キー欠落の境界条件と、
    正常系でグループ構造が返ることを確認する (各グループ内容の詳細は
    build_code_rank_row のテストでカバー)。
    """

    def test_missing_stock_returns_none(self, monkeypatch):
        # stocks_shelve から空 dict が返るケース
        monkeypatch.setattr(helpers, "get_stock_data", lambda code_s: {})
        assert helpers.get_current_research_data("9999") is None

    def test_missing_score_returns_none(self, monkeypatch):
        # score_gyoseki / shihyo_pt が欠落しているケース
        monkeypatch.setattr(
            helpers, "get_stock_data",
            lambda code_s: {"stock_name": "テスト", "overview": "概要"},
        )
        assert helpers.get_current_research_data("9999") is None

    def test_normal_returns_grouped_structure(self, monkeypatch):
        # 必要最小限の stock_data。build_code_rank_row の各 helper は
        # 空 dict でも空文字を返す前提なのでスコア計算が通れば構造が出る
        stock_data = {
            "stock_name": "テスト",
            "score_gyoseki": 50,
            "shihyo_pt": 40,
            "momentum_pt": 30,
            "funda_pt": 20,
            "stock_rank_log": [],
            "themes": "",
            "sector": "情報・通信業",
            "shihyo": {},
        }
        monkeypatch.setattr(helpers, "get_stock_data", lambda code_s: stock_data)
        import make_market_db
        monkeypatch.setattr(make_market_db, "get_market_db", lambda: {"theme_rank": []})
        # get_major_theme は内部で get_market_db を直接呼ぶので別途モック
        monkeypatch.setattr(make_market_db, "get_major_theme", lambda themes: "")

        result = helpers.get_current_research_data("9999")
        assert result is not None
        # 戻り値は [(group_name, [(label, value), ...]), ...]
        assert isinstance(result, list)
        group_names = [g[0] for g in result]
        # スコアグループは確実に出る (総合PT が非零)
        assert "スコア" in group_names

    @pytest.mark.parametrize("hour, expected", [(16, "25/12/31"), (17, "26/01/01")])
    def test_dates_use_source_datetimes(self, monkeypatch, hour, expected):
        """年・月を省略せず、株価だけ17時の価格日境界を適用する。"""
        import make_stock_db
        import make_market_db
        stock = {"score_gyoseki": 50, "shihyo_pt": 40,
                 "access_date_price": _dt.datetime(2026, 1, 1, hour),
                 "access_date_gyoseki": _dt.datetime(2025, 12, 30, 9)}
        monkeypatch.setattr(make_market_db, "get_market_db", lambda: {})
        monkeypatch.setattr(make_stock_db, "build_code_rank_row", lambda *a, **kw: {
            "更新日(業績|指標|価格)": "誤った省略日付"})
        groups = dict(helpers.get_current_research_data(
            "9999", stock_data=stock, research_record={}))
        assert groups["更新日"] == [
            ("株価", expected), ("業績", "25/12/30"),
            ("指標", "未取得")]
        assert "誤った省略日付" not in str(groups)

    @pytest.mark.parametrize("mom_pt, expected_rs", [(85, "85.x"), (0, "未算出")])
    def test_rank_date_and_rs_missing(self, monkeypatch, mom_pt, expected_rs):
        """順位に並べた日を付け、算出失敗の RSスコアを 0 点に見せない。"""
        import make_stock_db
        import make_market_db
        stock = {"score_gyoseki": 50, "shihyo_pt": 40, "momentum_pt": mom_pt,
                 "stock_rank_log": [(_dt.date(2026, 10, 9), 123)]}
        monkeypatch.setattr(make_market_db, "get_market_db", lambda: {})
        monkeypatch.setattr(make_stock_db, "build_code_rank_row", lambda *a, **kw: {
            "順位": str(kw["rank"]), "総合PT": 1, "モメンタム(現在.20日比/5日比)": "85.x"})
        groups = dict(helpers.get_current_research_data(
            "9999", stock_data=stock, research_record={}))
        assert dict(groups["ランク"])["順位"] == "123 (26/10/09)"
        assert dict(groups["スコア"])["RSスコア"] == expected_rs

    @pytest.mark.parametrize(
        "gyoseki, expect_group",
        [
            (
                {
                    "this_year": {
                        "label": "連27.3予", "sales_growth": 36.8, "op_growth": 69.0,
                    },
                    "next_year": {
                        "label": "連28.3予", "sales_growth": 21.4, "op_growth": 16.2,
                    },
                },
                True,
            ),
            (None, False),  # 未入力ならグループごと出ない
        ],
    )
    def test_shikiho_gyoseki_group(self, monkeypatch, gyoseki, expect_group):
        """issue #346: 【四季報予】グループの有無と表示内容。"""
        stock_data = {
            "stock_name": "テスト", "score_gyoseki": 50, "shihyo_pt": 40,
            "momentum_pt": 30, "funda_pt": 20, "stock_rank_log": [],
            "themes": "", "sector": "情報・通信業", "shihyo": {},
        }
        monkeypatch.setattr(helpers, "get_stock_data", lambda code_s: stock_data)
        import make_market_db
        monkeypatch.setattr(make_market_db, "get_market_db", lambda: {"theme_rank": []})
        monkeypatch.setattr(make_market_db, "get_major_theme", lambda themes: "")

        result = helpers.get_current_research_data(
            "9999", research_record={"shikiho_gyoseki": gyoseki}
        )

        groups = dict(result)
        assert ("四季報予" in groups) is expect_group
        if expect_group:
            # 会計基準の接頭辞 (連) は落とし、成長率を符号付きで出す
            assert groups["四季報予"][0] == ("27.3予", "売上 +36.8% / 営利 +69.0%")


class TestBuildPortfolioThemeSummary:
    """build_portfolio_theme_summary のテスト (issue #283)。

    rs_line 系 (compute_rs_line_changes) と DB バルク取得は monkeypatch で
    固定値に差し替え、集約ロジック (平均 / 除外 / ソート) を検証する。
    """

    def _record(self, code_s, themes, status="3監"):
        return {"code_s": code_s, "status": status,
                "memo": {"gyoutai_themes": themes}}

    def test_basic_aggregation(self, monkeypatch):
        """2 テーマ × 3 銘柄で momentum_pt 平均/最大が期待通り。"""
        records = [
            self._record("1111", ["半導体"]),
            self._record("2222", ["半導体"]),
            self._record("3333", ["防衛"]),
        ]
        stock_data = {
            "1111": {"stock_name": "A", "momentum_pt": 80},
            "2222": {"stock_name": "B", "momentum_pt": 60},
            "3333": {"stock_name": "C", "momentum_pt": 50},
        }
        monkeypatch.setattr(helpers, "_bulk_get_stock_data", lambda codes: stock_data)
        monkeypatch.setattr(
            helpers, "_bulk_resolve_stock_names",
            lambda codes: {c: stock_data[c]["stock_name"] for c in codes},
        )
        import make_market_db
        monkeypatch.setattr(make_market_db, "get_market_db", lambda: None)  # rs_line スキップ

        out = helpers.build_portfolio_theme_summary(records=records, sort_key="momentum")
        by_theme = {t["theme"]: t for t in out}
        assert by_theme["半導体"]["member_count"] == 2
        assert by_theme["半導体"]["momentum_pt_avg"] == 70.0  # (80+60)/2
        assert by_theme["半導体"]["momentum_pt_max"] == 80.0
        # 半導体 (avg 70) が 防衛 (avg 50) より先 (momentum 降順)
        assert out[0]["theme"] == "半導体"

    def test_calc_theme_ranks(self):
        """6ヶ月相対の平均で順位を付け、値の無い銘柄は平均にもcountにも入れない (issue #531)。"""
        records = [
            self._record("1111", ["半導体", "AI"]),
            self._record("2222", ["半導体"]),
            self._record("3333", ["防衛"]),
            self._record("4444", ["防衛"]),  # chg_26w なし
            self._record("5555", ["電力"]),  # chg_26w なし → テーマごと除外
        ]
        stock_map = {"1111": {"chg_26w": 1.5}, "2222": {"chg_26w": 1.1}, "3333": {"chg_26w": 1.2}}
        ranks = helpers.calc_theme_ranks(records, stock_map, {"chg_26w": 1.0})
        assert ranks == {
            "AI": {"score": 50.0, "rank": 1, "count": 1},
            "半導体": {"score": 30.0, "rank": 2, "count": 2},
            "防衛": {"score": 20.0, "rank": 3, "count": 1},
        }

    def test_record_snapshot_with_theme_tmf(self, monkeypatch):
        """順位の付いたテーマに TMF の中央値を添えて記録し、順位の無いテーマは記録しない (issue #616)。"""
        import make_market_db
        import portfolio_shelve as ps
        records = [
            self._record("1111", ["半導体"]), self._record("2222", ["半導体"]),
            self._record("3333", ["半導体"]), self._record("4444", ["電力"]),
        ]
        stock_map = {
            "1111": {"chg_26w": 1.2, "tmf": 40.0}, "2222": {"chg_26w": 1.1, "tmf": 90.0},
            "3333": {"chg_26w": 1.0, "tmf": 55.0},  # 中央値は 55 (平均なら 61.7)
            "4444": {"tmf": 70.0},  # chg_26w なし → 順位が無いので記録しない
        }
        saved = {}
        monkeypatch.setattr(ps, "list_records", lambda include_excluded=False: records)
        monkeypatch.setattr(ps, "save_theme_rank_snapshot", lambda day, ranks: saved.update(ranks))
        monkeypatch.setattr(make_market_db, "get_market_db", lambda: {"topix": {"chg_26w": 1.0}})
        assert helpers.record_theme_rank_snapshot(stock_map) == 1
        assert saved == {"半導体": {"score": 10.0, "rank": 1, "count": 3, "tmf": 55.0, "tmf_count": 3}}

    def test_sector_rotation_svg(self):
        """x は順位を 0〜100 に、y は TMF の全テーマ中央値との差。tmf の無い過去の記録は軌跡に入れない (issue #616)。"""
        from datetime import date
        themes = [
            {"theme": "半導体", "rank": 1, "tmf": 60.0, "tmf_count": 3, "member_count": 3, "position_value": 1.0},
            {"theme": "防衛", "rank": 2, "tmf": 50.0, "tmf_count": 3, "member_count": 3, "position_value": 0},
            {"theme": "<電力>", "rank": 3, "tmf": 40.0, "tmf_count": 1, "member_count": 1, "position_value": 0},
        ]
        assert helpers._rotation_points({t["theme"]: t for t in themes}) == {
            "半導体": (100.0, 10.0), "防衛": (50.0, 0.0), "<電力>": (0.0, -10.0)}
        snapshots = {
            date(2026, 11, 7): {"半導体": {"rank": 3}, "防衛": {"rank": 1}},  # tmf 記録前 → 飛ばす
            date(2026, 11, 21): {"半導体": {"rank": 2, "tmf": 55.0}, "防衛": {"rank": 1, "tmf": 45.0}},
        }
        svg = helpers.build_sector_rotation_svg(themes, snapshots, date(2026, 11, 28))
        assert svg.count("<polyline") == 2  # 半導体・防衛は 11/21 → 今。電力は過去の点が無い
        assert svg.count("marker-end=") == 2  # 軌跡の先に矢印
        # 軌跡だけを保有の有無で出し入れする (保有の半導体と、保有の無い防衛。電力は軌跡が無い)
        assert svg.count('class="rot-trail-held"') == 1 and svg.count('class="rot-trail-unheld"') == 1
        assert "&lt;電力&gt;" in svg and "<電力>" not in svg
        assert helpers.build_sector_rotation_svg([{"theme": "x", "rank": 1, "tmf": None}], {}, date(2026, 11, 28)) is None

    def test_past_ranks_from_snapshots(self, monkeypatch):
        """3週前・6週前は記録から引き、許容日数より古い記録しか無ければ None (issue #531)。"""
        from datetime import date
        records = [self._record("1111", ["半導体"]), self._record("2222", ["防衛"])]
        stock_data = {"1111": {"chg_26w": 1.3}, "2222": {"chg_26w": 1.1}}
        monkeypatch.setattr(helpers, "_bulk_get_stock_data", lambda codes: stock_data)
        monkeypatch.setattr(helpers, "_bulk_resolve_stock_names", lambda codes: {})
        monkeypatch.setattr(helpers, "get_price_day", lambda dt: date(2026, 10, 26))
        import make_market_db
        monkeypatch.setattr(make_market_db, "get_market_db", lambda: {"topix": {"chg_26w": 1.0}})
        snapshots = {
            # 21日前 (10/5) の記録が無いので、それ以前で最新の 10/2 を使う
            date(2026, 10, 2): {"半導体": {"rank": 2}, "防衛": {"rank": 1}},
            date(2026, 10, 9): {"半導体": {"rank": 9}},  # 21日前より新しいので使わない
            # 42日前 (9/14) から7日より古い
            date(2026, 9, 6): {"半導体": {"rank": 5}},
        }
        out = helpers.build_portfolio_theme_summary(records=records, snapshots=snapshots)
        assert [(t["theme"], t["rank"], t["rank_3w"], t["rank_6w"], t["rank_change"]) for t in out] == [
            ("半導体", 1, 2, None, 1),
            ("防衛", 2, 1, None, -1),
        ]

    def test_same_code_in_two_themes(self, monkeypatch):
        """同一銘柄が 2 テーマに属する場合、両テーマで集計される。"""
        records = [self._record("1111", ["半導体", "AI"])]
        stock_data = {"1111": {"stock_name": "A", "momentum_pt": 80, "price_log": []}}
        monkeypatch.setattr(helpers, "_bulk_get_stock_data", lambda codes: stock_data)
        monkeypatch.setattr(helpers, "_bulk_resolve_stock_names",
                            lambda codes: {"1111": "A"})
        import make_market_db
        monkeypatch.setattr(make_market_db, "get_market_db", lambda: None)

        out = helpers.build_portfolio_theme_summary(records=records)
        themes = {t["theme"] for t in out}
        assert themes == {"半導体", "AI"}
        for t in out:
            assert t["member_count"] == 1
            assert t["momentum_pt_avg"] == 80.0

    def test_missing_momentum_excluded_but_counted(self, monkeypatch):
        """momentum_pt 欠損銘柄は集計から除外されるが member_count には含まれる。"""
        records = [
            self._record("1111", ["半導体"]),
            self._record("2222", ["半導体"]),  # momentum_pt 欠損
        ]
        stock_data = {
            "1111": {"stock_name": "A", "momentum_pt": 80, "price_log": []},
            "2222": {"stock_name": "B", "price_log": []},  # momentum_pt なし
        }
        monkeypatch.setattr(helpers, "_bulk_get_stock_data", lambda codes: stock_data)
        monkeypatch.setattr(helpers, "_bulk_resolve_stock_names",
                            lambda codes: {c: stock_data[c]["stock_name"] for c in codes})
        import make_market_db
        monkeypatch.setattr(make_market_db, "get_market_db", lambda: None)

        out = helpers.build_portfolio_theme_summary(records=records)
        t = out[0]
        assert t["member_count"] == 2          # 欠損も数える
        assert t["momentum_pt_avg"] == 80.0     # 欠損は平均から除外
        assert len(t["leaders"]) == 1           # momentum_pt がある銘柄のみ

    def test_dev_aggregation_excludes_none(self, monkeypatch):
        """短期の勢い: rs_line データ不足銘柄 (None) は平均から除外される。"""
        records = [
            self._record("1111", ["半導体"]),
            self._record("2222", ["半導体"]),
        ]
        stock_data = {
            "1111": {"stock_name": "A", "momentum_pt": 80, "price_log": []},
            "2222": {"stock_name": "B", "momentum_pt": 60, "price_log": []},
        }
        monkeypatch.setattr(helpers, "_bulk_get_stock_data", lambda codes: stock_data)
        monkeypatch.setattr(helpers, "_bulk_resolve_stock_names",
                            lambda codes: {c: stock_data[c]["stock_name"] for c in codes})
        import make_market_db
        import make_stock_db
        monkeypatch.setattr(make_market_db, "get_market_db", lambda: {"topix": {}})
        monkeypatch.setattr(make_stock_db, "_topix_close_map", lambda mdb: {"d": 1.0})
        # 公開 API compute_rs_line_changes を stock 名から (A, B, D) 乖離率を返すよう差し替え。
        # A=有効/B=None/D=None, A=有効/B=有効/D=有効 を返し分け
        dev_map = {"A": (2.0, None, None), "B": (4.0, 8.0, 1.0)}
        monkeypatch.setattr(
            make_stock_db, "compute_rs_line_changes",
            lambda stock, mdb, topix_map=None: dev_map[stock["stock_name"]],
        )
        out = helpers.build_portfolio_theme_summary(records=records)
        t = out[0]
        assert t["dev_a_avg"] == 3.0            # (2.0 + 4.0) / 2
        assert t["dev_b_avg"] == 8.0            # B のみ有効 (A の B は None で除外)
        assert t["dev_1d_avg"] == 1.0           # B のみ有効 (A の D は None で除外)

    @pytest.mark.parametrize("sort_key,expected_first", [
        ("momentum", "強"),    # momentum_pt 平均が高いテーマが先頭
        ("dev_1d", "急"),      # dev_1d (前日比) 平均が高いテーマが先頭
        ("dev_a", "急"),       # dev_a (短期の勢い) 平均が高いテーマが先頭
        ("dev_b", "急"),       # dev_b (20日乖離) 平均が高いテーマが先頭
    ])
    def test_sort_key_switch(self, monkeypatch, sort_key, expected_first):
        """sort_key で momentum / dev_1d / dev_a / dev_b の並び順が切り替わる。"""
        records = [
            self._record("1111", ["強"]),   # momentum 高, 勢い 低
            self._record("2222", ["急"]),   # momentum 低, 勢い 高
        ]
        stock_data = {
            "1111": {"stock_name": "S", "momentum_pt": 90, "price_log": []},
            "2222": {"stock_name": "Q", "momentum_pt": 40, "price_log": []},
        }
        monkeypatch.setattr(helpers, "_bulk_get_stock_data", lambda codes: stock_data)
        monkeypatch.setattr(helpers, "_bulk_resolve_stock_names",
                            lambda codes: {c: stock_data[c]["stock_name"] for c in codes})
        import make_market_db
        import make_stock_db
        monkeypatch.setattr(make_market_db, "get_market_db", lambda: {"topix": {}})
        monkeypatch.setattr(make_stock_db, "_topix_close_map", lambda mdb: {"d": 1.0})
        dev_map = {"S": (1.0, 1.0, 0.5), "Q": (9.0, 9.0, 3.0)}
        monkeypatch.setattr(make_stock_db, "compute_rs_line_changes",
                            lambda stock, mdb, topix_map=None: dev_map[stock["stock_name"]])

        out = helpers.build_portfolio_theme_summary(records=records, sort_key=sort_key)
        assert out[0]["theme"] == expected_first

    def test_position_value_aggregation(self, monkeypatch):
        """ポジション集計: 1保のみ計上、テーマ無し1保は分母のみ、2テーマは50/50按分、max正規化。"""
        records = [
            {"code_s": "1111", "status": "1保", "qty": 100,
             "memo": {"gyoutai_themes": ["半導体"]}},        # 100,000
            {"code_s": "2222", "status": "1保", "qty": 10,
             "memo": {"gyoutai_themes": ["半導体", "AI"]}},   # 50,000 → 両テーマに25,000ずつ按分
            {"code_s": "3333", "status": "2準", "qty": 100,
             "memo": {"gyoutai_themes": ["防衛"]}},           # 2準 → 計上しない
            {"code_s": "4444", "status": "1保", "qty": 50,
             "memo": {"gyoutai_themes": []}},                 # テーマ無し 100,000 → 分母のみ
        ]
        stock_data = {
            "1111": {"stock_name": "A", "momentum_pt": 80, "price": 1000},
            "2222": {"stock_name": "B", "momentum_pt": 60, "price": 5000},
            "3333": {"stock_name": "C", "momentum_pt": 50, "price": 1000},
            "4444": {"stock_name": "D", "momentum_pt": 40, "price": 2000},
        }
        # codes でフィルタ: テーマ無し 1保 (4444) が fetch 対象に入ることも検証する
        monkeypatch.setattr(helpers, "_bulk_get_stock_data",
                            lambda codes: {c: stock_data[c] for c in codes if c in stock_data})
        monkeypatch.setattr(helpers, "_bulk_resolve_stock_names",
                            lambda codes: {c: stock_data[c]["stock_name"] for c in codes})
        import make_market_db
        monkeypatch.setattr(make_market_db, "get_market_db", lambda: None)

        out = helpers.build_portfolio_theme_summary(records=records)
        by_theme = {t["theme"]: t for t in out}
        # 分母 = 100,000 + 50,000 + 100,000 (テーマ無し) = 250,000
        assert by_theme["半導体"]["position_value"] == 125000.0  # 100,000 + 50,000/2
        assert by_theme["半導体"]["position_pct"] == 50.0
        assert by_theme["半導体"]["position_ratio"] == 100.0  # 最大テーマ
        assert by_theme["AI"]["position_value"] == 25000.0      # 50,000/2
        assert by_theme["AI"]["position_pct"] == 10.0
        assert by_theme["AI"]["position_ratio"] == 20.0
        assert by_theme["防衛"]["position_value"] == 0.0
        assert by_theme["防衛"]["position_ratio"] == 0.0


# ==================================================
# issue #253: signal セル tooltip/背景色・チャートマーカー
# ==================================================
class TestSignalDisplay:
    """_build_signal_display の強度/色・_resolve_signal_markers の週マップ"""

    def _anchor(self):
        # extract_signals は access_date_price を get_price_day() で anchor 化し、
        # かつ (today - anchor_day) で stale 判定する。テストは anchor を基準に
        # mmdd を作り delta を安定させる。
        # 素の datetime.now() だと CI(UTC) の午前実行で get_price_day の17時
        # カットオーバーにより anchor_day が前日(日曜)になり、曜日依存の按分
        # テストが崩れる。そこで「今日付近の直近平日 20:00」に正規化して
        # 実行時刻・TZ に依存させない (stale 判定も today-anchor が小さく通る)。
        from datetime import datetime, timedelta
        from ks_util import get_price_day
        today = datetime.now().date()
        wd = today.weekday()
        if wd >= 5:  # 土(5)/日(6) は直近金曜へ
            today -= timedelta(days=wd - 4)
        now = datetime(today.year, today.month, today.day, 20, 0)  # 平日20:00
        return now, get_price_day(now)

    def _stock_with_signal(self, kind, num, days_ago):
        anchor_now, anchor_day = self._anchor()
        from datetime import timedelta
        mmdd = (anchor_day - timedelta(days=days_ago)).strftime("%m/%d")
        key = "pocket_pivot" if kind == "ポ" else "breakout"
        return {key: ["%s,%d" % (mmdd, num)], "trend_template": [],
                "access_date_price": anchor_now}

    @pytest.mark.parametrize(
        "kind, num, days_ago, expect_word, alpha_high",
        [
            ("ブ", 200, 0, "強", True),    # per>=200 強・直近 → 濃い
            ("ブ", 199, 0, "中", False),   # per=199 中 → 強より薄い
            ("ポ", 0, 1, "強", True),      # MA10乖離0 強・直近
            ("ポ", -2, 6, "中", False),    # 乖離-2 中・古い → 薄い
        ],
    )
    def test_strength_and_alpha(self, kind, num, days_ago,
                                expect_word, alpha_high):
        stock = self._stock_with_signal(kind, num, days_ago)
        disp = helpers._build_signal_display(stock)
        assert expect_word in disp["tooltip"]
        # alpha を style 文字列から抽出 (rgba(...,A))
        import re
        m = re.search(r"rgba\(234,67,53,([0-9.]+)\)", disp["style"])
        assert m is not None
        alpha = float(m.group(1))
        assert (alpha >= 0.8) is alpha_high

    @pytest.mark.parametrize(
        "num, expect_word, alpha_high",
        [
            (250, "強", True),    # 5日出来高中央値比>=250 強・直近 → 濃い
            (200, "中", False),   # >=200 中 → 強より薄い
            (168, "弱", False),   # 成立下限帯 弱
        ],
    )
    def test_weekly_breakout_strength_and_tooltip(self, num, expect_word, alpha_high):
        """週ブ (issue #384): 強度バケットと dry up 比率を含む tooltip。"""
        anchor_now, anchor_day = self._anchor()
        mmdd = anchor_day.strftime("%m/%d")  # 直近 (delta=0)
        stock = {"volume_dryup_breakout": ["%s,%d,42" % (mmdd, num)],
                 "trend_template": [], "access_date_price": anchor_now}
        disp = helpers._build_signal_display(stock)
        assert "[週ブ]" in disp["tooltip"]
        assert expect_word in disp["tooltip"]
        assert "乾42%" in disp["tooltip"]  # dry up 比率が出る
        import re
        m = re.search(r"rgba\(234,67,53,([0-9.]+)\)", disp["style"])
        assert m is not None
        assert (float(m.group(1)) >= 0.8) is alpha_high

    def test_format_signal_uses_recent_marks_only_but_keeps_full_title(self):
        """表示記号は直近ポ/ブのみ、title用全文は make_signal の signal を保持する"""
        from datetime import timedelta
        anchor_now, anchor_day = self._anchor()
        stock = {
            "pocket_pivot": ["%s,0" % (anchor_day - timedelta(days=1)).strftime("%m/%d")],
            "breakout": ["%s,180" % (anchor_day - timedelta(days=10)).strftime("%m/%d")],
            "trend_template": [],
            "access_date_price": anchor_now,
            "rs_raw": 0.5,
        }
        mark, full = helpers._format_signal(stock)
        assert mark == "ポ/ブ"
        assert "[ポ]" in full
        assert "[ブ]" in full

    def test_resolve_markers_x_interp_and_drop(self):
        """発生日を週バー間で日割り按分し、窓内なら描画、窓外はdrop"""
        from datetime import timedelta
        anchor_now, anchor_day = self._anchor()
        # 週足バー日付 (昇順): 直近4週 (各週の代表日として週初の月曜)
        monday = anchor_day - timedelta(days=anchor_day.weekday())  # 今週月曜
        window_dates = [monday - timedelta(weeks=k) for k in (3, 2, 1, 0)]
        xs = [10.0, 20.0, 30.0, 40.0]
        # ポ: 先週の半ば (バー間の按分で xs[2]=30 と xs[3]=40 の中間付近)
        po_day = (monday - timedelta(days=3)).strftime("%m/%d")  # 先週金曜
        # ブ: 2週前月曜の3日後 = 2週前月曜〜先週月曜の間 (xs[1]=20 と xs[2]=30 の間)
        # anchor からの日数で指定すると実行曜日次第で週バー日付と一致し、
        # 按分ではなくスナップして境界アサートが崩れるため、週バー基準で取る。
        old_day = (window_dates[1] + timedelta(days=3)).strftime("%m/%d")
        stock = {"pocket_pivot": ["%s,0" % po_day],
                 "breakout": ["%s,180" % old_day],
                 "trend_template": [], "access_date_price": anchor_now}
        markers = helpers._resolve_signal_markers(stock, window_dates, xs)
        kinds = {m["kind"]: m for m in markers}
        assert "ポ" in kinds
        assert "ブ" in kinds
        # 先週金曜は xs[2](先週月)と xs[3](今週月)の間 → 週バーにスナップせず按分
        assert 30.0 < kinds["ポ"]["x"] < 40.0
        # 2週前月曜+3日は2週前〜先週の間に按分される (週バーにスナップしない)
        assert 20.0 < kinds["ブ"]["x"] < 30.0

    def test_chart_markers_render_and_size(self):
        """build_price_rs_chart_full: ポ三角/ブダイヤが線より後 (前面) に描画・強度でサイズ可変"""
        from datetime import timedelta
        anchor_now, anchor_day = self._anchor()
        price_log = [(anchor_day - timedelta(weeks=i), 1000 + i) for i in range(20)]
        mmdd = anchor_day.strftime("%m/%d")

        def _stock(pp=None, bo=None):
            s = {"trend_template": [], "access_date_price": anchor_now}
            if pp is not None:
                s["pocket_pivot"] = pp
            if bo is not None:
                s["breakout"] = bo
            return s

        # RSライン (polyline) を出すため rs_line を与える (株価系列は廃止済み)
        rs_line = [(anchor_day - timedelta(weeks=i), 1.0 + i * 0.01) for i in range(20)]
        svg, _ = helpers.build_price_rs_chart_full(
            price_log, rs_line, False,
            stock=_stock(pp=["%s,0" % mmdd], bo=["%s,180" % mmdd]))
        assert "#2e7d32" in svg and "#f57c00" in svg  # ポ緑・ブ橙
        # マーカー (polygon) は polyline 群より後 = 最前面
        assert svg.rindex("polygon") > svg.rindex("polyline")
        # tooltip に発生日 (M/D, ゼロ埋めなし) を明示する (週足チャートの
        # X 位置だけでは発生日が読み取りづらいため)
        sig_md = "%d/%d" % (anchor_day.month, anchor_day.day)
        assert "<title>ポ %s " % sig_md in svg
        assert "<title>ブ %s " % sig_md in svg
        # ポの強度でサイズが変わる: 強(乖離0, size6) vs 弱(乖離-5, size3)
        svg_strong, _ = helpers.build_price_rs_chart_full(
            price_log, rs_line, False, stock=_stock(pp=["%s,0" % mmdd]))
        svg_weak, _ = helpers.build_price_rs_chart_full(
            price_log, rs_line, False, stock=_stock(pp=["%s,-5" % mmdd]))
        assert svg_strong != svg_weak  # サイズ差で polygon 座標が変わる
        # stock なしなら polygon は出ない
        svg2, _ = helpers.build_price_rs_chart_full(price_log, [], False)
        assert "#f57c00" not in svg2

    @pytest.mark.parametrize("sig, misses, mark, title", [
        (",150,1,6.5", [], "ブ+", "<title>ブ+ %s (中) 直前10日の値幅 6.5%%"),
        (",150,1,12.0", [], "ブ", "<title>ブ %s (中) 直前10日の値幅 12.0%%"),
        (",150,0,6.5", ["ma40Up"], "—", "<title>ブ(ex/中) %s 出来高+150%% 高値未更新・ステージ2でない・対象外"),
    ])
    def test_breakout_grade_and_reject_display(self, sig, misses, mark, title):
        """issue #578: 一覧の記号はブ+ / ブ。条件から外れたブは一覧に出さず、チャートに理由つきの中抜きで出す"""
        from datetime import timedelta
        anchor_now, anchor_day = self._anchor()
        stock = {"breakout": [anchor_day.strftime("%m/%d") + sig], "trend_template": misses,
                 "access_date_price": anchor_now}
        assert helpers._format_signal(stock)[0] == mark
        price_log = [(anchor_day - timedelta(weeks=i), 1000 + i) for i in range(20)]
        rs_line = [(anchor_day - timedelta(weeks=i), 1.0 + i * 0.01) for i in range(20)]
        svg, _ = helpers.build_price_rs_chart_full(price_log, rs_line, False, stock=stock)
        assert title % ("%d/%d" % (anchor_day.month, anchor_day.day)) in svg

    def test_chart_marker_band_uses_signal_tooltip_only(self):
        """詳細チャートはRS hover面とシグナルマーカー帯を分離する。"""
        from datetime import timedelta
        anchor_now, anchor_day = self._anchor()
        price_log = [(anchor_day - timedelta(weeks=i), 1000 + i) for i in range(20)]
        rs_line = [(anchor_day - timedelta(weeks=i), 1.0 + i * 0.01) for i in range(20)]
        mmdd = anchor_day.strftime("%m/%d")
        stock = {
            "trend_template": [],
            "access_date_price": anchor_now,
            "breakout": ["%s,180" % mmdd],
        }

        svg, tooltip = helpers.build_price_rs_chart_full(price_log, rs_line, False, stock=stock)

        assert '<g pointer-events="none">' in svg
        assert '<rect x="0" y="0"' in svg
        assert "<title>%s</title></rect>" % html.escape(tooltip) in svg
        assert 'fill-opacity="0.001"' in svg
        assert "<title>ブ %d/%d " % (anchor_day.month, anchor_day.day) in svg


class TestBuildTrendInfoMa10:
    """トレンド列の10日MA乖離マーカー (通常は黒点線、30日10ma維持期間ありで赤太点線)"""

    @pytest.mark.parametrize("kairi_ma10,streak,expect_marker,expect_red", [
        (5.0, False, True, False),    # 通常: 黒の点線
        (5.0, True, True, True),      # 30日10ma維持期間あり: 赤の太点線
        (None, False, False, False),  # 10ma乖離なし: マーカー描かれない
    ])
    def test_ma10_marker(self, kairi_ma10, streak, expect_marker, expect_red):
        stock = {
            "trend_template": [],          # ◎ (全通過) で symbol が出る
            "price_kairi_wma10": 3.0,
            "price_kairi_ma10": kairi_ma10,
            "ma10_above_streak_30": streak,
        }
        info = helpers.build_trend_info(stock)
        svg = info["kairi_gauge_svg"]
        # 通常も赤も点線 (dasharray)。マーカー有無は乖離値の有無で決まる
        assert ("stroke-dasharray" in svg) is expect_marker
        assert ("#c62828" in svg) is expect_red  # 赤は streak のときだけ
        # tooltip に10日MA乖離行が入る
        assert "10日MA乖離:" in info["tooltip"]
        assert ("赤太点線: 10ma 30日維持中" in info["tooltip"]) is streak


# _classify_market_category (運用総額の市場別内訳)
# ==================================================
@pytest.mark.parametrize("market,is_nikkei225,expected", [
    ("東証Ｐ", True, "日経225"),        # 225優先
    ("東証Ｐ", False, "TOPIX"),          # プライム非225 (実DB短縮形)
    ("東証Ｇ", False, "グロース"),       # グロース (実DB短縮形)
    ("東証Ｇ", True, "日経225"),         # 225はグロースより優先 (実際上はまず無いが仕様確認)
    ("東証Ｓ", False, "その他"),         # スタンダード
    ("名証Ｍ", False, "その他"),         # 地方市場
    ("東証プライム", False, "TOPIX"),    # 長い表記も吸収
    ("東証グロース", False, "グロース"), # 長い表記も吸収
    ("", False, "その他"),               # market 空
    (None, False, "その他"),             # market None
])
def test_classify_market_category(market, is_nikkei225, expected):
    assert helpers._classify_market_category(market, is_nikkei225) == expected


def test_classify_market_category_legacy_nikkei225_cache(monkeypatch):
    """旧DBで is_nikkei225 が無い場合はHTMLキャッシュ判定で日経225に補完する。"""
    monkeypatch.setattr(
        helpers,
        "_is_nikkei225_from_cached_master_html",
        lambda code_s: code_s == "7203",
    )

    assert helpers._classify_market_category("東証Ｐ", None, code_s="7203") == "日経225"
    assert helpers._classify_market_category("東証Ｐ", None, code_s="9999") == "TOPIX"
    # 更新済みDBの明示 False は尊重し、キャッシュ補完しない
    assert helpers._classify_market_category("東証Ｐ", False, code_s="7203") == "TOPIX"


# ==================================================
# issue #361: 概算損益・成績サマリー
# ==================================================

@pytest.mark.parametrize("pls, checks", [
    # 勝ち負け混在: +20%(amt100) 勝ち, -10%(amt100) 負け → win_rate50, payoff 20/10=2.0
    # 勝ち平均+20%, 負け平均-10%, 期待値 (20*100-10*100)/200 = +5%
    ([{"return_pct": 20, "hold_days": 5, "amount": 100},
      {"return_pct": -10, "hold_days": 15, "amount": 100}],
     {"win_rate": 50.0, "payoff_ratio": 2.0, "n_win": 1, "n_lose": 1,
      "avg_return_win": 20.0, "avg_return_lose": -10.0, "expectancy": 5.0}),
    # 0% は負け扱い、期待値は 0%
    ([{"return_pct": 0, "hold_days": 3, "amount": 100}],
     {"win_rate": 0.0, "n_win": 0, "n_lose": 1,
      "avg_return_win": None, "avg_return_lose": 0.0, "expectancy": 0.0}),
    # 負け0件 → payoff None、負け平均は None、期待値は勝ち平均と一致
    ([{"return_pct": 20, "hold_days": 5, "amount": 100}],
     {"win_rate": 100.0, "payoff_ratio": None, "n_win": 1, "n_lose": 0,
      "avg_return_win": 20.0, "avg_return_lose": None, "expectancy": 20.0}),
    # 金額加重: 勝ち +10%(amt300) と +30%(amt100) → (10*300+30*100)/400 = 15%
    # 期待値 (10*300+30*100-20*100)/500 = (3000+3000-2000)/500 = 8%
    ([{"return_pct": 10, "hold_days": 5, "amount": 300},
      {"return_pct": 30, "hold_days": 5, "amount": 100},
      {"return_pct": -20, "hold_days": 5, "amount": 100}],
     {"avg_return_win": 15.0, "avg_return_lose": -20.0, "expectancy": 8.0}),
])
def test_calc_trade_summary(pls, checks):
    s = trade_episodes.calc_trade_summary(pls)
    assert s is not None
    for k, v in checks.items():
        assert s[k] == v


def test_calc_trade_summary_empty_returns_none():
    assert trade_episodes.calc_trade_summary([]) is None


# --- 往復行 (買→売の1行化, issue #421) ---------------------------------------

def _ep(kind, fills, closed=True, is_short=False):
    """往復行テスト用の最小エピソード。build_round_trips は fills だけ見る。"""
    return {"kind": kind, "fills": fills, "closed": closed, "is_short": is_short}


def _f(date_s, side, qty, price, trade_kind="", **kw):
    f = {"trade_date": date_s, "side": side, "qty": qty, "price": price,
         "trade_kind": trade_kind, "broker": "楽天"}
    f.update(kw)
    return f


@pytest.mark.parametrize("ep, expected", [
    # 信用の1:1往復: CSVの建玉情報 (tate_date/tate_price) から建値・保有日数が入る
    (_ep("信用", [
        _f("2026-04-08", "buy", 100, 3050.0, "信用新規"),
        _f("2026-07-06", "sell", 100, 4710.0, "信用返済",
           tate_price=3050.0, tate_date="2026-04-08", fill_pl=166000,
           fill_return_pct=54.43, hold_days=89),
     ]),
     [("2026-04-08", "2026-07-06", 100, 3050.0, 4710.0, 89, 166000)]),
    # 買い1本が複数売りに分割される (4258 04/08 200株相当)。
    # 100株は決済済み、残り100株は保有中行になる。
    # 同じ買付日なので決済日の降順 (決済済みが上、保有中が下)。
    (_ep("信用", [
        _f("2026-04-08", "buy", 200, 3050.0, "信用新規"),
        _f("2026-07-06", "sell", 100, 4710.0, "信用返済",
           tate_price=3050.0, tate_date="2026-04-08", fill_pl=166000, hold_days=89),
     ], closed=False),
     [("2026-04-08", "2026-07-06", 100, 3050.0, 4710.0, 89, 166000),
      ("2026-04-08", None, 100, 3050.0, None, None, None)]),
    # 現物の FIFO 充当 (6479相当): 古い買いから順に売りへ充当する
    (_ep("現物", [
        _f("2026-02-26", "buy", 100, 3350.0, "現物"),
        _f("2026-03-04", "buy", 100, 3025.0, "現物"),
        _f("2026-06-12", "sell", 100, 4408.0, "現物"),
        _f("2026-08-21", "sell", 100, 3359.0, "現物"),
     ]),
     [("2026-03-04", "2026-08-21", 100, 3025.0, 3359.0, 170, 33400),
      ("2026-02-26", "2026-06-12", 100, 3350.0, 4408.0, 106, 105800)]),
    # 建情報なしの信用返済でも、エピソード内に残る建玉が一意なら建値・保有日数を
    # 補完する (inferred_open)。建玉は消費するので「保有中」行は残らない。
    (_ep("信用", [
        _f("2026-04-08", "buy", 100, 3050.0, "信用新規"),
        _f("2026-08-25", "sell", 100, 4230.0, "信用返済", settle_pl=-2760, fill_pl=-2760),
     ]),
     [("2026-04-08", "2026-08-25", 100, 3050.0, 4230.0, 139, -2760)]),
    # 現引はCSVの建玉情報で引き当てる。先頭から機械的に消費すると別の建玉を消し、
    # 実際に振り替えた玉が「保有中」行として残ってしまう (6366 相当)。
    (_ep("信用", [
        _f("2026-04-14", "buy", 400, 1125.0, "信用新規"),
        _f("2026-04-22", "buy", 300, 1060.0, "信用新規"),
        _f("2026-05-11", "buy", 300, 1061.62, "現引",
           tate_price=1060.0, tate_date="2026-04-22"),
        _f("2026-05-11", "sell", 400, 960.0, "信用返済",
           tate_price=1125.0, tate_date="2026-04-14", fill_pl=-66000, hold_days=27),
     ]),
     # 同日決済なので建日の降順 (04-22 の現引が先、04-14 の返済が後)
     [("2026-04-22", "2026-05-11", 300, 1060.0, 1061.62, 19, None),
      ("2026-04-14", "2026-05-11", 400, 1125.0, 960.0, 27, -66000)]),
])
def test_build_round_trips(ep, expected):
    rows = trade_episodes.build_round_trips(ep)
    got = [(r["open_date"], r["close_date"], r["qty"], r["open_price"],
            r["close_price"], r["hold_days"], r["pl"]) for r in rows]
    assert got == expected


def test_build_round_trips_genbutsu_partial_sell_diverges_from_average_cost():
    """現物の未クローズ部分売却では FIFO と平均取得単価法が一致しない (issue #421)。

    100@100買 → 100@200買 → 100@150売 (100株残) で FIFO +5,000 / 平均法 0。
    これは意図的な差異なので、一致を期待するテストにはしない。全株売却されれば
    総額は一致する (test_build_round_trips の現物ケースが実現損益と一致する)。
    """
    ep = _ep("現物", [
        _f("2026-01-01", "buy", 100, 100.0, "現物"),
        _f("2026-01-02", "buy", 100, 200.0, "現物"),
        _f("2026-01-03", "sell", 100, 150.0, "現物"),
    ], closed=False)
    rows = trade_episodes.build_round_trips(ep)
    closed = [r for r in rows if r["closed"]]
    assert sum(r["pl"] for r in closed) == 5000  # FIFO: 100円の玉を150円で売った
    # 残った100株 (200円の玉) は保有中行として出る
    assert [(r["open_price"], r["qty"]) for r in rows if not r["closed"]] == [(200.0, 100)]


@pytest.mark.parametrize("ep, expected", [
    # 返済が複数ロットにまたがる場合は按分する (PR #422 レビュー指摘)。
    # 先頭ロットから全数量を引くと残数が負になり、決済済みの2本目が
    # 「保有中」として残ってしまう。
    (_ep("信用", [
        _f("2026-01-05", "buy", 100, 1000.0, "信用新規"),
        _f("2026-01-05", "buy", 100, 1000.0, "信用新規"),
        _f("2026-02-05", "sell", 200, 1200.0, "信用返済",
           tate_price=1000.0, tate_date="2026-01-05", fill_pl=40000),
     ]),
     [("2026-01-05", "2026-02-05", 200, 1000.0, 1200.0, 31, 40000)]),
    # 現物FIFOは同じ証券会社のロットを優先する (PR #422 レビュー指摘)。
    # 他社の買いと突き合わせると誤った建値のリターンになる。
    # SBI売(2,500)はSBI買(2,000)と、楽天売(1,500)は楽天買(1,000)と対応する。
    (_ep("現物", [
        _f("2026-01-05", "buy", 100, 1000.0, "現物", broker="楽天"),
        _f("2026-01-06", "buy", 100, 2000.0, "現物", broker="SBI"),
        _f("2026-02-05", "sell", 100, 2500.0, "現物", broker="SBI"),
        _f("2026-02-06", "sell", 100, 1500.0, "現物", broker="楽天"),
     ]),
     [("2026-01-06", "2026-02-05", 100, 2000.0, 2500.0, 30, 50000),
      ("2026-01-05", "2026-02-06", 100, 1000.0, 1500.0, 32, 50000)]),
])
def test_build_round_trips_lot_allocation(ep, expected):
    rows = trade_episodes.build_round_trips(ep)
    got = [(r["open_date"], r["close_date"], r["qty"], r["open_price"],
            r["close_price"], r["hold_days"], r["pl"]) for r in rows]
    assert got == expected


def test_build_round_trips_no_cross_broker_fallback():
    """同社の建玉が無い売却は他社ロットを消費しない (PR #422 レビュー指摘)。

    買付が取込範囲外の売却が別の証券会社の建玉を消費すると、架空の損益を出した
    うえでその建玉の保有株数まで消える。楽天100株保有 + SBI売却のみ のケースで、
    フォールバックすると楽天の建値で +150,000円 と誤表示していた。
    """
    ep = _ep("現物", [
        _f("2026-01-05", "buy", 100, 1000.0, "現物", broker="楽天"),
        _f("2026-02-05", "sell", 100, 2500.0, "現物", broker="SBI"),
    ], closed=False)
    rows = trade_episodes.build_round_trips(ep)
    # 楽天の100株は保有中のまま / SBI売却は建値を伏せた売りのみ行
    assert [(r["open_date"], r["open_price"], r["qty"], r["closed"], r["pl"])
            for r in rows] == [
        ("2026-01-05", 1000.0, 100, False, None),
        (None, None, 100, True, None),
    ]


def test_build_round_trips_open_rows_get_unrealized_pl():
    """保有中ロットに含み損益を設定する (PR #422 レビュー指摘)。

    残数量 × (現在値 - 建値)。エピソード行の含み損益と定義を揃える。
    確定損益と区別できるよう unrealized=True を立てる。
    """
    ep = _ep("現物", [
        _f("2026-01-05", "buy", 100, 1000.0, "現物"),
        _f("2026-01-06", "buy", 100, 2000.0, "現物"),
    ], closed=False)
    ep["current_price"] = 3000.0
    rows = trade_episodes.build_round_trips(ep)
    assert [(r["open_price"], r["pl"], round(r["return_pct"]), r["unrealized"])
            for r in rows] == [
        (2000.0, 100000, 50, True),
        (1000.0, 200000, 200, True),
    ]


def test_build_round_trips_keeps_csv_tate_price_when_lot_missing():
    """建情報が一致する建玉が無くても、建値はCSVの値を使う (PR #422 レビュー指摘)。

    別ロットを「CSVが指定した建玉」として割り当てると、実際に残る建玉が逆になる。
    建玉が余っていれば数量だけ消費するが、表示する建値はCSV由来のままにする。
    """
    ep = _ep("信用", [
        _f("2026-02-01", "buy", 200, 2000.0, "信用新規"),
        _f("2026-03-01", "sell", 100, 1200.0, "信用返済",
           tate_price=1000.0, tate_date="2026-01-05", fill_pl=20000),
    ], closed=False)
    rows = trade_episodes.build_round_trips(ep)
    # 決済行の建値は CSV の 1,000 (02-01 の 2,000 を流用しない)
    closed = [r for r in rows if r["closed"]]
    assert [(r["open_date"], r["open_price"]) for r in closed] == [("2026-01-05", 1000.0)]
    # 02-01 の建玉は 100株が保有中として残る
    assert [(r["open_date"], r["qty"]) for r in rows if not r["closed"]] == [("2026-02-01", 100)]


class TestEpisodeStrategyDrift:
    """遡り取込による戦略ひもづけのズレ検出 (issue #419)"""

    def _add(self, ps, db, dt, side, qty, dedup_key):
        fill = ps.create_fill("1001", trade_date=dt, side=side, qty=qty, price=1000.0,
                              amount=qty * 1000, trade_kind="現物", dedup_key=dedup_key)
        ps.append_fill(fill, db_path=db)

    def test_backdated_import_marks_drift(self, tmp_path):
        """後から入った古い約定でラウンドの区切りが変わったら drift を立てる。

        episode_key (min(seq)) は生き残るため、指紋が無いと戦略が別の取引を
        指したまま静かに集計へ混入する。
        """
        import portfolio_shelve as ps

        db = str(tmp_path / "drift_db")
        ps.seed_trade_ideas(db_path=db)
        self._add(ps, db, "2026-02-01", "buy", 100, "a")
        self._add(ps, db, "2026-03-01", "sell", 100, "b")

        ep = trade_episodes.build_fill_episodes(db_path=db)[0]
        ps.set_episode_strategy(
            ep["episode_key"], "中期テーマ",
            fingerprint=ps.episode_fingerprint(ep["fills"]),
            hold_days=trade_episodes.episode_hold_days(ep), db_path=db,
        )
        assert trade_episodes.build_fill_episodes(db_path=db)[0]["strategy_drift"] is False

        # 01-05 の買いが後から入り、02-01 の玉と繋がって未決済に戻る
        self._add(ps, db, "2026-01-05", "buy", 100, "c")
        after = [e for e in trade_episodes.build_fill_episodes(db_path=db)
                 if e["episode_key"] == ep["episode_key"]][0]
        assert after["strategy_drift"] is True

    def test_orphan_counted_when_key_disappears(self, tmp_path):
        """対応先を失ったひもづけは orphan として数える (印を立てる相手がいない)。"""
        import portfolio_shelve as ps

        db = str(tmp_path / "orphan_db")
        ps.seed_trade_ideas(db_path=db)
        self._add(ps, db, "2026-02-01", "buy", 100, "a")

        ps.set_episode_strategy(ps.fill_episode_key("9999", "現物", 1), "中期テーマ",
                                db_path=db)
        episodes = trade_episodes.build_fill_episodes(db_path=db)
        assert trade_episodes.count_orphan_strategies(episodes, db_path=db) == 1


class TestIrQaCrud:
    """issue #436: IR問い合わせ回答の CRUD (id 指定・10件上限)。"""

    def test_add_update_delete_by_id(self, populated_db):
        """保存順と表示順が食い違う状態でも、id 指定が正しいエントリに当たる。

        ir_qa は保存順 (追加順) と表示順 (answered_at 降順) が一致しない。
        index で特定すると別レコードを壊すため、id で引けることを回帰確認する。
        """
        helpers.add_ir_qa("3496", "2026/01/05", "古い回答")
        # 後から新しい日付を足すと、表示順では先頭 = 2件目に追加したもの
        entries = helpers.add_ir_qa("3496", "2026/08/20", "新しい回答")
        assert [e["answered_at"] for e in entries] == ["2026/08/20", "2026/01/05"]

        old_id = entries[1]["id"]
        # 表示順で末尾 (= 追加順では先頭) を id 指定で更新する
        entries = helpers.update_ir_qa("3496", old_id, "2026/01/05", "古い回答を訂正")
        target = [e for e in entries if e["id"] == old_id][0]
        assert "古い回答を訂正" in target["body"]
        # もう一方は無傷
        assert "新しい回答" in [e for e in entries if e["id"] != old_id][0]["body"]

        entries = helpers.delete_ir_qa("3496", old_id)
        assert [e["answered_at"] for e in entries] == ["2026/08/20"]

    def test_rejects_add_at_max_without_dropping_entries(self, populated_db):
        """上限到達後の追加は拒否し、既存エントリを1件も失わない。

        切り捨て方式だと、古い日付を追加したときに「追加した回答自体」が
        捨てられたまま成功扱いになる。IR回答は再取得できない一次情報なので、
        黙って消さずに IrQaLimitError で拒否する。
        """
        for i in range(1, rs.IR_QA_MAX + 1):
            helpers.add_ir_qa("3496", f"2026/01/{i:02d}", f"回答{i}")
        before = rs.get_research_record("3496")["ir_qa"]
        assert len(before) == rs.IR_QA_MAX

        # 最古より更に古い日付 = 切り捨て方式なら新規自身が消えていたケース
        with pytest.raises(helpers.IrQaLimitError):
            helpers.add_ir_qa("3496", "2025/12/31", "上限超過で追加されない回答")

        after = rs.get_research_record("3496")["ir_qa"]
        assert [e["id"] for e in after] == [e["id"] for e in before]

        # 上限到達中でも既存エントリの更新・削除は通る
        helpers.update_ir_qa("3496", before[0]["id"], "2026/01/20", "更新後")
        entries = helpers.delete_ir_qa("3496", before[0]["id"])
        assert len(entries) == rs.IR_QA_MAX - 1

    @pytest.mark.parametrize("answered_at, body, exc", [
        ("2026-08-20", "本文", ValueError),   # 日付形式が YYYY/MM/DD でない
        ("2026/08/20", "   ", ValueError),    # 本文が実質空
    ])
    def test_invalid_input_raises(self, populated_db, answered_at, body, exc):
        with pytest.raises(exc):
            helpers.add_ir_qa("3496", answered_at, body)

    def test_unknown_id_raises_keyerror(self, populated_db):
        helpers.add_ir_qa("3496", "2026/08/20", "回答")
        with pytest.raises(KeyError):
            helpers.update_ir_qa("3496", "deadbeef", "2026/08/21", "x")
        with pytest.raises(KeyError):
            helpers.delete_ir_qa("3496", "deadbeef")


class TestEpisodeChart:
    """エピソード単位の週足チャート (issue #366)。"""

    @staticmethod
    def _ep(**kw):
        ep = {"code_s": "9999", "kind": "現物", "open_date": "2026-03-04",
              "close_date": "2026-04-15", "closed": True, "fills": []}
        ep.update(kw)
        return ep

    @pytest.mark.parametrize("kind", ["現物", "信用"])
    def test_split_chart_uses_original_fills_without_double_adjustment(self, monkeypatch, kind):
        """分割前の現物・信用は同じ座標に換算し、tooltipと保存済みfillは元の値を保つ。"""
        import copy

        fills = [
            {"seq": i, "code_s": "278A", "trade_date": d, "side": side, "qty": 100,
             "price": price, "broker": "SBI", "trade_kind": tk, "settle_pl": pl}
            for i, d, side, price, tk, pl in [
                (1, "2026-08-05", "buy", 13500, "現物" if kind == "現物" else "信用新規", None),
                (2, "2026-08-07", "sell", 11980, "現物" if kind == "現物" else "信用返済", -152621)]
        ]
        before = copy.deepcopy(fills)
        events = [{"ex_date": "2026-09-29", "ratio": 2.0}]
        ep = trade_episodes._episodes_for_code("278A", "銘柄", fills, {"278A": events}, {})[0]
        bars = {date(2026, 7, 6) + _dt.timedelta(weeks=i): (6035, 10000, 7195, 5045) for i in range(14)}
        monkeypatch.setattr(helpers, "load_weekly_closes", lambda code: bars)
        markers, skipped = helpers._episode_markers(ep, bars)
        assert skipped == 0
        assert [m["price"] for m in markers] == [6750, 5990]
        assert [m["qty"] for m in markers] == [100, 100]
        svg = helpers.build_episode_chart(ep, exit_rule={"stop_loss_pct": 10})
        assert svg.count("<polygon") == 2
        assert "100株 @13,500円" in svg
        assert "描画価格 6,750.00円" in svg
        assert "ep-lot-link" in svg
        assert "ep-stop-line" in svg
        assert fills == before

    @pytest.mark.parametrize("events,expected", [
        ([{"ex_date": "2026-03-10", "ratio": 2}, {"ex_date": "2026-03-20", "ratio": 3}], [100, 200, 600]),
        ([{"ex_date": "2026-03-10", "ratio": 0.5}], [1200, 600, 600]),
        ([{"ex_date": "2026-04-01", "ratio": 2}], [600, 600, 600]),
    ])
    def test_chart_split_date_boundary_and_cumulative_ratio(self, events, expected):
        """権利落ち当日は換算せず、複数分割・併合を累積し、古いキャッシュには適用しない。"""
        ep = self._ep(split_adjustments=events, fills=[
            {"trade_date": d, "side": "buy", "qty": 100, "price": 600}
            for d in ["2026-03-09", "2026-03-10", "2026-03-20"]])
        adjusted = helpers._episode_chart_fills(ep, {date(2026, 3, 30): (100, 1000)})
        assert [f["price"] for f in adjusted] == expected
        assert all(f["price"] * f["qty"] == 60000 for f in adjusted)

    def test_chart_split_midweek_uses_cache_saved_date(self, monkeypatch, tmp_path):
        """週途中の権利落ちは月曜バーではなくキャッシュの取得日で換算を判定する。"""
        import json
        import price

        cache = tmp_path / "weekly_9999.json"
        monkeypatch.setattr(price, "YFINANCE_WEEKLY_CACHE_FNAME", str(tmp_path / "weekly_%s.json"))
        bars = {date(2026, 8, 24) + _dt.timedelta(weeks=i): (1000, 10000) for i in range(6)}
        monkeypatch.setattr(helpers, "load_weekly_closes", lambda code: bars)
        ep = self._ep(open_date="2026-09-25", close_date="2026-09-28",
                      split_adjustments=[{"ex_date": "2026-09-29", "ratio": 2}], fills=[
                          {"trade_date": d, "side": s, "price": 2000, "qty": 100}
                          for d, s in [("2026-09-25", "buy"), ("2026-09-28", "sell")]])
        cache.write_text(json.dumps({"saved_at": "2026-09-28T17:00:00"}))
        assert helpers.build_episode_chart(ep).count("<polygon") == 0
        cache.write_text(json.dumps({"saved_at": "2026-10-02T17:00:00"}))
        assert helpers.build_episode_chart(ep).count("<polygon") == 2

    @pytest.mark.parametrize("open_date,close_date,exp_start,exp_end", [
        # クローズ済み: 前後4週。窓の両端は月曜アンカーに丸める。
        ("2026-03-04", "2026-04-15", date(2026, 2, 2), date(2026, 5, 11)),
        # 短期ラウンド (同一週で建てて決済) でも前後4週で10本程度が確保される。
        ("2026-03-04", "2026-03-06", date(2026, 2, 2), date(2026, 3, 30)),
        # 保有中: close_date が無いので末尾は直近確定週のまま (後ろの余白を取らない)。
        ("2026-03-04", None, date(2026, 2, 2), date(2026, 5, 4)),
    ])
    def test_window(self, open_date, close_date, exp_start, exp_end):
        ep = self._ep(open_date=open_date, close_date=close_date, closed=bool(close_date))
        start, end = helpers._episode_window(ep, date(2026, 5, 4))
        assert (start, end) == (exp_start, exp_end)

    @pytest.mark.parametrize("trade_date", ["2026-03-02", "2026-03-04", "2026-03-08"])
    def test_monday_anchor(self, trade_date):
        """週内のどの曜日の約定も同じ月曜バーへ割り当てる (週後半が翌週へ吸われない)。"""
        assert helpers._monday_of(date.fromisoformat(trade_date)) == date(2026, 3, 2)

    def test_weekly_cache_missing_returns_empty(self, monkeypatch, tmp_path):
        """キャッシュが無い/壊れていても例外を出さず空を返す (webapp は yfinance を呼ばない)。"""
        import price

        monkeypatch.setattr(price, "YFINANCE_WEEKLY_CACHE_FNAME", str(tmp_path / "nope_%s.json"))
        assert helpers.load_weekly_closes("9999") == {}

        broken = tmp_path / "broken_9999.json"
        broken.write_text("{ not json", encoding="utf-8")
        monkeypatch.setattr(price, "YFINANCE_WEEKLY_CACHE_FNAME", str(tmp_path / "broken_%s.json"))
        assert helpers.load_weekly_closes("9999") == {}

    def test_weekly_high_low_loaded_with_fallback(self, monkeypatch):
        """週足は (終値, 出来高, 高値, 安値) で読む。高安が壊れた行は終値で代用する。"""
        import price

        rows = [["2026年3月2日", "1000", "1,100", "900", "1,050", "0", "0", "5,000"],
                ["2026年3月9日", "1000", "x", "900", "1,060", "0", "0", "6,000"]]
        monkeypatch.setattr(price, "_load_yfinance_cache", lambda fname: (None, rows))
        bars = helpers.load_weekly_closes("9999")
        assert bars[date(2026, 3, 2)] == (1050.0, 5000.0, 1100.0, 900.0)
        assert bars[date(2026, 3, 9)] == (1060.0, 6000.0, 1060.0, 1060.0)

    def test_chart_draws_weekly_high_low_bars(self, monkeypatch):
        """週ごとの高値〜安値の縦線を描き、縦軸もその範囲まで広げる。"""
        closes = {date(2026, 3, 2) + _dt.timedelta(weeks=i): (1000.0, 10000.0, 1300.0, 800.0)
                  for i in range(8)}
        monkeypatch.setattr(helpers, "load_weekly_closes", lambda code_s: closes)
        ep = self._ep(fills=[
            {"trade_date": d, "side": s, "qty": 100, "price": p, "broker": "楽天"}
            for d, s, p in [("2026-03-11", "buy", 1000), ("2026-04-08", "sell", 1010)]])
        svg = helpers.build_episode_chart(ep)
        assert svg.count('class="ep-hl"') >= 6
        assert "高値 1,300 / 安値 800 / 終値 1,000" in svg
        assert ">1,3" in svg  # 縦軸の上端ラベルが高値 (+余白) まで届く

    def test_chart_draws_latest_sale_on_week_aggregated_from_daily_cache(self, monkeypatch):
        from webapp import weekly_chart

        bars = {date(2026, 11, 16): (2400, 10000, 2450, 2300),
                date(2026, 11, 23): (2500, 10000, 2550, 2400)}
        monkeypatch.setattr(helpers, "load_weekly_closes", lambda code_s: bars)
        monkeypatch.setattr(weekly_chart, "read_daily_bars", lambda code_s: {
            date(2026, 12, 1): {"o": 2510, "h": 2600, "l": 2480, "c": 2570, "v": 3000},
            date(2026, 11, 30): {"o": 2490, "h": 2530, "l": 2460, "c": 2510, "v": 2000},
        })
        ep = self._ep(open_date="2026-11-24", close_date="2026-12-01", fills=[
            {"trade_date": "2026-11-24", "side": "buy", "qty": 100, "price": 2500},
            {"trade_date": "2026-12-01", "side": "sell", "qty": 100, "price": 2571},
        ])
        svg = helpers.build_episode_chart(ep)
        assert "2026-12-01 決済 100株 @2,571円" in svg
        assert "高値 2,600 / 安値 2,460 / 終値 2,570" in svg
        assert "出来高 5,000株" in svg
        assert "12/1 までの日足を集計" in svg
        assert "直近の約定" not in svg

    def test_chart_hollows_held_lot_marker(self, monkeypatch):
        """保有中の玉の建てマーカーだけ中抜きにし、明細行と同じ data-lot を持たせる。"""
        closes = {date(2026, 3, 2) + _dt.timedelta(weeks=i): (1000.0, 10000.0, 1300.0, 800.0)
                  for i in range(8)}
        monkeypatch.setattr(helpers, "load_weekly_closes", lambda code_s: closes)
        ep = self._ep(close_date=None, closed=False, fills=[
            {"trade_date": d, "side": s, "qty": 100, "price": p, "broker": "楽天"}
            for d, s, p in [("2026-03-04", "buy", 1000), ("2026-03-18", "sell", 1010),
                            ("2026-04-01", "buy", 1020)]])
        svg = helpers.build_episode_chart(ep)
        # 3/4 の玉は 3/18 に決済済みなので線を引き、4/1 の玉は保有中なので中抜き
        assert svg.count('class="ep-lot-link"') == 1
        assert svg.count('class="ep-held-in"') == 1
        assert 'data-lots="2026-04-01|"' in svg and "保有中の玉を含む" in svg

    def test_chart_draws_kessan_lines(self, monkeypatch):
        """窓に入る週の決算・修正だけ縦線にする。同じ週は1本にまとめ、方向は開示から付ける。"""
        import disclosure
        import gyoseki

        closes = {date(2026, 3, 2) + _dt.timedelta(weeks=i): (1000.0, 10000.0, 1300.0, 800.0)
                  for i in range(8)}  # 3/2〜4/20 の週
        monkeypatch.setattr(helpers, "load_weekly_closes", lambda code_s: closes)
        monkeypatch.setattr(gyoseki, "load_kessan_dates", lambda code_s: {
            # 2/27 は窓の左外、4/24 は右端の週 (4/20) の金曜、5/1 は窓の右外
            "kessan": ["2026-02-27", "2026-03-10", "2026-04-24", "2026-05-01"],
            "shusei": ["2026-03-10", "2026-03-25"]})
        monkeypatch.setattr(disclosure, "load_revision_directions",
                            lambda code_s: {"2026-03-10": "上方"})
        svg = helpers.build_episode_chart(self._ep())
        assert svg.count('class="ep-kessan"') == 3
        assert "2026-03-10 決算発表 / 2026-03-10 上方修正" in svg
        assert ">決・上<" in svg
        assert "2026-03-25 業績修正" in svg and ">修<" in svg
        assert "2026-04-24 決算発表" in svg
        assert "2026-02-27" not in svg and "2026-05-01" not in svg

    @pytest.mark.parametrize("day,expect", [
        ("2026-07-07", ("決0", "same")),
        ("2026-07-08", ("決+1", "after")),
        ("2026-07-06", ("決-1", "before")),
        ("2026-07-03", ("決-2", "before")),   # 土日は数えない
        ("2026-07-14", ("決+5", "after")),
        ("2026-07-15", None),                      # 5営業日より離れたら付けない
        ("2026-09-25", ("上+1", "after")),  # 修正だけの日は方向つき
        (None, None),
    ])
    def test_kessan_note(self, monkeypatch, day, expect):
        """約定日が決算・修正の何営業日前後かを文字にする。当日は前後を断定しない。"""
        import disclosure
        import gyoseki

        monkeypatch.setattr(gyoseki, "load_kessan_dates", lambda code_s: {
            "kessan": ["2026-07-07"], "shusei": ["2026-07-07", "2026-09-24"]})
        monkeypatch.setattr(disclosure, "load_revision_directions",
                            lambda code_s: {"2026-09-24": "上方"})
        note = helpers.kessan_note("9999", day, {})
        assert (note and (note["label"], note["tone"])) == expect
        if day == "2026-09-25":
            assert note["title"].startswith("上方修正の翌日 (2026-09-24)")

    @pytest.mark.parametrize("kw,expect", [
        ({"split_suspect": True}, "分割・併合の可能性"),
        ({}, "週足の株価データがありません"),
    ])
    def test_degrades_without_raising(self, monkeypatch, kw, expect):
        """描けない条件では 500 にせず説明文へ縮退する。"""
        monkeypatch.setattr(helpers, "load_weekly_closes", lambda code_s: {})
        assert expect in helpers.build_episode_chart(self._ep(**kw))

    @pytest.mark.parametrize("rule,is_short,ma_label,has_stop", [
        # 50日線は週足では10週線で近似する。損切りは平均取得単価から。
        ({"ma_kind": "day", "ma_window": 50, "stop_loss_pct": 10}, False, "10週線 (≈50日線)", True),
        # 短期の戦略は移動平均のルールが無く、損切りラインだけ。
        ({"ma_kind": None, "ma_window": None, "stop_loss_pct": 7}, False, None, True),
        # 空売りは損切りの基準が上側になるので線を出さない。
        ({"ma_kind": "week", "ma_window": 30, "stop_loss_pct": 20}, True, "30週線", False),
        # 未分類 (ルールなし) は何も足さない。
        (None, False, None, False),
    ])
    def test_defense_lines(self, monkeypatch, rule, is_short, ma_label, has_stop):
        """戦略の出口ルールから移動平均線と損切りラインを重ねる (issue #492)。"""
        closes = {date(2025, 6, 2) + _dt.timedelta(weeks=i): (1000.0 + i, 10000.0) for i in range(52)}
        monkeypatch.setattr(helpers, "load_weekly_closes", lambda code_s: closes)
        buy, sell = ("sell", "buy") if is_short else ("buy", "sell")
        ep = self._ep(is_short=is_short, fills=[
            {"trade_date": d, "side": s, "qty": q, "price": p, "broker": "楽天"}
            for d, s, q, p in [("2026-03-04", buy, 100, 1000), ("2026-03-18", buy, 100, 1200),
                               ("2026-04-15", sell, 200, 1100)]])
        svg = helpers.build_episode_chart(ep, exit_rule=rule)
        assert ("ep-ma-line" in svg) == bool(ma_label)
        assert ma_label is None or ma_label in svg
        assert ("ep-stop-line" in svg) == has_stop
        if has_stop:
            # 買い増しで平均取得単価が 1000 → 1100 に上がり、損切り価格も階段状に上がる
            pct = rule["stop_loss_pct"]
            assert [round(v) for _, v in helpers._episode_stop_steps(ep, rule)] == [
                round(1000 * (1 - pct / 100)), round(1100 * (1 - pct / 100))]
            # 買い下がりでは、ナンピンを許す戦略だけ線が下がる (保有銘柄一覧の防衛線と同じ)
            ep["fills"][1]["price"] = 800
            for allow, n_steps in ((False, 1), (True, 2)):
                assert len(helpers._episode_stop_steps(ep, dict(rule, allow_dca_lower=allow))) == n_steps

    @pytest.mark.parametrize("fills,is_short,carry_over,n_poly,n_circle,note", [
        # 同一日の複数約定は1マーカーに畳み、株数を合算する (285A 相当)。
        ([("2026-03-04", "buy", 50, 1000), ("2026-03-04", "buy", 50, 1000),
          ("2026-04-15", "sell", 100, 1200)], False, False, 2, 0, False),
        # 週足終値から 1.5 倍以上外れる約定は打たず注記する (分割・併合の未換算)。
        ([("2026-03-04", "buy", 100, 3000), ("2026-04-15", "sell", 100, 1200)],
         False, False, 1, 0, True),
        # 建て fill が無い決済 (carry_over) は OUT のみで IN を打たない。
        ([("2026-03-04", "buy", 100, 1000), ("2026-04-15", "sell", 100, 1200)],
         False, True, 1, 0, False),
        # 途中の買増・部分売りも三角で描く (円は使わない)。買2 + 売2 で4つ。
        ([("2026-03-04", "buy", 100, 1000), ("2026-03-18", "buy", 100, 1000),
          ("2026-04-01", "sell", 50, 1100), ("2026-04-15", "sell", 150, 1200)],
         False, False, 4, 0, False),
        # 週足の最新週 (05-18) より後の約定は打てないので、件数を注記する。
        ([("2026-03-04", "buy", 100, 1000), ("2026-05-27", "sell", 100, 1200)],
         False, False, 1, 0, True),
    ])
    def test_markers(self, monkeypatch, fills, is_short, carry_over, n_poly, n_circle, note):
        closes = {date(2026, 2, 2) + _dt.timedelta(weeks=i): (1000.0, 10000.0) for i in range(16)}
        monkeypatch.setattr(helpers, "load_weekly_closes", lambda code_s: closes)
        ep = self._ep(is_short=is_short, carry_over=carry_over, fills=[
            {"trade_date": d, "side": s, "qty": q, "price": p, "broker": "楽天"}
            for d, s, q, p in fills])
        svg = helpers.build_episode_chart(ep)
        assert svg.count("<polygon") == n_poly
        assert svg.count("<circle") == n_circle
        assert ("ep-chart-note" in svg) is note
        # 出来高バーは窓に入った週足の本数だけ出る (窓は 03-04 の4週前〜05-13)。
        assert svg.count("出来高") == 15

    def test_lot_link_lines_drawn_between_markers(self, monkeypatch):
        """往復行ごとに建て→決済の点線を1本ずつ引き、明細行と同じ data-lot を持たせる。"""
        closes = {date(2026, 2, 2) + _dt.timedelta(weeks=i): (1000.0, 10000.0) for i in range(16)}
        monkeypatch.setattr(helpers, "load_weekly_closes", lambda code_s: closes)
        ep = self._ep(fills=[
            {"trade_date": d, "side": s, "qty": q, "price": 1000, "broker": "楽天"}
            for d, s, q in [("2026-03-04", "buy", 100), ("2026-03-18", "buy", 100),
                            ("2026-04-01", "sell", 150), ("2026-04-15", "sell", 50)]])
        svg = helpers.build_episode_chart(ep)
        assert svg.count('class="ep-lot-link"') == 3
        assert 'data-lot="2026-03-18|2026-04-15"' in svg

    @pytest.mark.parametrize("is_short", [False, True])
    def test_marker_direction_follows_side(self, monkeypatch, is_short):
        """買いは▲青・売りは▼赤。空売りでも向きを反転しない (売って建てるので▼始まり)。"""
        closes = {date(2026, 2, 2) + _dt.timedelta(weeks=i): (1000.0, 10000.0) for i in range(16)}
        monkeypatch.setattr(helpers, "load_weekly_closes", lambda code_s: closes)
        ep = self._ep(is_short=is_short, fills=[
            {"trade_date": "2026-03-04", "side": "sell" if is_short else "buy",
             "qty": 100, "price": 1000, "broker": "楽天"},
            {"trade_date": "2026-04-15", "side": "buy" if is_short else "sell",
             "qty": 100, "price": 1200, "broker": "楽天"},
        ])
        svg = helpers.build_episode_chart(ep)
        # 買い1つ (青) と売り1つ (赤) が必ず1つずつ出る。
        assert svg.count('fill="#3d7fb5"') == 1
        assert svg.count('fill="#c25b5b"') == 1

    def test_single_code_rebuild_matches_full(self, tmp_path):
        """build_episode_for_key の軽量経路が全件版と同じエピソードを返す。

        build_fill_episodes() の銘柄ループを _episodes_for_code() へ切り出したため、
        切り出しで挙動が変わっていないことを押さえる。
        """
        import portfolio_shelve as ps

        db = str(tmp_path / "chart_db")
        for i, (d, side, qty, price) in enumerate([
            ("2026-03-04", "buy", 100, 1000), ("2026-03-18", "buy", 100, 1100),
            ("2026-04-15", "sell", 200, 1200),
        ], start=1):
            fill = ps.create_fill("9999", trade_date=d, side=side, qty=qty, price=float(price),
                                  amount=qty * price, trade_kind="現物", dedup_key="k%d" % i)
            ps.append_fill(fill, db_path=db)

        full = trade_episodes.build_fill_episodes(db_path=db)
        assert len(full) == 1
        one = trade_episodes.build_episode_for_key(full[0]["episode_key"], db_path=db)
        assert one is not None
        assert (one["open_date"], one["close_date"], len(one["fills"])) == (
            full[0]["open_date"], full[0]["close_date"], len(full[0]["fills"]))


# ---- チャート一覧の自前の週足 (issue #585) ----

def _weekly_chart_fixture(monkeypatch, splits):
    """12週の週足 (9/7〜11/23 の月曜) と、分割 (9/28 の週に 1→3) をまたぐ信用残を差し込む。"""
    import credit_history
    import price
    from datetime import timedelta
    from webapp import weekly_chart

    mondays = [date(2026, 9, 7) + timedelta(weeks=i) for i in range(12)]
    bars = [{"date": d, "o": 100.0, "h": 110.0, "l": 90.0, "c": 100.0 + i, "v": 1000.0}
            for i, d in enumerate(mondays)]
    monkeypatch.setattr(weekly_chart, "_read_weekly_bars", lambda c: bars)
    # 9/25 の日足は配当調整で kabutan (101) より低い。評価損益率は kabutan を使う
    monkeypatch.setattr(weekly_chart, "read_daily_bars", lambda c: {
        date(2026, 9, 25): {"o": 99.0, "h": 99.0, "l": 99.0, "c": 99.0, "v": 1000.0},
        date(2026, 11, 30): {"o": 112.0, "h": 118.0, "l": 111.0, "c": 115.0, "v": 1500.0},
        date(2026, 12, 1): {"o": 115.0, "h": 122.0, "l": 114.0, "c": 120.0, "v": 2000.0},
    })
    monkeypatch.setattr(price, "load_weekly_splits", lambda c: splits)
    monkeypatch.setattr(helpers, "_episode_kessan_events", lambda *a: [])
    daily_cols = ["date", "close", "change_pct", "sell_shares", "sell_amount",
                  "buy_shares", "buy_amount", "ratio"]
    kabutan = {
        "fetched": "2026-11-28",
        # 9/25 は分割前の株数 (100)、10/2 は分割後 (330)。終値は kabutan の値 (分割調整済み)
        "daily": {"columns": daily_cols, "rows": [
            ["2026-10-02", 102.0, 0, 10, 1000, 330, 33000, 33],
            ["2026-09-25", 101.0, 0, 5, 500, 100, 30000, 20],
        ]},
        "weekly": {"columns": ["date", "close", "change_pct", "vwap", "volume",
                               "sell_shares", "buy_shares", "ratio"],
                   "rows": [["2026-09-11", 100.0, 0, 0, 0, 4, 90, 22]]},
    }
    monkeypatch.setattr(credit_history, "load_kabutan", lambda c: kabutan)
    monkeypatch.setattr(credit_history, "load_jpx_daily", lambda c: {
        "2026-11-12": [400, 40000, 10, 1000],   # 木曜 (金曜の値が無い週) → 同じ日の終値が無い
        "2026-11-27": [420, 42000, 10, 1000],   # 金曜 → 週足の終値を当てる
        "2026-12-01": [430, 43000, 10, 1000],   # 確定週より後 → 週の途中の最新値
    })
    return weekly_chart


def test_weekly_chart_data(monkeypatch):
    """分割前の株数は換算し、評価損益率は同じ日の終値でだけ出し、週の途中の最新値は分ける"""
    weekly_chart = _weekly_chart_fixture(monkeypatch, [("2026-09-28", 3.0)])
    data = weekly_chart.build_weekly_chart_data("9999")
    by = {w["date"]: w for w in data["weeks"]}
    assert by["2026-09-07"]["buy"] == 270 and by["2026-09-07"]["avg_cost"] is None  # 週次は株数だけ
    assert by["2026-09-21"]["buy"] == 300 and by["2026-09-21"]["avg_cost"] == 100     # 9/25 ×3
    assert by["2026-09-21"]["eval_rate"] == pytest.approx(300 * 101 / 30000 - 1)
    assert by["2026-09-28"]["buy"] == 330                                             # 分割週は換算しない
    assert by["2026-11-09"]["avg_cost"] == 100 and by["2026-11-09"]["eval_rate"] is None
    assert by["2026-11-23"]["eval_rate"] == pytest.approx(420 * 111 / 42000 - 1)      # 金曜に週足の終値
    assert by["2026-11-23"]["ma10"] == pytest.approx(sum(100 + i for i in range(2, 12)) / 10)
    assert by["2026-11-16"]["ma30"] is None
    current = by["2026-11-30"]
    assert current["through"] == "2026-12-01"
    assert [current[k] for k in ("o", "h", "l", "c", "v")] == [112.0, 122.0, 111.0, 120.0, 3500.0]
    assert current["ma10"] == pytest.approx((sum(range(103, 112)) + 120) / 10)
    assert current["rs"] is None and not current["rs_high"]
    assert data["latest"] == {"credit_date": "2026-12-01",
                              "buy": 430, "sell": 10, "ratio": 43.0,
                              "eval_rate": pytest.approx(430 * 120 / 43000 - 1)}
    assert data["splits_known"] is True
    # 分割が分からない (古いキャッシュ) ときは換算せず、そう知らせる
    data = _weekly_chart_fixture(monkeypatch, None).build_weekly_chart_data("9999")
    assert data["splits_known"] is False
    assert {w["date"]: w for w in data["weeks"]}["2026-09-21"]["buy"] == 100


def test_weekly_chart_html(monkeypatch):
    """ローソク足・移動平均・平均建値を描き、ホバー用の JSON は読める。データが無ければ短い文"""
    import json
    import re
    weekly_chart = _weekly_chart_fixture(monkeypatch, [("2026-09-28", 3.0)])
    data = weekly_chart.build_weekly_chart_data("9999")
    data["recovery"] = {"date": "2026-11-30", "ma_value": 3292.425, "close": 3320, "ma_label": "週足40MA"}
    data["stage_llm"] = {"week": "2026-11-23", "stage": "2S"}
    out = weekly_chart.render_weekly_chart_html(data)
    assert 'class="wk-recovery-line"' in out
    assert "11/30 MA回復の基準 3,292円（週足40MA）（当日終値 3,320円）" in out
    assert "LLM 2S（11/27終了週の判定）" in out
    svg = out[out.index("<svg"):out.index("</svg>")]
    assert svg.count('stroke-width="0.8"/>') == 13            # 日足から補った分を含むローソク足のひげ
    assert svg.count('stroke="#e90"') == 1                    # 10週線 (30・40週は本数不足で描かない)
    assert 'stroke-dasharray="4,3"' in svg                    # 平均建値の破線
    payload = json.loads(re.search(r'class="wk-data">(.*)</script>', out).group(1))
    assert len(payload["weeks"]) == 13 and payload["splits_known"] is True
    assert "週足のデータがありません" in weekly_chart.render_weekly_chart_html(None)


# ---- 週足の RSライン と信用の段の見出し (issue #624) ----

@pytest.mark.parametrize("with_topix, credit_weeks, label", [
    (True, None, "信用残の記録なし"),
    (False, [58, 59], "信用残 11/20〜"),   # 途中から始まる銘柄は始まりの週末を出す
])
def test_weekly_chart_rs_line(monkeypatch, with_topix, credit_weeks, label):
    """RSライン は同じ週の TOPIX連動ETF で割り、52週新高値の週にだけ青い点。ETF が無ければ描かない"""
    import credit_history
    import price
    from datetime import timedelta
    from webapp import weekly_chart

    mondays = [date(2025, 10, 6) + timedelta(weeks=i) for i in range(60)]
    # 52週目までは 100〜104 を繰り返し、57週目だけ 110 (それまでの最大を超える)
    closes = [100.0 + i % 5 if i < 52 else (110.0 if i == 57 else 100.0) for i in range(60)]
    bars = [{"date": d, "o": c, "h": c, "l": c, "c": c, "v": 1.0} for d, c in zip(mondays, closes)]
    topix = [{"date": d, "o": 50.0, "h": 50.0, "l": 50.0, "c": 50.0, "v": 1.0} for d in mondays]
    monkeypatch.setattr(weekly_chart, "_read_weekly_bars",
                        lambda c: (topix if with_topix else []) if c == price.TOPIX_WEEKLY_CODE else bars)
    monkeypatch.setattr(weekly_chart, "read_daily_bars", lambda c: {})
    monkeypatch.setattr(price, "load_weekly_splits", lambda c: [])
    monkeypatch.setattr(helpers, "_episode_kessan_events", lambda *a: [])
    rows = [{"date": (mondays[i] + timedelta(days=4)).isoformat(), "buy_shares": 100, "sell_shares": 10,
             "ratio": 10.0, "avg_cost": None, "eval_rate": None} for i in (credit_weeks or [])]
    monkeypatch.setattr(credit_history, "chart_rows", lambda *a: rows)

    data = weekly_chart.build_weekly_chart_data("9999")
    weeks = data["weeks"]
    if with_topix:
        assert weeks[57]["rs"] == pytest.approx(110.0 / 50.0)
        assert [i for i, w in enumerate(weeks) if w["rs_high"]] == [57]
    else:
        assert all(w["rs"] is None and not w["rs_high"] for w in weeks)
    out = weekly_chart.render_weekly_chart_html(data)
    assert ('class="wk-rs"' in out) is with_topix
    assert out.count('r="3"') == (1 if with_topix else 0)
    assert ">%s</text>" % label in out


def test_full_chart_without_rs_line():
    """銘柄詳細の右上は RSライン を外し、RSスコアとその tooltip だけ残す (issue #624)"""
    from datetime import timedelta
    base = date(2026, 5, 15)
    price_log = [(base - timedelta(weeks=i), 100.0 + i) for i in range(21)]
    rs_line = [(base - timedelta(weeks=i), 1.5 - i * 0.01) for i in range(21)]
    rank_log = [(base - timedelta(weeks=i), 70.0 - i) for i in range(5)]
    svg, tooltip = helpers.build_price_rs_chart_full(
        price_log, rs_line, has_blue_dot=True, rs_rank_log=rank_log, show_rs_line=False)
    assert "RSライン" not in svg and "RSライン" not in tooltip
    assert "RSスコア（右軸）" in svg and tooltip == "RSスコア（0〜100）: 70"
    assert 'r="4.0"' not in svg and 'r="4"' not in svg  # Blue Dot も出さない
