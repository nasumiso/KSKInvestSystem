"""credit_history (銘柄ごとの信用残の推移、issue #612) のテスト。"""

import json
import os

import pytest

import credit_history
import ks_util

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def _fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return f.read()


@pytest.mark.parametrize("fname, n_rows, first, last", [
    # 日次: 現在値の行 (26/11/27、同じ8列の別の表) は拾わない。金額まで読める
    ("kabutan_margin_day_285A.html", 30,
     ["2026-11-26", 7762, 12.57, 3486300, 27971420410, 49162900, 660095342593, 14.1],
     ["2026-10-14", 14690, -3.23, 1400800, 21386564904, 49686400, 964443536025, 35.47]),
    # 週次: 信用取引が始まる前の週は「－」で None
    ("kabutan_margin_wek_285A.html", 29,
     ["2026-11-20", 7307, -19.62, 7998, 746809800, 1758000, 51247700, 29.15],
     ["2026-05-08", 14829, 22.19, 14690, 128041580, None, None, None]),
    ("<html><body>表の無いページ</body></html>", 0, None, None),
])
def test_parse_margin_table(fname, n_rows, first, last):
    html = _fixture(fname) if fname.endswith(".html") else fname
    rows = credit_history.parse_margin_table(html)
    assert len(rows) == n_rows
    if rows:
        assert rows[0] == first
        assert rows[-1] == last


def test_weekly_rows():
    """分割の換算、JPX の優先、日次の無い週は週次、評価損益率、週の途中の最新値。"""
    kabutan = {
        "daily": {"columns": credit_history.DAILY_COLUMNS, "rows": [
            # 分割 (9/29、1→3) の前の行は株数が 1/3。金額はそのまま
            ["2026-09-25", 18593, 0, 836400, None, 13930000, 853045340000, 16.65],
            ["2026-09-28", 17779, 0, 750000, None, 14820000, 900300000000, 19.76],
            ["2026-09-29", 17880, 0, 1887000, None, 44642000, 903330000000, 23.66],
            ["2026-10-02", 19300, 0, 2575900, None, 41467700, 848722000000, 16.10],
            ["2026-10-07", 17900, 0, 1693000, None, 44673000, 906000000000, 26.39],
        ]},
        "weekly": {"columns": credit_history.WEEKLY_COLUMNS, "rows": [
            ["2026-09-18", 18189, 1.0, 17017, 433301233, 767800, 13486500, 17.57],
            ["2026-09-25", 18593, 2.22, 18550, 148703687, 836400, 13929900, 16.65],
        ]},
    }
    jpx = {"2026-10-02": [41000000, 840000000000, 2500000, None]}  # 同じ日は JPX を正本にする
    closes = {"2026-09-18": 18189.0, "2026-09-25": 18593.0, "2026-10-02": 19300.0, "2026-10-07": 17900.0}
    rows = credit_history.weekly_rows(kabutan, jpx, closes, [("2026-09-29", 3.0)])

    assert [r["date"] for r in rows] == ["2026-09-18", "2026-09-25", "2026-10-02", "2026-10-07"]
    w0918, w0925, w1002, w1007 = rows
    # 日次の無い週は週次 (株数だけ)。分割前なので ×3、金額が無いので評価損益率は空
    assert w0918["buy_shares"] == 13486500 * 3
    assert w0918["eval_rate"] is None and w0918["avg_cost"] is None
    # 週次と日次がある週は日次。分割前なので ×3
    assert w0925["buy_shares"] == 13930000 * 3
    assert w0925["avg_cost"] == pytest.approx(853045340000 / (13930000 * 3))
    assert w0925["eval_rate"] == pytest.approx(13930000 * 3 * 18593 / 853045340000 - 1)
    # 9/28 (分割前) と 9/29 (分割日の当日 = 分割後) の週は、最後の日の 10/2。JPX が kabutan より優先
    assert w1002["buy_shares"] == 41000000
    assert w1002["eval_rate"] == pytest.approx(41000000 * 19300 / 840000000000 - 1)
    assert w1002["buy_diff"] == 41000000 - 13930000 * 3
    assert w1002["ratio"] == pytest.approx(41000000 / 2500000)
    # 最新が週の途中 (水曜) でも、その日の行として出る
    assert w1007["buy_shares"] == 44673000


def test_backfill_writes_once_and_skips_failures(tmp_path, monkeypatch):
    """全ページ取れた銘柄だけを書く。ファイルがある銘柄は取りに行かない。"""
    monkeypatch.setattr(ks_util, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(credit_history, "FETCH_INTERVAL_SEC", 0)
    pages = {"day": _fixture("kabutan_margin_day_285A.html"), "wek": _fixture("kabutan_margin_wek_285A.html")}
    calls = []

    def fake_get(url):
        calls.append(url)
        if "code=9999" in url and "ashi=wek" in url:
            raise RuntimeError("週次の取得に失敗")
        ashi = "day" if "ashi=day" in url else "wek"
        return pages[ashi] if url.endswith("page=1") else "<html></html>"

    monkeypatch.setattr(credit_history, "_get", fake_get)
    assert credit_history.backfill(["285A", "9999"]) == 1
    saved = json.load(open(credit_history.kabutan_path("285A"), encoding="utf-8"))
    assert len(saved["daily"]["rows"]) == 30 and len(saved["weekly"]["rows"]) == 29
    assert not os.path.exists(credit_history.kabutan_path("9999"))  # 日次は取れても書かない

    calls.clear()
    assert credit_history.backfill(["285A"]) == 0
    assert calls == []
