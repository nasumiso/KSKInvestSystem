"""stage_llm.py のテスト (issue #580)。claude -p は起動しない"""
from datetime import date, timedelta

import pytest

import portfolio_shelve as ps
import stage_llm
import stock_ratings


@pytest.mark.parametrize("text, expected", [
    ("下落が続く。\n30週線を割った。\nSTAGE: 3S~4S", ("3S~4S", "下落が続く。\n30週線を割った。")),
    ("根拠\n`STAGE: 1Sor3S`", ("1Sor3S", "根拠")),
    ("根拠\nSTAGE: 5S", None),        # 選択肢に無い
    ("根拠だけで答えが無い", None),
])
def test_parse_stage(text, expected):
    parsed = stage_llm.parse_stage(text)
    assert (parsed and (parsed["stage"], parsed["rationale"])) == (expected or None)


@pytest.mark.parametrize("memo, llm_stage, expected_stage, expected_source, expected_expired", [
    # LLM 主軸: 旧手入力 (anchor なし) は LLM が優先される
    ({"stage": "2S(3B)"}, "4S", "4S", "llm", False),
    # 人が明示上書き (anchor が今の LLM と一致) → 人の上書きが有効
    ({"stage": "1Sor3S", "stage_override_llm": "2S"}, "2S", "1Sor3S", "override", False),
    # ベース番号のみ補足 (ステージ番号集合は LLM と同じ) → source は llm
    ({"stage": "2S(2B)", "stage_override_llm": "2S"}, "2S", "2S(2B)", "llm", False),
    # LLM が別ステージへ動いたら上書きは自動失効
    ({"stage": "1Sor3S", "stage_override_llm": "2S"}, "3S", "3S", "llm", True),
    # LLM 未取得なら従来の手入力へフォールバック
    ({"stage": "2S(1B)"}, None, "2S(1B)", "human", False),
    ({}, None, "", "", False),
])
def test_resolve_stage(memo, llm_stage, expected_stage, expected_source, expected_expired):
    llm = {"stage": llm_stage, "week": "2026-11-30", "rationale": "根拠"} if llm_stage else None
    res = stage_llm.resolve_stage(memo, llm)
    assert (res["stage"], res["source"], res["override_expired"]) == (
        expected_stage, expected_source, expected_expired
    )


def test_resolve_stage_expired_override_does_not_resurrect():
    """4S→3S→4S と一度失効した上書きは、LLM が元の 4S に戻っても復活しない"""
    memo = {"stage": "2S", "stage_override_llm": "4S@2026-11-16"}
    entries = [
        {"week": "2026-11-16", "run_date": "2026-11-20", "stage": "4S"},
        {"week": "2026-11-23", "run_date": "2026-11-27", "stage": "3S"},
        {"week": "2026-11-30", "run_date": "2026-12-04", "stage": "4S"},
    ]
    info = stage_llm.build_stage_info(memo, entries)
    assert (info["stage"], info["source"], info["override_expired"], info["caution_for_buy"]) == (
        "4S", "llm", True, True
    )


def _hist(stages, gaps=(1, 1)):
    d = date(2026, 11, 2)
    out = []
    for i, st in enumerate(stages):
        if i > 0:
            d = d + timedelta(weeks=gaps[i - 1])
        out.append({"week": d.isoformat(), "run_date": (d + timedelta(days=4)).isoformat(), "stage": st})
    return out


@pytest.mark.parametrize("status, stages, gaps, expected_kind", [
    ("1保", ("2S", "3S", "3S"), (1, 1), "deteriorated"),          # 2週連続で悪化確定
    ("1保", ("2S~3S", "3S~4S", "4S"), (1, 1), "deteriorated"),    # 2S 系から 3S/4S 側へ 2 週連続
    ("1保", ("2S", "3S", "3S"), (1, 2), "deteriorated"),          # 年末年始/GW の 1 週休場 (14日) は許容
    ("1保", ("2S", "3S", "3S"), (1, 3), None),                    # 2 週以上の欠測 (11/9→11/30) は連続扱いしない
    ("1保", ("2S~3S", "4S", "2S~3S"), (1, 1), None),              # 単発揺れ (6501 型) は無視
    ("1保", ("4S", "4S", "4S"), (1, 1), None),                    # 既に悪化継続中は二重通知しない
    ("2準", ("1S", "1S~2S", "2S"), (1, 1), "improved"),           # 非保有: 2週連続で好転確定
    ("2準", ("1S", "2S", "1S"), (1, 1), None),                    # 非保有: 単発揺れは無視
    ("2準", ("1S~2S", "2S", "2S"), (1, 1), None),                 # 非保有: 既に好転済みは二重通知しない
])
def test_detect_stage_shift(status, stages, gaps, expected_kind):
    shift = stage_llm.detect_stage_shift(_hist(stages, gaps), status)
    assert (shift["kind"] if shift else None) == expected_kind


def _rows(n, monday=date(2026, 11, 2)):
    """週足キャッシュの行 (新しい週が先頭)"""
    rows = []
    for i in range(n):
        d = monday - timedelta(weeks=i)
        rows.append((f"{d.year}年{d.month}月{d.day}日", "100", "110", "90", "105", "0", "0", "1,000"))
    return rows


@pytest.mark.parametrize("weeks, saved_week, force, expected", [
    (60, None, False, True),           # 初回
    (60, "2026-10-26", False, True),   # 新しい週が確定した
    (60, "2026-11-02", False, False),  # 同じ週は読み直さない (同じ日に2回走っても)
    (60, "2026-11-02", True, True),    # 銘柄を指定したら読み直す
    (40, None, False, False),          # 週足が足りない
])
def test_select_targets(monkeypatch, weeks, saved_week, force, expected):
    monkeypatch.setattr(stage_llm, "_weekly_rows", lambda code_s: _rows(weeks))
    latest = {"1001": {"week": saved_week}} if saved_week else {}

    targets = stage_llm.select_targets([{"code_s": "1001"}], latest, force=force)

    assert bool(targets) is expected
    if targets:
        assert targets[0]["week"] == "2026-11-02"


def test_collect_target_records_unions_holdings_and_active_ratings(monkeypatch):
    """自動対象は 1保 ∪ 評価台帳の現役 (非 Archive) で重複なし"""
    all_pf = [
        {"code_s": "1001", "status": "1保", "memo": {"stage": "2S"}},
        {"code_s": "2001", "status": "2準", "memo": {"stage": "1S"}},
        {"code_s": "3001", "status": "3監", "memo": {}},
    ]
    monkeypatch.setattr(ps, "list_records", lambda status=None: [r for r in all_pf if not status or r["status"] == status])
    monkeypatch.setattr(stock_ratings, "list_ratings", lambda status=None: [
        {"code_s": "1001", "status": "Active"},  # 1保と重複
        {"code_s": "2001", "status": "Active"},  # 2準の台帳現役
        {"code_s": "4001", "status": "Watch"},   # ポートフォリオ未登録の台帳現役
    ])

    recs = stage_llm.collect_target_records()

    assert [r["code_s"] for r in recs] == ["1001", "2001", "4001"]
    assert recs[1]["memo"] == {"stage": "1S"}
    assert recs[2]["memo"] == {}
