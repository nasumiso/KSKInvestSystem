"""逆指値の取り込みと突き合わせのテスト (issue #626)。"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import stop_orders  # noqa: E402

HEADER = ["注文番号", "アルゴ注文番号", "繰越区分", "状況", "状況(逆指値)", "セット注文", "注文日時",
          "執行条件", "注文期限", "銘柄", "銘柄コード・市場", "取引", "売買", "口座", "注文方法",
          "アルゴ注文情報", "逆指値条件", "セット注文条件", "信用区分(弁済期限)",
          "注文数量[株/口]", "約定数量[株/口]"]


def _row(no, stop_status, code, condition, *, trade="信用返済", side="売埋", account="特定",
         qty="100", done="0", method="逆指値注文"):
    return [no, "", "繰越", "-", stop_status, "-", "12/01 10:00:00", "-", "-", "銘柄", f"{code} 東証(SOR)",
            trade, side, account, method, "-", condition, "-", "制度(6ヶ月)", qty, done]


COND = "市場価格が3,190円以下なら指値3,180円で執行(期間指定2027/01/14)"


@pytest.mark.parametrize("rows, expected", [
    # 待機中と無効 (繰越の控え) の2行 → 有効な1件
    ([_row("1", "待機中", "9984", COND), _row("1", "無効", "9984", COND)],
     [{"order_no": "1", "active": True, "trigger": 3190.0, "limit": 3180.0, "expiry": "2027-01-14",
       "remaining_qty": 100, "kind": "信用", "account_class": "課税"}]),
    # 無効だけ
    ([_row("2", "無効", "6134", COND)], [{"order_no": "2", "active": False}]),
    # 逆指値付通常注文は「受付」で有効
    ([_row("7", "受付", "6134", "市場価格が5,090円以下なら指値5,080円に訂正", method="通常注文")],
     [{"active": True, "trigger": 5090.0}]),
    # 成行・NISA の現物売り・一部約定
    ([_row("3", "待機中", "6890", "市場価格が5,000円以下なら成行で執行(期間指定2026/12/28)",
           trade="現物", side="売付", account="NISA成長投資枠", qty="200", done="50")],
     [{"limit": None, "kind": "現物", "account_class": "NISA", "remaining_qty": 150}]),
    # 条件に日付が無ければ注文期限の列から
    ([_row("6", "待機中", "1234", "市場価格が900円以下なら成行で執行")[:8] + ["2026/12/04"]
      + _row("6", "待機中", "1234", "市場価格が900円以下なら成行で執行")[9:]],
     [{"expiry": "2026-12-04"}]),
    # 逆指値でない注文・買いの逆指値は拾わない
    ([_row("4", "-", "6264", "-", method="通常注文"),
      _row("5", "待機中", "6264", COND, trade="信用新規", side="買建")], []),
])
def test_注文照会の逆指値を注文番号ごとにまとめる(rows, expected):
    orders = stop_orders.parse_rakuten_orders([HEADER] + rows)["orders"]
    assert len(orders) == len(expected)
    for got, want in zip(orders, expected):
        assert {k: got[k] for k in want} == want


def test_発動値の読めない条件は落とさず残す():
    parsed = stop_orders.parse_rakuten_orders([HEADER, _row("9", "待機中", "1234", "トレーリング 5%")])
    assert parsed["orders"] == [] and parsed["unparsed"][0]["order_no"] == "9"


TRADE_IDEAS = [{"name": "中期", "exit_rule": {"stop_loss_pct": 10}},
               {"name": "夢枠", "exit_rule": {"stop_loss_pct": None, "ma_kind": None}}]


def _order(code, qty, *, active=True, kind="信用", account_class="課税", trigger=900.0, expiry="2027-01-31"):
    return {"order_no": code + str(qty), "code_s": code, "broker": "楽天", "account_class": account_class,
            "kind": kind, "trigger": trigger, "limit": None, "expiry": expiry,
            "remaining_qty": qty, "active": active}


def test_玉ごとの判定とカバー率():
    holdings = [
        {"code_s": "1001", "broker": "楽天", "account": "特定", "kind": "信用", "qty": 100, "price": 1000.0},
        {"code_s": "1002", "broker": "楽天", "account": "特定", "kind": "信用", "qty": 200, "price": 1000.0},
        {"code_s": "1003", "broker": "楽天", "account": "特定", "kind": "信用", "qty": 100, "price": 1000.0},
        {"code_s": "1004", "broker": "楽天", "account": "特定", "kind": "信用", "qty": 100, "price": 1000.0},
        {"code_s": "1010", "broker": "楽天", "account": "特定", "kind": "信用", "qty": 100, "price": 1000.0},
        {"code_s": "1005", "broker": "SBI", "account": "特定", "kind": "信用", "qty": 100, "price": 1000.0},
        # NISA の現物に課税口座の注文は当たらない
        {"code_s": "1006", "broker": "楽天", "account": "NISA成長投資枠", "kind": "現物", "qty": 100, "price": 1000.0},
        # 損切り幅の無い戦略の現物は対象外、戦略の無い現物は別に数える
        {"code_s": "1007", "broker": "楽天", "account": "特定口座", "kind": "現物", "qty": 100, "price": 1000.0},
        {"code_s": "1008", "broker": "楽天", "account": "特定口座", "kind": "現物", "qty": 100, "price": 1000.0},
        {"code_s": "1009", "broker": "楽天", "account": "特定", "kind": "信用売建", "qty": 100, "price": 1000.0},
    ]
    strategies = {("1006", "現物"): "中期", ("1007", "現物"): "夢枠"}
    snapshot = {"fetched_at": "2026-11-30T17:00:00", "orders": [
        _order("1001", 100, expiry="2026-12-05"),
        _order("1002", 100),
        _order("1003", 100, active=False),
        _order("1004", 100, expiry="2026-11-30"),  # 取り込んだ後に期限が切れた
        _order("1010", 100, expiry=None),  # 期限が分からない注文は取得した日 (11/30) だけ有効
        _order("1006", 100, kind="現物"),
        _order("1005", 100),  # 楽天の注文では SBI の建玉を守れない
    ]}
    r = stop_orders.build_coverage(holdings, strategies, TRADE_IDEAS, snapshot,
                                   {("1001", "信用"): {"stop_loss_line": 950.0},
                                    # 入れる値: 現在値 1000 より下で一番高い線 (MA 980.3 → 呼値で 981)
                                    ("1004", "信用"): {"stop_loss_line": 900.0, "ma_value": 980.3, "ma_label": "週足40MA"},
                                    # どの線も現在値以上 → もう線を割っている
                                    ("1010", "信用"): {"stop_loss_line": 1050.0},
                                    # 保有 CSV の現在値 (1000) が古く、銘柄 DB の終値 (900) は線 (950) を割っている
                                    ("1003", "信用"): {"stop_loss_line": 950.0, "close": 900.0}},
                                   "2026-12-01")
    status = {(i["code_s"], i["broker"]): i["status"] for i in r["items"]}
    assert status == {("1001", "楽天"): "covered", ("1002", "楽天"): "short",
                      ("1003", "楽天"): "inactive_only", ("1004", "楽天"): "inactive_only",
                      ("1005", "SBI"): "unconfirmed", ("1010", "楽天"): "inactive_only", ("1006", "楽天"): "missing"}
    assert [x["code_s"] for x in r["excluded"]] == ["1007"]
    assert [x["code_s"] for x in r["strategy_unknown"]] == ["1008"]
    # 対象 80万のうち守られているのは 1001 の10万 + 1002 の半分の10万。未確認の10万も分母に入る
    assert r["coverage_pct"] == pytest.approx(20 / 80 * 100)
    assert r["unconfirmed_pct"] == pytest.approx(10 / 80 * 100)
    assert r["expiring"] == 1
    by_code = {i["code_s"]: i for i in r["items"]}
    assert (by_code["1004"]["suggested_trigger"], by_code["1004"]["suggested_from"]) == (981, "週足40MA")
    assert by_code["1010"]["line_broken"] and by_code["1010"]["suggested_trigger"] is None
    assert by_code["1003"]["line_broken"]
    assert by_code["1002"]["need_qty"] == 100
    assert r["items"][0]["trigger_vs_line_pct"] == pytest.approx((900 / 950 - 1) * 100)
    assert sorted((o["code_s"], o["account_class"]) for o in r["orphans"]) == [("1005", "課税"), ("1006", "課税")]


def test_未取込の保有CSVがあるソースはCSVの内訳で差し替える():
    # DB は現引の前 (信用100 + 現物100)。落としたばかりの楽天信用 CSV は信用200
    positions = [
        {"code_s": "1001", "broker": "楽天", "account": "特定", "kind": "信用", "qty": 100},
        {"code_s": "1001", "broker": "楽天", "account": "特定", "kind": "現物", "qty": 100},
        {"code_s": "1002", "broker": "楽天", "account": "特定", "kind": "信用売建", "qty": 100},
        {"code_s": "1003", "broker": "SBI", "account": "特定", "kind": "信用", "qty": 300},
    ]
    fresh = {("楽天", "信用"): [{"code_s": "1001", "account": "特定", "kind": "信用", "qty": 200}]}
    got = sorted((h["code_s"], h["broker"], h["kind"], h["qty"])
                 for h in stop_orders.overlay_holdings(positions, fresh))
    assert got == [("1001", "楽天", "信用", 200), ("1001", "楽天", "現物", 100), ("1003", "SBI", "信用", 300)]


def test_同じ注文のスナップショットで突き合わせ直しても履歴は1行(tmp_path):
    path = str(tmp_path / "history.jsonl")
    base = {"date": "2026-12-01", "coverage_pct": 50.0, "unconfirmed_pct": 0.0, "expiring": 0, "items": [],
            "counts": {s: 0 for s in stop_orders.STATUSES}}
    stop_orders.append_history({**base, "fetched_at": "2026-12-01T10:00:00"}, path)
    stop_orders.append_history({**base, "fetched_at": "2026-12-01T10:00:00", "coverage_pct": 80.0}, path)
    stop_orders.append_history({**base, "fetched_at": "2026-12-02T10:00:00"}, path)
    with open(path, encoding="utf-8") as f:
        rows = [json.loads(ln) for ln in f]
    assert [(r["fetched_at"], r["coverage_pct"]) for r in rows] == [
        ("2026-12-01T10:00:00", 80.0), ("2026-12-02T10:00:00", 50.0)]
