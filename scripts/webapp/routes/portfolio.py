"""保有銘柄ダッシュボードルート (Phase 3b / issue #171, #175, #178, #186, #215)。

GET  /portfolio?status=hold&gyoutai_theme=半導体 : フィルタ (issue #215)
POST /portfolio/add                              : 3監 への新規追加 / 除外済みの復活
POST /portfolio/status                           : コード指定の保有ステータス変更
POST /portfolio/<code_s>/transition              : ステータス変更
POST /portfolio/bulk-exclude                     : 2準/3監 銘柄をユニバースから除外 (一括)
POST /portfolio/bulk-transition                  : ステータスを一括変更
POST /portfolio/<code_s>/memo                    : memo 部分更新 (issue #175)
POST /portfolio/csv-import/preview               : ポートフォリオCSV差分プレビュー (issue #397 Phase3)
POST /portfolio/csv-import/quick                 : ダウンロードフォルダ (MBA または ~/Downloads) から未取込CSVを自動発見してプレビュー
POST /portfolio/csv-import/bulk                  : 約定・注文照会 (逆指値)・保有をまとめて取り込み、保有の差分プレビューへ (issue #635)
POST /portfolio/csv-import/fetch                 : MBA の Playwright で証券会社の CSV を落としてから一括取り込み (issue #636)
POST /portfolio/stop-orders/import               : 注文照会 CSV を手で選んで逆指値を突き合わせる (issue #635)
POST /portfolio/csv-import/apply                 : ポートフォリオCSV反映

portfolio_shelve のレコードに stocks_shelve から指標を補完して表示する。

issue #215: ページング/ソートを廃止し、status は単一選択化、セクター select を追加。
セクター指定時は status 無視で全銘柄から該当するセクターだけを抽出する。
"""

import datetime
import os
from fnmatch import fnmatch
import re
import shutil
import uuid
from typing import List, Optional
from urllib.parse import urlencode

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for

from webapp.navigation import redirect_stock_detail

import import_portfolio_csv as csv_import
import margin_estimate as me
import portfolio_shelve as ps
import research_shelve
from ks_util import DATA_DIR, get_price_day, log_error
from webapp.helpers import (
    MONTHLY_TAG_DESCRIPTIONS,
    SIGNAL_DESCRIPTIONS,
    TAG_DESCRIPTIONS,
    THEME_SUMMARY_SORT_FIELDS,
    build_portfolio_theme_summary,
    build_sector_rotation_svg,
    compute_cell_styles,
    get_stock_data,
    list_portfolio_with_indicators,
    resolve_stock_name,
    stop_dialog_strategies,
    summarize_hold_positions,
)
from webapp.lessons import lessons_by_scene, load_lessons

portfolio_bp = Blueprint("portfolio", __name__)


STATUS_QUERY_TO_VALUE = {
    "hold": "1保",
    "semi": "2準",
    "watch": "3監",
}
STATUS_VALUE_TO_QUERY = {v: k for k, v in STATUS_QUERY_TO_VALUE.items()}

# 内部キー (1保/2準/3監) → ユーザー可視ラベル (保有/準保有/監視)。
# DB 内部表記は数字付きのまま、UI 表示時はこのマップで日本語ラベルに置換する。
STATUS_VALUE_TO_LABEL = {
    "1保": "保有",
    "2準": "準保有",
    "3監": "監視",
}

# フィルタ表示順 (左から右): (query, status_value, label)
# issue #215: select の option 順序を規定する。
STATUS_CHOICES = [
    ("hold", "1保", STATUS_VALUE_TO_LABEL["1保"]),
    ("semi", "2準", STATUS_VALUE_TO_LABEL["2準"]),
    ("watch", "3監", STATUS_VALUE_TO_LABEL["3監"]),
]
DEFAULT_STATUS_QUERY = STATUS_CHOICES[0][0]  # "hold" — 書き込み POST 後フォールバック先
PORTFOLIO_SORT_KEYS = {
    "position", "rank", "gyoutai", "rating", "rs",
    "rs_change_1d", "rs_change_5d", "rs_change_20d", "stage",
}
DEFAULT_SORT_KEY = "position"
DEFAULT_SORT_KEY_BY_STATUS = {
    "2準": "rank",
    "3監": "rank",
}
_STAGE_SINGLE_RE = re.compile(r"^(?P<s>[1-4]S)(?:\((?P<t>[1-9])(?P<unit>[TB])\))?$")
_STAGE_TRANSITION_RE = re.compile(r"^(?P<left>[1-4]S)(?:\((?P<t>[1-9])(?P<unit>[TB])\))?~(?P<right>[1-4]S)$")


def _default_sort_key_for_status(active_status: Optional[str]) -> str:
    """status ごとの portfolio 一覧デフォルト sort key を返す。"""
    return DEFAULT_SORT_KEY_BY_STATUS.get(active_status, DEFAULT_SORT_KEY)


def _parse_status_filter(args) -> Optional[str]:
    """request.args から status フィルタを内部値 (例: "1保") に変換する (issue #215)。

    `?status=` (key あり・値空) は「すべて」を明示選択した状態として None。
    `status` key 自体が無い (= 素の /portfolio) ときは保有 ("1保") をデフォルト。
    `?status=hold,semi` のようなカンマ区切り旧 URL は寛容処理し先頭値のみ採用する
    (issue #215 で複数選択は廃止)。不正値は None (= 全件表示) にフォールバック。
    """
    if "status" not in args:
        # 素の /portfolio: 保有銘柄に絞り込むのが運用上の主な使い方
        return "1保"
    raw = (args.get("status") or "").strip().lower()
    if not raw:
        return None
    # 旧 URL `?status=hold,semi` 互換: 先頭値だけ採用
    first = raw.split(",")[0].strip()
    return STATUS_QUERY_TO_VALUE.get(first)


def _parse_gyoutai_theme(args) -> Optional[str]:
    """request.args からセクターフィルタを取り出す (issue #215)。

    空文字・未指定は None を返す。値は前後空白除去のみで、後段で
    `gyoutai_themes` リストとの完全一致判定に使う。
    """
    raw = (args.get("gyoutai_theme") or "").strip()
    return raw or None


def _parse_sort_key(args, active_status: Optional[str] = None) -> str:
    """request.args から portfolio 一覧の sort key を取り出す (issue #274)。"""
    raw = (args.get("sort") or "").strip().lower()
    if raw in PORTFOLIO_SORT_KEYS:
        return raw
    return _default_sort_key_for_status(active_status)


def _build_query_string(
    status: Optional[str],
    gyoutai_theme: Optional[str],
    sort_key: Optional[str] = None,
    include_empty_status: bool = False,
) -> str:
    """フィルタ / ソートから URL クエリ文字列を組み立てる。

    include_empty_status=True のときだけ、status None を「すべて」の
    明示選択として `status=` にする。POST 後の素の /portfolio fallback と
    画面上の「すべて」選択維持を混同しないため、呼び出し側で明示する。
    """
    params = []
    if status and status in STATUS_VALUE_TO_QUERY:
        params.append(("status", STATUS_VALUE_TO_QUERY[status]))
    elif status is None and include_empty_status:
        params.append(("status", ""))
    if gyoutai_theme:
        params.append(("gyoutai_theme", gyoutai_theme))
    if sort_key:
        params.append((
            "sort",
            sort_key if sort_key in PORTFOLIO_SORT_KEYS else DEFAULT_SORT_KEY,
        ))
    return urlencode(params)


def _allowed_transitions_from(current: str) -> list[tuple[str, str]]:
    """現在のステータスから許可される遷移先を (label, value) で返す。

    label は UI 表示用 (例: 保有→準保有 は「準保有 (売却)」のように補注を入れる)。

    issue #269: 現在 1保 のときは「1保 (株数のみ変更)」を選択肢に含める。
    送信時 transition_status() は同一ステータスで no-op となり、qty だけ更新される。
    """
    pairs: list[tuple[str, str]] = []
    for st_from, st_to in ps.ALLOWED_TRANSITIONS:
        if st_from != current:
            continue
        label = STATUS_VALUE_TO_LABEL.get(st_to, st_to)
        if current == "1保" and st_to == "2準":
            label = f"{label} (売却)"
        pairs.append((label, st_to))
    # issue #269: 1保 のとき「保有のまま (株数のみ変更)」を先頭に追加
    if current == "1保":
        pairs.insert(0, ("保有のまま (株数のみ変更)", "1保"))
    else:
        pairs.sort(key=lambda x: x[1])
    return pairs


@portfolio_bp.route("/portfolio/margin-baseline", methods=["POST"])
def save_margin_baseline():
    """楽天・SBI の保証金率を、推定維持率の基準値として保存する (issue #527)。

    入力した保証金率の分母 (建玉合計) をその日の残高 CSV と終値で作るので、
    残高 CSV が今日のものでなかったり、株価が最新でなければ保存しない。
    """
    now = datetime.datetime.now(ps.JST)
    today = now.date().isoformat()
    import exposure_guide

    positions, closes, price_dates = exposure_guide.margin_inputs()
    sources = ps.list_position_sources()
    baselines = ps.list_margin_baselines()
    fills = ps.list_fills() if baselines else []
    saved, entered = [], False
    # 預り金 (保証金とは別) は SBI だけ。楽天は預り金も保証金に入るので常に 0 (#593)
    for broker, field, cash_field in (("楽天", "rate_rakuten", None),
                                      ("SBI", "rate_sbi", "cash_sbi")):
        raw = (request.form.get(field) or "").strip()
        raw_cash = (request.form.get(cash_field) or "").replace(",", "").strip() if cash_field else ""
        try:
            cash = float(raw_cash) if raw_cash else None
        except ValueError:
            cash = -1.0
        if cash is not None and cash < 0:
            entered = True
            flash(f"{broker}: 預り金は 0 以上の数値 (円) で入力してください", "error")
            continue
        old = baselines.get(broker)
        if not raw and cash is not None:
            # 預り金だけの更新。保証金率の基準値はそのままで、差を入出金などとして下落率から外す
            entered = True
            if old is None:
                flash(f"{broker}: 先に保証金率を入れてください", "error")
                continue
            prev_cash = old.get("outside_cash", 0.0)
            history = list(old.get("history") or [])
            history.append({"date": today, "equity_gap": round(cash - prev_cash), "cash_only": True})
            ps.set_margin_baseline({**old, "outside_cash": cash, "cash_date": today,
                                    "history": history[-me.HISTORY_LIMIT:]})
            saved.append(f"{broker} の預り金")
            continue
        if not raw:
            continue
        entered = True
        try:
            rate = float(raw)
        except ValueError:
            rate = 0.0
        if not 0 < rate <= 1000:
            flash(f"{broker}: 保証金率は 0 より大きい数値 (%) で入力してください", "error")
            continue
        snapshot, reason = me.build_snapshot(broker, positions, closes)
        if snapshot is None:
            flash(f"{broker}: {reason}", "error")
            continue
        codes = set(snapshot["margin"]) | set(snapshot["spot"])
        reason = me.check_baseline_inputs(
            broker, sources, [price_dates.get(c) for c in codes], now)
        if reason:
            flash(f"{broker}: {reason}", "error")
            continue
        # 預り金 (保証金とは別): 空欄なら前回の値を引き継ぐ。楽天は常に 0
        outside_cash = 0.0 if cash_field is None else (
            cash if cash is not None else (old or {}).get("outside_cash", 0.0))
        ps.set_margin_baseline(me.rebaseline(broker, old, rate, snapshot, today, fills, outside_cash))
        saved.append(broker)
    if saved:
        flash(f"{'・'.join(saved)} を保存しました", "success")
    elif not entered:
        flash("保証金率を入力してください", "error")
    return _redirect_with_return_query(default_status_query="hold")


@portfolio_bp.route("/portfolio/emotion", methods=["POST"])
def save_emotion_score():
    """感情スコア (−3〜+3) と任意の一言を保存する (issue #480)。"""
    try:
        score = int(request.form.get("score", ""))
        ps.add_emotion_score(score, request.form.get("note") or "")
    except ValueError:
        flash("感情スコアは −3〜+3 から選んでください", "error")
    else:
        flash(f"感情スコア {me.format_step(score)} を記録しました", "success")
    return _redirect_with_return_query(default_status_query="hold")


def _build_exposure_summary(margin_state: dict, *, hold_summary=None) -> tuple:
    """今週の目標の倍率と運用総額の適正エリアを組み立てる (issue #480 → #593)。

    (evaluation, note) を返す。適正エリアを出せない日 (推定維持率が出ない証券会社がある等) は
    evaluation=None にして、出せない理由を note に入れる。運用総額の表示は呼び出し側で続ける。
    取得失敗でページを落とさないよう例外は握る。
    """
    try:
        import exposure_guide
        import market_state

        from make_market_db import get_market_db

        market_db = get_market_db()
        evaluation = exposure_guide.build_evaluation(
            market_db, margin_state=margin_state, hold_summary=hold_summary)
    except Exception:  # noqa: BLE001
        return None, "目標の計算に失敗したため適正エリア非表示"
    evaluation["index_progress"] = _index_progress(market_db, evaluation)
    if evaluation["area_lower"] is None:
        missing = "、".join(f"{m['broker']}: {m['reason']}" for m in evaluation["missing"])
        return None, f"適正エリア非表示 ({missing or '推定維持率が出せません'})"
    evaluation["state_label"] = market_state.STATE_LABEL.get(evaluation["state"], "市場ステート不明")
    if evaluation["state"] is None:
        latest = max((d for d in evaluation["index_dates"].values() if d), default=None)
        evaluation["state_note"] = (f"指数データが古い (最新 {latest})。日次バッチで復旧"
                                    if latest else "市場ステートが取れません")
    evaluation.update(_target_labels(evaluation))
    # 信用評価損益率の日次推計 (#600)。参考に数字だけ出し、判定には使わない
    daily = exposure_guide.read_credit_daily_estimate()
    evaluation["credit_daily_rate"] = daily.get("est_rate") if daily else None
    evaluation["credit_daily_md"] = _md(daily.get("date")) if daily else ""
    evaluation.update(_exposure_bar_geometry(evaluation))
    if evaluation["position"] == "over":
        evaluation["reduce_candidates"] = _reduce_candidates()
    return evaluation, None


_INDEX_NAMES = {"topix": "TOPIX", "mothers": "グロース250", "nikkei225": "日経225"}
# FTD 後の経過日数を出す期間 (取引日)。DD の失効と同じ 25 日
_FTD_SHOW_DAYS = 25


def _index_progress(market_db: dict, evaluation: dict) -> list:
    """市場ステートの判定の途中経過 (有効DD数・ラリー Day・FTD後の日数) を指数ごとに返す。

    対象は保有額の加重に使った指数 (保有額の多い順)。ノーポジや対応する指数が無い日は
    TOPIX とグロース250。表示だけで、目標の計算には使わない。
    """
    import exposure_guide
    import market_state as mst

    weights: dict = {}
    for category, value in (evaluation.get("category_values") or {}).items():
        index_name = exposure_guide.CATEGORY_TO_INDEX.get(category)
        if value and value > 0 and index_name in evaluation["index_states"]:
            weights[index_name] = weights.get(index_name, 0) + value
    names = sorted(weights, key=lambda n: -weights[n]) or [
        n for n in exposure_guide.FALLBACK_INDEXES if n in evaluation["index_states"]]

    rows = []
    for name in names:
        entry = market_db.get(name) or {}
        state = entry.get("market_state")
        meta = entry.get("state_meta") or {}
        history = entry.get("daily_history") or []
        dd = len(meta.get("distribution_days_with_close") or [])
        if state == mst.MARKET_IN_CORRECTION:
            start = meta.get("rally_attempt_start_date")
            day = mst.calc_rally_day(start, history)
            # 開始日が daily_history (直近 21 日) より古いと Day を数えられないので開始日を出す
            text = f"ラリー Day {day}" if day else f"ラリー {start}〜" if start else "ラリー待ち"
            detail = ("調整中。前日より高く引けた日を Day 1 とし、Day 4 以降に +1.0% 以上・出来高増で FTD (上昇確定へ)。"
                      f"Day 1 ({start}) の安値 {meta.get('rally_attempt_start_low')} を割ると取り消し" if start
                      else "調整中。前日より高く引けた日からラリー Day 1 を数え始める")
        else:
            text = f"DD {dd}"
            if state == mst.UPTREND_UNDER_PRESSURE:
                detail = (f"有効DD {dd}。{mst.DD_THRESHOLD_TO_CONFIRMED_FROM_PRESSURE} 未満かつ"
                          "週足10MA の上で上昇確定に戻る。"
                          f"{mst.DD_THRESHOLD_TO_CORRECTION} で調整")
            else:
                detail = (f"有効DD {dd}。{mst.DD_THRESHOLD_TO_PRESSURE} で圧力下、"
                          f"{mst.DD_THRESHOLD_TO_CORRECTION} で調整 (週足10MA 明確割れでも早まる)")
            ftd_day = mst.calc_rally_day(meta.get("last_ftd_date"), history)
            if state == mst.CONFIRMED_UPTREND and ftd_day and ftd_day <= _FTD_SHOW_DAYS:
                text += f" · FTD後 {ftd_day}日"
                detail += f"。FTD ({meta['last_ftd_date']}) を 1 日目として {ftd_day} 日目"
        rows.append({"name": _INDEX_NAMES.get(name, name), "text": text, "detail": detail})
    return rows


# 信用評価損益率の5段階 → F&G と同じ配色の区分 (_summary_inputs.html の mood_styles)
_CREDIT_MOODS = {"天井圏": "Extreme Greed", "強気": "Greed", "中立": "Neutral",
                 "弱気": "Fear", "底値圏": "Extreme Fear"}


def _md(day) -> str:
    return f"{int(day[5:7])}/{int(day[8:10])}" if day else ""


def _active_rule(evaluation: dict) -> str | None:
    """今週の目標を決めたルール (保有銘柄タブの理由と、ポジション管理ルールの強調行。#610)。

    目標を決めた判定行の値 (week_*) で、実際の決定順に最初に当てはまるものを返す:
    "vi" (日経VI で抑える) → "cap" (口座の上限) → "boost" (買い向かい) → "base" (ふだん)。
    VI で抑えるのは買い向かいの期間の外だけなので、"vi" と "boost" は同時に立たない。判定行が無ければ None。
    """
    want, cap = evaluation.get("week_want"), evaluation.get("week_cap")
    if evaluation.get("week_target") is None or want is None or cap is None:
        return None
    if evaluation.get("week_vi_hold"):
        return "vi"
    if cap < want:
        return "cap"
    return "boost" if evaluation.get("week_boost") else "base"


def _target_reason(evaluation: dict) -> str:
    """今週の目標がなぜその倍率かを、そのときの理由だけで短く書く (保有銘柄タブの1行目)。

    目標は「相場で決まる倍率 (want)」と「口座の高値からの下落で決まる上限 (cap)」の小さい方の段へ、
    週1段ずつ近づく (margin_estimate.week_targets)。日経VI で抑える週は、その週に 0.8倍まで下げる (#610)。
    上限が効いていない日は上限のことを書かない。値は目標を決めた判定行のもの (week_*) を使う。
    """
    rule = _active_rule(evaluation)
    if rule is None:
        return ""
    target, want, cap = evaluation["week_target"], evaluation["week_want"], evaluation["week_cap"]
    if rule == "vi":
        return "日経VI %.0f なので %.1f倍まで" % (evaluation.get("week_vi") or 0, me.VI_HOLD_MULTIPLE)
    goal = me.ladder_floor(min(want, cap))
    if rule == "cap":
        why = "高値から −%.0f%% なので %.1f倍まで" % (evaluation.get("week_drawdown_pct") or 0, goal)
    elif rule == "boost":
        why = "信用評価損益率の底で買い向かい 〜%s" % _md(evaluation.get("boost_until"))
    else:
        why = "ふだんの倍率"
    if abs(target - goal) < 1e-9:
        return why
    move = "上げる" if target < goal else "下げる"
    if rule == "cap":
        return "%s週1段で%s途中" % (why, move)
    if rule == "boost":
        return "%s。%.1f倍へ週1段で%s途中" % (why, goal, move)
    return "ふだんの %.1f倍へ週1段で%s途中" % (goal, move)


def _vi_badge(evaluation: dict) -> tuple[str, str, str] | None:
    """日経VI の (状態, 量への効き方, 色の区分)。今週 (週末は来週) の目標を決めた判定行の状態で出す (#610)。

    警戒中 = 金曜の引けで 30 を超えてから、25 を下回るまで。判定は金曜の引けなので、平日に最新の VI が
    30 を超えても、その週の目標は変わらない。
    """
    vi = evaluation.get("nikkei_vi")
    if vi is None and evaluation.get("week_vi") is None:
        return None
    if evaluation.get("week_vi_hold"):
        return "警戒中", "%.1f倍まで" % me.VI_HOLD_MULTIPLE, "Extreme Fear"
    if evaluation.get("week_vi_on") and evaluation.get("week_boost"):
        return "警戒中", "買い向かい中は抑えない", "Fear"
    if vi is not None and vi > me.VI_HOLD_ON:
        return "%.0f超" % me.VI_HOLD_ON, "金曜の引けで判定", "Fear"
    return "平常", "", "Neutral"


def _week_goal(evaluation: dict) -> float | None:
    """今週の目標が週1段で向かっている先の段 (張りたい量・口座の上限・VI の上限の小さい方)。"""
    want, cap = evaluation.get("week_want"), evaluation.get("week_cap")
    if want is None or cap is None:
        return None
    if evaluation.get("week_vi_hold"):
        return me.ladder_floor(min(want, cap, me.VI_HOLD_MULTIPLE))
    return me.ladder_floor(min(want, cap))


def _target_labels(evaluation: dict) -> dict:
    """「張れる量 · 張りたい量 → 今週の目標 · いま」の1行と、参考の F&G・信用のバッジに使う値 (#593)。

    土日は日曜の見直しの日なので「来週の目標」と出す (週は土曜始まり。margin_estimate.week_targets)。
    """
    credit = evaluation.get("credit_eval_rate")
    label = me.credit_label(credit)
    return {
        "week_label": "来週の目標" if datetime.datetime.now().weekday() >= 5 else "今週の目標",
        "boost_until_md": _md(evaluation.get("boost_until")),
        "boost_from_md": _md(evaluation.get("boost_from")),
        "fng_label": me.fng_label(evaluation["fng_jp"]),
        "credit_label": label,
        "credit_mood": _CREDIT_MOODS.get(label),
        "credit_improving": me.credit_improving(
            credit, evaluation.get("credit_prev_rate"), evaluation.get("credit_now_rate")),
        "credit_beta": me.CREDIT_NIKKEI_BETA,
        "credit_md": _md(evaluation.get("credit_date")),
        "vi_badge": _vi_badge(evaluation),
        "week_goal": _week_goal(evaluation),
        "peak_md": _md(evaluation.get("peak_date")),
        "vi_md": _md(evaluation.get("nikkei_vi_date")),
        "target_reason": _target_reason(evaluation),
        "active_rule": _active_rule(evaluation),
        "rules": {"base": me.BASE_MULTIPLE, "cap_max": me.CAP_MAX, "cap_width_pct": me.CAP_WIDTH * 100,
                  "cap_floor": me.CAP_FLOOR, "vi_on": me.VI_HOLD_ON, "vi_off": me.VI_HOLD_OFF,
                  "vi_multiple": me.VI_HOLD_MULTIPLE, "credit_bottom": me.CREDIT_BOTTOM,
                  "boost_months": me.BOOST_MONTHS, "boost": me.BOOST_MULTIPLE},
    }


def _reduce_candidates() -> list:
    """今週の目標より多いときに減らす候補: 防が点いた銘柄・幅超えの玉 → RS の弱い順 (#593)。

    防と幅超えは今日のアクションの「保有の点検」と同じ材料。RS は保有銘柄の表と同じ momentum_pt。
    取れなければ空 (表示を落とさない)。
    """
    try:
        import portfolio_review
        from webapp import action_queue, trade_episodes

        mat = action_queue._Material()
        hold = [r["code_s"] for r in mat.records if r.get("status") == "1保"]
        lots = portfolio_review.open_lots(
            trade_episodes.build_fill_episodes(), ps.list_trade_ideas(), ps.list_fill_strategies(),
            datetime.date.today().isoformat())
    except Exception:  # noqa: BLE001
        return []
    over = {x["code_s"] for x in lots if x["over_width"]}
    lit = {c for c, e in mat.exits.items() if e.get("signal")}
    rows = []
    for code in hold:
        rs = (mat.stocks.get(code) or {}).get("momentum_pt")
        reasons = [t for t, hit in (("防", code in lit), ("損切り線割れ", code in over)) if hit]
        rows.append({"code_s": code, "name": mat.name(code), "reasons": reasons,
                     "rs": int(rs) if isinstance(rs, (int, float)) and rs > 0 else None})
    # 防・幅超えが先、その中と残りは RS の弱い順 (RS が無い銘柄は最後)
    rows.sort(key=lambda r: (not r["reasons"], r["rs"] is None, r["rs"] or 0))
    return rows


def _exposure_bar_geometry(evaluation: dict) -> dict:
    """統合バーの描画位置 (0-100 の %) を算出する (issue #425 / #480)。

    横軸は運用総額 (円) で 0 始まり。適正エリア・今の運用総額・中立 (段 0) の位置を
    同じスケールに重ねる。右端は全部が収まるように 1 割の余白を取る。
    """
    values = [evaluation["total_value"], evaluation["area_upper"], evaluation["neutral_value"]]
    hi = max(v for v in values if v) * 1.1

    def pos(value):
        """値をバー上の 0-100 位置に変換する。"""
        return round(value / hi * 100, 1)

    left, right = pos(evaluation["area_lower"]), pos(evaluation["area_upper"])
    return {
        "bar_range_left": left,
        "bar_range_width": round(right - left, 1),
        "bar_position_width": pos(evaluation["total_value"]),
        "bar_base_left": pos(evaluation["neutral_value"]),
        "bar_scale_upper_label": f"{int(round(hi / 10000)):,}万",
    }


def _flash_stock_info(code_s: str, message_suffix: str) -> None:
    """銘柄コードに詳細ページリンクを付けて info flash する。"""
    normalized = ps.normalize_code_s(code_s)
    detail_url = url_for("detail.stock_detail", code_s=normalized)
    flash(
        f'<a href="{detail_url}">{normalized}</a>{message_suffix}',
        "html_info",
    )


def _parse_stage_value(raw: str) -> dict:
    """保存済み stage 文字列を structured UI の初期値へ分解する。"""
    value = (raw or "").strip()
    parsed = {
        "raw": value,
        "s": "",
        "t": "",
        "unit": "T",
        "structured": True,
        "rescue": "",
    }
    if not value:
        return parsed
    if value in ps.STAGE_OPTIONS:
        parsed["s"] = value
        parsed["unit"] = "B" if value.split("~", 1)[0] == "2S" else "T"
        return parsed
    m = _STAGE_SINGLE_RE.match(value)
    if m:
        parsed["s"] = m.group("s") or ""
        parsed["t"] = m.group("t") or ""
        parsed["unit"] = m.group("unit") or ("B" if parsed["s"] == "2S" else "T")
        return parsed
    m = _STAGE_TRANSITION_RE.match(value)
    if m:
        parsed["s"] = f'{m.group("left")}~{m.group("right")}'
        parsed["t"] = m.group("t") or ""
        parsed["unit"] = m.group("unit") or ("B" if (m.group("left") or "") == "2S" else "T")
        return parsed
    parsed["structured"] = False
    parsed["rescue"] = value
    return parsed


def _compose_stage_value(stage_s: str, stage_t: str) -> str:
    """structured UI の値から保存用 stage 文字列を組み立てる。"""
    s_value = (stage_s or "").strip()
    t_value = (stage_t or "").strip()
    if not s_value:
        return ""
    if "or" in s_value:
        return s_value
    left_stage = s_value.split("~", 1)[0]
    unit = "B" if left_stage == "2S" else "T"
    if t_value:
        if "~" in s_value:
            left, right = s_value.split("~", 1)
            return f"{left}({t_value}{unit})~{right}"
        return f"{s_value}({t_value}{unit})"
    return s_value


def _parse_chart_value(raw: str) -> dict:
    """保存済み jukyu_chart を structured UI の 2 軸へ分解する。"""
    value = (raw or "").strip()
    parsed = {
        "raw": value,
        "style": "",
        "state": "",
        "structured": True,
        "rescue": "",
    }
    if not value:
        return parsed
    states = sorted(ps.CHART_STATE_OPTIONS, key=len, reverse=True)
    normalized = value.replace("週足月足", "月足", 1) if value.startswith("週足月足") else value
    for style in ("", *ps.CHART_STYLE_OPTIONS):
        if style and not normalized.startswith(style):
            continue
        rest = normalized[len(style):]
        for state in ("", *states):
            if state and not rest.endswith(state):
                continue
            middle = rest[: len(rest) - len(state)] if state else rest
            if middle == "":
                parsed["style"] = style
                parsed["state"] = state
                return parsed
    parsed["structured"] = False
    parsed["rescue"] = value
    return parsed


def _compose_chart_value(style: str, state: str) -> str:
    """structured UI の 2 軸から保存用 jukyu_chart を組み立てる。"""
    return "".join(((style or "").strip(), (state or "").strip()))


def _augment_stage_chart_meta(memo: dict, effective_stage: Optional[str] = None) -> dict:
    """テンプレート用に stage / jukyu_chart の分解済みメタ情報を足す。"""
    stage_val = memo.get("stage") or "" if effective_stage is None else (effective_stage or "")
    memo["stage_struct"] = _parse_stage_value(stage_val)
    memo["jukyu_chart_struct"] = _parse_chart_value(memo.get("jukyu_chart") or "")
    return memo


def _redirect_with_return_query(
    default_status_query: Optional[str] = None,
    code_s: Optional[str] = None,
):
    """POST フォームに埋め込まれた hidden `return_query` を尊重してリダイレクトする (issue #178, #215)。

    return_query はクエリ文字列 (例: `status=hold&gyoutai_theme=半導体`) を
    そのまま受け取り、URL に付与する。これで POST 後も直前のフィルタが復元できる。

    空 or 未指定時の戻り先 (issue #215):
      - `default_status_query=None` (デフォルト): 素の `/portfolio` (= 保有デフォルト) に戻す。
      - `default_status_query="watch"` 等: `?status=<value>` を付与。`add()` から
        追加直後の銘柄が見えるよう監視フィルタに切り替えたい場合に使う。

    安全のため return_query から先頭の `?` を取り除き、改行や `#` も弾く
    (URL injection 防止)。

    issue #195: hidden `return_to=detail` かつ呼出側が `code_s` を渡している
    ときは詳細ページ (`/stock/<code_s>`) にリダイレクトする。`code_s` 未指定
    経路では従来のダッシュボード復帰にフォールバック (url_for build error 防御)。

    issue #509: `return_to=market` は /market のテーマ別のブレイクから監視に追加したとき。/market に戻す。
    """
    return_to = (request.form.get("return_to") or "").strip()
    if code_s and return_to == "detail":
        return redirect_stock_detail(code_s)
    if return_to == "market":
        return redirect(url_for("market.market_page"))

    raw = (request.form.get("return_query") or "").strip()
    if raw.startswith("?"):
        raw = raw[1:]
    # URL fragment / 改行は弾く (生のフォーム値をそのまま付ける防御)
    if any(ch in raw for ch in ("\n", "\r", "#", " ")):
        raw = ""
    base = url_for("portfolio.dashboard")
    if raw:
        return redirect(f"{base}?{raw}")
    if default_status_query:
        return redirect(f"{base}?status={default_status_query}")
    return redirect(base)


# ポートフォリオCSV取込 (issue #397 Phase3): アップロードした4CSVをプレビュー→反映の
# 2ステップ間で使い回すための一時保存先。トークン (uuid) 単位でサブディレクトリを分ける。
PORTFOLIO_CSV_IMPORT_TMP_DIR = os.path.join(DATA_DIR, "portfolio_csv_import_tmp")
# 反映した保有CSVの原本の置き場。反映した時刻ごとにサブディレクトリを分ける
# (SBI は "SaveFile (5).csv" のように名前が重なるため)。MBA の Downloads から
# 消しても原本を見返せるようにする。
PORTFOLIO_CSV_DIR = os.path.join(DATA_DIR, "portfolio_csv")


@portfolio_bp.route("/portfolio/csv-import/preview", methods=["POST"])
def csv_import_preview():
    """ポートフォリオCSV (楽天/SBI 現物・信用 計4ファイル) の差分プレビュー (issue #397 Phase3)。

    アップロードされたCSVを一時ディレクトリに保存し、dry-run で差分を計算して
    プレビュー画面を表示する。反映 (apply) は保存済みの一時ファイルを再利用する。
    """

    files = [f for f in request.files.getlist("csv_files") if f and f.filename]
    if not files:
        flash("CSVファイルが選択されていません。4ファイル (楽天現物/楽天信用/SBI現物/SBI信用) を選択してください。", "error")
        return redirect(url_for("portfolio.dashboard"))

    os.makedirs(PORTFOLIO_CSV_IMPORT_TMP_DIR, exist_ok=True)
    token = uuid.uuid4().hex
    tmp_dir = os.path.join(PORTFOLIO_CSV_IMPORT_TMP_DIR, token)
    os.makedirs(tmp_dir)
    saved_paths = []
    for i, f in enumerate(files):
        # SBI 現物・信用は同名 "SaveFile*.csv" で降ってくることがあるため、
        # ファイル名衝突による上書きを避け連番接頭辞を付けて保存する。
        path = os.path.join(tmp_dir, f"{i}_{os.path.basename(f.filename)}")
        f.save(path)
        saved_paths.append(path)

    return _render_csv_import_preview(token, tmp_dir, saved_paths)


def _render_csv_import_preview(token: str, tmp_dir: str, saved_paths: List[str],
                               bulk_summary: Optional[List[dict]] = None):
    """一時保存済みCSVから差分プレビュー画面を描画する。

    アップロード (csv_import_preview) と ~/Downloads 自動発見 (csv_import_quick)
    の共通部。反映 (apply) は token から tmp_dir を引いて再利用する。
    """
    as_of = datetime.datetime.now(ps.JST).date().isoformat()

    try:
        result = csv_import.import_csvs(saved_paths, as_of, dry_run=True, allow_partial=True)
    except ValueError as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        flash(f"CSV取込でエラーが発生しました: {e}", "error")
        return redirect(url_for("portfolio.dashboard"))

    diffs = [d for d in result["diffs"] if d["judgement"] not in ("一致", "対象外")]
    # fill 履歴から銘柄ごとの直近約定日を引く。銘柄ごとに list_fills(code_s) を
    # 呼ぶと都度 DB を open して全件走査するため、全件を1回だけ走査して集約する。
    # trade_date は YYYY-MM-DD 固定形式なので文字列比較で最大値を取れる。
    latest_trade_date: dict = {}
    stale_before = (datetime.date.fromisoformat(as_of) - datetime.timedelta(days=5)).isoformat()
    for fill in ps.list_fills():
        code_s, trade_date = fill.get("code_s"), fill.get("trade_date")
        if code_s and trade_date and trade_date > latest_trade_date.get(code_s, ""):
            latest_trade_date[code_s] = trade_date
    for d in diffs:
        d["stock_name"] = resolve_stock_name(d["code_s"])
        # fill 未取込の銘柄は空欄。約定CSVの取込は別フローなので異常ではない
        d["last_trade_date"] = latest_trade_date.get(d["code_s"], "")
        # 株数変更候補なのに約定が直近5日以内に無い = 約定履歴CSVの取込漏れの可能性
        d["fill_stale"] = d["is_qty_change"] and d["last_trade_date"] < stale_before
        # 新規IN候補は確認画面で戦略を選び直せるようにするため、現在の戦略を渡す
        # (issue #397 Phase3b)。未設定なら空文字のまま (select の初期値なし)。
        # 未登録扱いの行では初期値を出さない。list_records() は除外済みレコードを
        # 返さないのでユニバース除外済み銘柄も "未登録" と判定されるが、get_record()
        # は除外済みでも返すため、除外前の古い戦略が初期選択されてしまう。それを
        # そのまま反映すると、ユーザーが戦略を選んでいないのに自動INが走る。
        if d["needs_trade_idea"] and d["status"] != "未登録":
            record = ps.get_record(d["code_s"])
            d["current_trade_idea"] = (record.get("memo") or {}).get("trade_idea", "") if record else ""
    out_count = sum(1 for d in diffs if d["is_exit"])

    ps.seed_trade_ideas()
    trade_idea_master = ps.list_trade_ideas()
    return render_template(
        "portfolio_csv_import.html",
        token=token,
        as_of=as_of,
        sources=result["sources"],
        carried_over_sources=result["carried_over_sources"],
        missing_sources=result["missing_sources"],
        diffs=diffs,
        out_count=out_count,
        trade_idea_options=[t["name"] for t in trade_idea_master],
        bulk_summary=bulk_summary,
    )


@portfolio_bp.route("/portfolio/csv-import/quick", methods=["POST"])
def csv_import_quick():
    """ダウンロードフォルダから未取込のポートフォリオCSVを自動発見して差分プレビューへ。

    ファイル選択の手間を省くための主導線。見つけたCSVは一時ディレクトリへ
    コピーしてから扱う (apply は tmp_dir を再読込するため、元ファイルを直接
    参照すると確定までの間に Downloads 側が変化しうる。また apply/cancel の
    rmtree がユーザーの Downloads を消してしまう)。
    """

    try:
        search_dir, place = csv_import.quick_import_source()
    except csv_import.QuickImportSourceError as e:
        flash(f"MBA のダウンロードフォルダに接続できませんでした (MBA のスリープ・リモートログインを確認): {e}", "error")
        return redirect(url_for("portfolio.dashboard"))
    found = csv_import.find_unimported_csvs(search_dir)
    if not found:
        flash(f"{place} に未取込のポートフォリオCSVは見つかりませんでした。", "info")
        return redirect(url_for("portfolio.dashboard"))

    token, tmp_dir, saved_paths = _copy_to_import_tmp(found)
    return _render_csv_import_preview(token, tmp_dir, saved_paths)


def _copy_to_import_tmp(found: List[str]):
    """見つけた保有CSVを一時ディレクトリへコピーし、(token, tmp_dir, コピー先) を返す。"""
    os.makedirs(PORTFOLIO_CSV_IMPORT_TMP_DIR, exist_ok=True)
    token = uuid.uuid4().hex
    tmp_dir = os.path.join(PORTFOLIO_CSV_IMPORT_TMP_DIR, token)
    os.makedirs(tmp_dir)
    saved_paths = []
    for i, src in enumerate(found):
        # SBI 現物・信用は同名 "SaveFile*.csv" のことがあるため連番接頭辞を付ける。
        path = os.path.join(tmp_dir, f"{i}_{os.path.basename(src)}")
        shutil.copy2(src, path)
        saved_paths.append(path)
    return token, tmp_dir, saved_paths


def _bulk_import_summary(trade_results: list, check: Optional[dict], check_error: str,
                         today: str) -> List[dict]:
    """一括取り込みの結果を、画面に出す行 ({"level": ok/warn/alert, "text"}) にする (issue #635)。

    取得した時点と対象の範囲を明示し、今回取り直していない情報 (前回と同じ注文照会、
    今回の CSV が無い楽天の保有ソース) は warn で区別する。SBI の玉は注文を取らないので常に未確認だが、
    毎回同じ行になるので出さない (逆指値の件数の「未確認」に入る)。
    逆指値が漏れている玉は、1玉1行で入れる値まで出す (issue #640。取り込み直後に入れられるように)。
    """
    lines = []
    ok = [r for r in trade_results if r["stats"]]
    if ok:
        by_broker: dict = {}
        for r in ok:
            by_broker[r["broker"]] = by_broker.get(r["broker"], 0) + r["stats"]["imported"]
        detail = " / ".join(f"{b} {n}" for b, n in sorted(by_broker.items()))
        lines.append({"level": "ok", "text": f"約定: 新規 {sum(by_broker.values())} 件 ({detail})"})
    elif not trade_results:
        lines.append({"level": "ok", "text": "約定: 未取込の取引履歴CSVはありません"})
    failed = [r["filename"] for r in trade_results if not r["stats"]]
    if failed:
        lines.append({"level": "alert", "text": "約定: 取り込めなかったCSV " + "、".join(failed)})

    if check is None:
        lines.append({"level": "alert", "text": f"逆指値の突き合わせに失敗しました: {check_error}"})
        return lines
    c = check["counts"]
    cov = check["coverage_pct"]
    leaks = c["missing"] + c["inactive_only"] + c["short"]
    lines.append({"level": "alert" if leaks else "ok", "text": (
        f"逆指値: カバー率 (金額) {f'{cov:.0f}%' if cov is not None else '-'} / "
        f"逆指値なし {c['missing']}・無効だけ {c['inactive_only']}・株数不足 {c['short']}・"
        f"確認済み {c['covered']}・未確認 {c['unconfirmed']} / 期限7日以内 {check['expiring']}")})
    import stop_orders
    for i in stop_orders.leak_items(check):
        nisa = "(NISA)" if i["account_class"] == "NISA" else ""
        lines.append({"level": "alert", "text": (
            f"逆指値 ({stop_orders.STATUS_LABEL[i['status']]}): {i['code_s']} {i['stock_name']} "
            f"{i['broker']}{i['kind']}{nisa} {i['qty']}株 → 入れる値 {stop_orders.suggestion_text(i)}")})
    # ETF は戦略を持たない (record に入らない、#605) ので、毎回出る警告にしない
    unknown = [x for x in check["strategy_unknown"] if not ps.is_etf_code(x["code_s"])]
    if unknown:
        names = "、".join(f"{x['code_s']} {x['stock_name']}".strip() for x in unknown)
        lines.append({"level": "warn", "text": (
            f"戦略が未設定でカバー率に入っていない玉 {len(unknown)} 件 ({names})。"
            "差分プレビューで戦略を選んで反映すると対象になります")})

    fetched = (check.get("fetched_at") or "").replace("T", " ")[:16]
    if not check.get("source_file"):
        lines.append({"level": "warn", "text": "注文照会: 取り込めていません (楽天の玉はすべて未確認)"})
    elif check.get("order_reused"):
        lines.append({"level": "warn", "text": (
            f"注文照会: 前回取り込んだもの ({check['source_file']}、取得 {fetched}) をそのまま使いました。"
            "取り直していないので、その後の取消・失効は反映されていません")})
    # 取得時刻はファイルの更新時刻で、動いている機械の時刻帯で出ている。「今日」も同じ基準 (突き合わせの日付) で比べる
    elif fetched[:10] != check.get("date", today):
        lines.append({"level": "warn", "text": f"注文照会: 今日のものではありません ({check['source_file']}、取得 {fetched})"})
    else:
        lines.append({"level": "ok", "text": f"注文照会: 楽天 {check['source_file']} (取得 {fetched})"})

    basis = check.get("holdings_basis") or {}
    fresh = [k for k, v in sorted(basis.items()) if v.startswith("未反映の CSV")]
    # SBI は必要なときだけ取るので、取っていない日が普通。毎回の行にしない (玉は逆指値の「未確認」に入る)
    stale = [f"{k} (前回取込 {v or 'なし'})" for k, v in sorted(basis.items())
             if k not in fresh and not k.startswith("SBI/")]
    if fresh:
        lines.append({"level": "ok", "text": "保有: 今回の CSV で突き合わせ " + "、".join(fresh)})
    if stale:
        lines.append({"level": "warn", "text": "保有: 今回取得なし " + "、".join(stale)})
    return lines


_COMMITMENT_TEXT = {
    "not_done": "まだ売っていない", "partial": "一部だけ売った", "held_after_break": "線を割ったが持っている",
    "earnings_passed": "決算を過ぎた。決めた扱いどおりか確かめる",
    "deadline_passed": "期限を過ぎた。決めた扱いどおりか確かめる",
}
_ACTION_TEXT = {"cut": "切る", "reduce": "減らす", "hold": "持つ", "sell_order": "維持率で売る順の先頭"}


def _commitment_lines(search_dir: str, today: str) -> List[dict]:
    """直近の点検の約束のうち、守られていないもの (alert) と確かめること (warn) を行にする (issue #640)。

    保有は今回の残高 CSV を重ねたもの、売りは取り込んだ後の約定で数える。失敗しても取り込みは止めない。
    """
    import portfolio_review
    try:
        result = portfolio_review.unkept_commitments(search_dir, today)
    except Exception as e:  # noqa: BLE001 - 点検の JSON や DB が読めなくても取り込みは続ける
        log_error(f"portfolio: 点検の約束の照合に失敗: {e}")
        return [{"level": "warn", "text": f"点検の約束を確かめられませんでした: {e}"}]
    if result is None:
        return []
    d = datetime.date.fromisoformat(result["date"])
    head = f"点検 ({d.month}/{d.day})"
    lines = []
    for level, key, label in (("alert", "unkept", "の約束"), ("warn", "to_check", "で確かめること")):
        for r in result[key]:
            what = _ACTION_TEXT.get(r["action"], r["action"]) + (f" {r['qty']}株" if r.get("qty") else "")
            lines.append({"level": level, "text": (
                f"{head} {label}: {r['code_s']} {r['stock_name']} ({what}) → {_COMMITMENT_TEXT[r['status']]}"
                f" (反映前の保有で {r.get('held_qty', '-')}株)").replace("  ", " ")})
    if not lines:
        lines.append({"level": "ok", "text": f"{head} の約束: 守られていないものはありません"})
    return lines


def _run_stop_order_check(search_dir: str, place: str):
    """逆指値の突き合わせを回す。失敗しても保有の取り込みは止めない (エラー文言を返す)。"""
    import stop_orders
    try:
        result, _ = stop_orders.run_check(True, search_dir=search_dir, place=place)
        return result, ""
    except Exception as e:  # noqa: BLE001 - CSV の形が変わっても保有・約定の取り込みは続ける
        log_error(f"portfolio: 逆指値の突き合わせに失敗: {e}")
        return None, str(e)


_FLASH_BY_LEVEL = {"ok": "success", "warn": "warning", "alert": "error"}


@portfolio_bp.route("/portfolio/csv-import/bulk", methods=["POST"])
def csv_import_bulk():
    """MBA の Downloads から約定・注文照会 (逆指値)・保有を一括で取り込む (issue #635)。

    ダウンロードフォルダは1回だけ写し、約定 → 逆指値の突き合わせ → 保有の差分プレビューの順に進む。
    逆指値は保有を反映する前に回すが、今回の残高 CSV を position に重ねて判定する
    (stop_orders.current_holdings)。保有の「この内容で反映」は押さない (戦略・振り返りを書くため)。
    保有の CSV が無ければ、サマリーを出して /portfolio へ戻る。
    """
    return _bulk_import([])


@portfolio_bp.route("/portfolio/csv-import/fetch", methods=["POST"])
def csv_import_fetch():
    """MBA の Playwright で楽天 (sbi=1 なら SBI も) の CSV を落とし、一括取込に進む (issue #636)。

    ログインは人が MBA の画面で行うので、取得が終わるまで (数分) 応答を返さない。
    途中の段で失敗しても、落とせた分は一括取込で拾い、失敗した段をサマリーの先頭に出す。
    """
    import broker_fetch

    sbi = request.form.get("sbi") == "1"
    try:
        fetched = broker_fetch.fetch_on_mba(sbi)
    except broker_fetch.BrokerFetchError as e:
        flash(f"MBA で CSV の自動取得を起動できませんでした (MBA のスリープ・リモートログインを確認、"
              f"▾ のクイック一括取込・手動選択も使えます): {e}", "error")
        return redirect(url_for("portfolio.dashboard"))
    files = "、".join(fetched["files"]) or "なし"
    if fetched["ok"]:
        lead = [{"level": "ok", "text": f"自動取得: {len(fetched['files'])} ファイル ({files})"}]
    else:
        lead = [{"level": "alert", "text": (
            f"自動取得が「{fetched['failed_step']}」で止まりました ({fetched['error']})。"
            f"落とせたファイル: {files}。足りない分は証券会社の画面か /broker-csv で落とし、クイック一括取込を押してください")}]
        if not fetched["files"]:
            flash(lead[0]["text"], "error")
            return redirect(url_for("portfolio.dashboard"))
    return _bulk_import(lead)


def _bulk_import(lead: List[dict]):
    """一括取込の本体。lead はサマリーの先頭に置く行 (自動取得の結果)。"""
    from webapp.routes.trade_history import import_unimported_trade_csvs

    try:
        search_dir, place = csv_import.quick_import_source()
    except csv_import.QuickImportSourceError as e:
        flash(f"MBA のダウンロードフォルダに接続できませんでした (MBA のスリープ・リモートログインを確認): {e}", "error")
        return redirect(url_for("portfolio.dashboard"))
    trade_results = import_unimported_trade_csvs(search_dir)
    check, check_error = _run_stop_order_check(search_dir, place)
    today = datetime.datetime.now(ps.JST).date().isoformat()
    summary = (lead + _bulk_import_summary(trade_results, check, check_error, today)
               + _commitment_lines(search_dir, today))

    found = csv_import.find_unimported_csvs(search_dir)
    if not found:
        summary.append({"level": "ok", "text": f"保有: {place} に未取込の保有CSVはありません"})
        for line in summary:
            flash(line["text"], _FLASH_BY_LEVEL[line["level"]])
        return redirect(url_for("portfolio.dashboard"))
    token, tmp_dir, saved_paths = _copy_to_import_tmp(found)
    return _render_csv_import_preview(token, tmp_dir, saved_paths, bulk_summary=summary)


@portfolio_bp.route("/portfolio/stop-orders/import", methods=["POST"])
def stop_orders_import():
    """手で選んだ楽天の注文照会 CSV で逆指値を突き合わせる (issue #635、例外時・過去 CSV 用)。

    保有は DB の position (保有 CSV は渡さない)。取得時刻はアップロードしたファイルの
    保存時刻になる (ブラウザはファイルの更新日時を送らない)。
    """
    import tempfile
    import stop_orders

    f = request.files.get("csv_file")
    name = os.path.basename((f.filename if f else "") or "")
    if not f or not fnmatch(name, stop_orders.ORDER_CSV_GLOB):
        flash(f"楽天の注文照会 CSV ({stop_orders.ORDER_CSV_GLOB}) を選んでください", "error")
        return redirect(url_for("portfolio.dashboard"))
    with tempfile.TemporaryDirectory() as tmp:
        f.save(os.path.join(tmp, name))
        check, check_error = _run_stop_order_check(tmp, "選んだファイル")
    today = datetime.datetime.now(ps.JST).date().isoformat()
    for line in _bulk_import_summary([], check, check_error, today):
        if line["text"].startswith("約定"):
            continue  # 約定は取り込んでいない
        flash(line["text"], _FLASH_BY_LEVEL[line["level"]])
    return redirect(url_for("portfolio.dashboard"))


@portfolio_bp.route("/portfolio/csv-import/cancel", methods=["POST"])
def csv_import_cancel():
    """CSV差分プレビューを中止し、一時保存したアップロードファイルを削除する。"""
    token = (request.form.get("token") or "").strip()
    if re.fullmatch(r"[0-9a-f]{32}", token):
        shutil.rmtree(os.path.join(PORTFOLIO_CSV_IMPORT_TMP_DIR, token), ignore_errors=True)
    return redirect(url_for("portfolio.dashboard"))


@portfolio_bp.route("/portfolio/csv-import/apply", methods=["POST"])
def csv_import_apply():
    """プレビュー画面の「この内容で反映」実行 (issue #397 Phase3/Phase3b)。

    preview で保存した一時ファイル (token で特定) を使い、covered な銘柄の
    qty/status を実際に同期する (apply_records=True, Phase2ロジックを呼ぶだけ)。
    売却・新規IN・株数変更の行に入力された戦略・振り返りメモ (フォーム: trade_idea_<code_s> /
    note_<code_s>) を overrides として渡し、_sync_records に反映させる。
    """

    token = (request.form.get("token") or "").strip()
    as_of = (request.form.get("as_of") or "").strip()
    # token は uuid4().hex (32桁16進) 前提。パストラバーサル対策として形式検証する。
    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        flash("プレビューが期限切れです。もう一度CSVを選択してください。", "error")
        return redirect(url_for("portfolio.dashboard"))
    tmp_dir = os.path.join(PORTFOLIO_CSV_IMPORT_TMP_DIR, token)
    if not as_of or not os.path.isdir(tmp_dir):
        flash("プレビューが期限切れです。もう一度CSVを選択してください。", "error")
        return redirect(url_for("portfolio.dashboard"))

    overrides: dict = {}
    for key, value in request.form.items():
        if key.startswith("trade_idea_"):
            code_s = key[len("trade_idea_"):]
            # 未送信と明示的な空選択を区別する。空選択は既存戦略を外して
            # 自動INしない (今回は反映しない) 指示として扱う。
            overrides.setdefault(code_s, {})["trade_idea"] = value.strip()
        elif key.startswith("note_"):
            code_s = key[len("note_"):]
            if value.strip():
                overrides.setdefault(code_s, {})["note"] = value.strip()

    csv_paths = [os.path.join(tmp_dir, name) for name in os.listdir(tmp_dir)]
    try:
        result = csv_import.import_csvs(
            csv_paths, as_of, dry_run=False, allow_partial=True, apply_records=True,
            overrides=overrides,
        )
        shutil.copytree(tmp_dir, os.path.join(
            PORTFOLIO_CSV_DIR, datetime.datetime.now().strftime("%Y%m%d_%H%M%S")))
    except ValueError as e:
        flash(f"CSV取込でエラーが発生しました: {e}", "error")
        return redirect(url_for("portfolio.dashboard"))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    rakuten = result.get("margin_baseline", {}).get("楽天")
    if rakuten:  # (all) 版から楽天の保証金率を出した結果 (issue #605)
        if "rate_pct" in rakuten:
            flash(f"楽天の保証金率 {rakuten['rate_pct']:.1f}% を CSV から保存しました", "success")
        else:
            flash(f"楽天の保証金率は CSV から保存しませんでした: {rakuten['reason']}", "info")
    applied = result["applied"]
    if applied:
        summary = " / ".join(f"{a['code_s']} {a['action']} ({a['detail']})" for a in applied)
        flash(f"ポートフォリオCSV反映完了 ({len(applied)}件): {summary}", "success")
    else:
        flash("ポートフォリオCSV反映完了: 反映対象の変更はありませんでした。", "info")
    return redirect(url_for("portfolio.dashboard"))


@portfolio_bp.route("/portfolio/bulk-exclude", methods=["POST"])
def bulk_exclude():
    """2準/3監 銘柄を一括でユニバースから除外する (物理削除はしない)。

    フォーム: codes=<code1>&codes=<code2>... / reason=<任意> / return_query=<URLクエリ>
    部分成功許容。1保 が混入していたら該当のみ flash error で報告し、2準/3監 のみ除外を実行する。
    issue #178: 旧 return_to=hold|semi|watch を return_query (hidden) に置換。
    """

    codes = [c.strip() for c in request.form.getlist("codes") if c and c.strip()]
    reason = (request.form.get("reason") or "").strip()

    if not codes:
        flash("除外対象が指定されていません", "error")
        return _redirect_with_return_query()

    success: list[str] = []
    failures: list[str] = []
    for raw in codes:
        try:
            ps.validate_code_s(raw)
            normalized = ps.normalize_code_s(raw)
        except (ValueError, TypeError) as e:
            failures.append(f"{raw}: 不正なコード ({e})")
            continue
        try:
            ok = ps.exclude_from_universe(normalized, reason=reason)
        except (ValueError, TypeError) as e:
            failures.append(f"{normalized}: {e}")
            continue
        if ok:
            success.append(normalized)
        else:
            failures.append(f"{normalized}: 未登録または既に除外済み")

    if success:
        flash(f"{len(success)} 件をユニバースから除外しました ({', '.join(success)})", "info")
    if failures:
        flash("除外できなかったコードがあります: " + " / ".join(failures), "error")
    # issue #221: 詳細モーダルからの単一除外 (return_to=detail + return_code_s) は
    # 同じ詳細ページに戻す。除外後は未登録扱いで表示されるため、操作結果が画面に反映される。
    return_code = (request.form.get("return_code_s") or "").strip()
    return _redirect_with_return_query(code_s=return_code or None)


@portfolio_bp.route("/portfolio/bulk-transition", methods=["POST"])
def bulk_transition():
    """表示中に選択した複数銘柄のステータスを一括変更する。

    フォーム: codes=<code1>&codes=<code2>... / new_status=<1保|2準|3監> /
           reason=<任意> / action_date=<任意> / return_query=<URLクエリ>
    部分成功許容。個別 transition と同じ ALLOWED_TRANSITIONS を使い、不可な銘柄だけ
    failure として報告する。
    """

    codes = [c.strip() for c in request.form.getlist("codes") if c and c.strip()]
    new_status = (request.form.get("new_status") or "").strip()
    reason = (request.form.get("reason") or "").strip()
    action_date = (request.form.get("action_date") or "").strip() or None

    if not codes:
        flash("変更対象が指定されていません", "error")
        return _redirect_with_return_query()
    if new_status not in ps.VALID_STATUSES:
        flash(f"不正なステータス: {new_status!r}", "error")
        return _redirect_with_return_query()

    success: list[str] = []
    unchanged: list[str] = []
    failures: list[str] = []
    for raw in codes:
        try:
            ps.validate_code_s(raw)
            normalized = ps.normalize_code_s(raw)
        except (ValueError, TypeError) as e:
            failures.append(f"{raw}: 不正なコード ({e})")
            continue

        before = ps.get_record(normalized)
        if before is None:
            failures.append(f"{normalized}: 未登録")
            continue

        old_status = before.get("status")
        try:
            ps.transition_status(
                normalized,
                new_status,
                reason=reason,
                action_date=action_date,
            )
        except (ValueError, TypeError, KeyError) as e:
            failures.append(f"{normalized}: {e}")
            continue

        if old_status == new_status:
            unchanged.append(normalized)
        else:
            success.append(normalized)

    if success:
        new_label = STATUS_VALUE_TO_LABEL.get(new_status, new_status)
        flash(f"{len(success)} 件のステータスを {new_label} に変更しました ({', '.join(success)})", "info")
    if unchanged:
        flash(f"{len(unchanged)} 件は既に同じステータスです ({', '.join(unchanged)})", "info")
    if failures:
        flash("変更できなかったコードがあります: " + " / ".join(failures), "error")
    return _redirect_with_return_query()


@portfolio_bp.route("/portfolio/<code_s>/transition", methods=["POST"])
def transition(code_s: str):
    """ステータス変更 (1保→2準 は内部で「売却」種別として記録)。

    portfolio_shelve.transition_status のバリデーションに任せる。
    同一遷移は no-op (Phase 3a 仕様)、不正遷移は ValueError。

    issue #269: form に qty が含まれていて new_status=1保 のとき、
    ステータス遷移と合わせて保有株数 (qty) も更新する。qty 更新は
    action_log を残さない (portfolio_shelve.update_qty の仕様)。
    """

    new_status = (request.form.get("new_status") or "").strip()
    reason = (request.form.get("reason") or "").strip()
    action_date = (request.form.get("action_date") or "").strip() or None
    # issue #363: 新規1保遷移時のエントリー宣言 (売買戦略を必須化)
    trade_idea = (request.form.get("trade_idea") or "").strip()

    # issue #269: qty は任意。空文字/欠落は None (qty 変更なし)、
    # 整数パース失敗・負数は error flash で reject。
    qty_raw = (request.form.get("qty") or "").strip()
    qty: Optional[int] = None
    if qty_raw:
        try:
            qty = int(qty_raw)
        except ValueError:
            flash(f"不正な株数: {qty_raw!r} (整数で入力してください)", "error")
            return _redirect_with_return_query(code_s=code_s)
        if qty < 0:
            flash(f"不正な株数: {qty} (0 以上で入力してください)", "error")
            return _redirect_with_return_query(code_s=code_s)

    try:
        ps.validate_code_s(code_s)
    except (ValueError, TypeError) as e:
        flash(f"不正な銘柄コード: {e}", "error")
        return _redirect_with_return_query(code_s=code_s)

    if new_status not in ps.VALID_STATUSES:
        flash(f"不正なステータス: {new_status!r}", "error")
        return _redirect_with_return_query(code_s=code_s)

    try:
        before = ps.get_record(code_s)
        old_status = (before or {}).get("status")
        # issue #363: 新規1保遷移 (非1保→1保) は売買戦略の宣言を必須にする。
        # 未分類のまま保有にできると出口ルール未宣言のポジションが生まれるため入口で弾く。
        is_new_hold = new_status == "1保" and old_status != "1保"
        if is_new_hold:
            if not trade_idea:
                flash("売買戦略を選択してください（未分類のまま保有にはできません）", "error")
                return _redirect_with_return_query(code_s=code_s)
            # 未シード環境でも transition POST 単体でバリデーションが成立するようシード (冪等)
            ps.seed_trade_ideas()
            # 戦略を先に保存 → 成功後に遷移。この順序なら戦略保存失敗時は元ステータスのままで
            # 「1保かつ未分類」の中間状態が生まれない。マスター未登録値は update_memo が ValueError で弾く。
            ps.update_memo(code_s, {"trade_idea": trade_idea}, effective_date=action_date,
                           reason=reason)
        ps.transition_status(code_s, new_status, reason=reason, action_date=action_date, qty=qty if new_status == "1保" else None)
        # issue #269: 1保 のときだけ qty を反映する (他ステータスでは無視)
        # log_action=False は「非1保 → 1保」の遷移時のみ（IN株数は遷移ログに記録済み）
        # 既に1保の状態で株数のみ変更する場合は log_action=True のまま株数変更ログを残す
        if new_status == "1保" and qty is not None:
            ps.update_qty(code_s, qty, reason=reason, action_date=action_date, log_action=not is_new_hold)
    except KeyError as e:
        flash(f"レコード未登録: {e}", "error")
        return _redirect_with_return_query(code_s=code_s)
    except (ValueError, TypeError) as e:
        flash(str(e), "error")
        return _redirect_with_return_query(code_s=code_s)

    normalized = ps.normalize_code_s(code_s)
    old_label = STATUS_VALUE_TO_LABEL.get(old_status, old_status)
    new_label = STATUS_VALUE_TO_LABEL.get(new_status, new_status)
    if old_status == new_status:
        _flash_stock_info(normalized, f" のステータスは {new_label} のままです")
    else:
        _flash_stock_info(normalized, f" のステータスを {old_label} から {new_label} に変更しました")
    return _redirect_with_return_query(code_s=code_s)


def _extract_memo_fields_from_form(form) -> dict:
    """request.form から MEMO_FIELDS に該当するキーのみを抽出する。

    部分更新セマンティクス (codex P1 対応):
    - キー自体が form に含まれない → 該当フィールドは fields に入れない (現行値据え置き)
    - キーは含まれるが値が "" → 該当フィールドは "" として扱う (メモ削除の意図)
    したがって `form.get(field, "")` で埋めるのは不可。

    抽出した値は textarea の改行 (\\r\\n / \\r) を \\n に正規化し、前後 strip する。
    MEMO_FIELDS 外のキーは無視 (form に紛れ込んでも reject しない)。

    issue #187: gyoutai_themes は `gyoutai_themes_0`, `gyoutai_themes_1` の
    スロット形式で受信し、空文字スロットを除去した list[str] に集約する。
    """
    fields = {}
    for field in ps.MEMO_FIELDS:
        if field in ps.MEMO_LIST_FIELDS:
            continue  # list 系はスロット展開ロジックで別途処理
        if field not in form:
            continue
        raw = form[field] or ""
        normalized = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
        fields[field] = normalized

    # gyoutai_themes_0, gyoutai_themes_1 をスロット展開して list 化 (issue #187)
    themes_slot_keys = [
        f"gyoutai_themes_{i}" for i in range(ps.GYOUTAI_THEMES_MAX_SLOTS)
    ]
    if any(k in form for k in themes_slot_keys):
        themes: list = []
        for k in themes_slot_keys:
            if k not in form:
                continue
            v = (form[k] or "").strip()
            if v:
                themes.append(v)
        fields["gyoutai_themes"] = themes

    stage_keys = ("stage_s", "stage_t")
    if any(k in form for k in stage_keys):
        stage_s = (form.get("stage_s") or "").strip()
        stage_t = (form.get("stage_t") or "").strip()
        fields["stage"] = _compose_stage_value(stage_s, stage_t)

    chart_keys = ("chart_style", "chart_state")
    if any(k in form for k in chart_keys):
        chart_style = (form.get("chart_style") or "").strip()
        chart_state = (form.get("chart_state") or "").strip()
        fields["jukyu_chart"] = _compose_chart_value(chart_style, chart_state)

    return fields


def _is_ajax_request() -> bool:
    """AJAX リクエストかを判定する (issue #177 inline 編集対応)。

    fetch() からの呼び出しは X-Requested-With ヘッダ or JSON Accept で識別する。
    """
    return (
        request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.accept_mimetypes.best == "application/json"
    )


@portfolio_bp.route("/portfolio/<code_s>/memo", methods=["POST"])
def update_memo(code_s: str):
    """memo を部分更新する (issue #175 / #177 inline 編集対応)。

    フォームから送られた MEMO_FIELDS のキーのみを対象に部分更新する。
    送られなかったキーは現行値据え置き。空文字を明示送信した場合はメモ削除扱い。

    AJAX リクエスト時は JSON で結果を返す (issue #177): {ok, code_s, fields}
    通常 form 送信時は flash + redirect (既存 issue #175 挙動)。
    """
    is_ajax = _is_ajax_request()

    try:
        ps.validate_code_s(code_s)
    except (ValueError, TypeError) as e:
        if is_ajax:
            return jsonify({"ok": False, "error": f"不正な銘柄コード: {e}"}), 400
        flash(f"不正な銘柄コード: {e}", "error")
        # issue #205: code_s を渡し、return_to=detail なら詳細ページへ戻す
        return _redirect_with_return_query(code_s=code_s)

    fields = _extract_memo_fields_from_form(request.form)
    # issue #580: ステージを明示保存したときは、その時点の LLM 判定 ('<stage>@<week>') を上書きの基準として残す。
    # 空 (—) に戻したとき、または LLM と完全に同じ値を選び直したときは上書きを解除する。
    if "stage" in fields and "stage_override_llm" not in request.form:
        if fields["stage"]:
            import stage_llm
            latest_llm = ps.latest_stage_llm_map().get(ps.normalize_code_s(code_s))
            llm_stage = (latest_llm or {}).get("stage") or ""
            fields["stage_override_llm"] = "" if fields["stage"] == llm_stage else stage_llm.override_anchor(latest_llm)
        else:
            fields["stage_override_llm"] = ""

    try:
        # reason は戦略の変更履歴に残す (issue #492)。保有中の戦略変更で画面が聞く
        ps.update_memo(code_s, fields, reason=(request.form.get("reason") or "").strip())
    except KeyError:
        msg = f"{code_s} は portfolio_shelve に未登録です"
        if is_ajax:
            return jsonify({"ok": False, "error": msg}), 404
        flash(msg, "error")
        return _redirect_with_return_query(code_s=code_s)
    except (ValueError, TypeError) as e:
        if is_ajax:
            return jsonify({"ok": False, "error": str(e)}), 400
        flash(str(e), "error")
        return _redirect_with_return_query(code_s=code_s)

    if is_ajax:
        # 保存後の row を再構築して、更新済みフィールドと styles を返す
        # (codex P2 対応: inline 編集後にクライアント側で色を即時更新するため)
        rec = ps.get_record(code_s) or {}
        body = {"ok": True, "code_s": code_s, "fields": fields}
        if rec:
            rows = list_portfolio_with_indicators([rec])
            if rows:
                row = rows[0]
                body["styles"] = row.get("styles") or {}
                # 表示文字列も返す (更新日 / ステージ等の見た目同期に使う)
                eff_stage = row.get("effective_stage") or ""
                body["display"] = {
                    "last_research_update": row.get("effective_update_md") or "—",
                    "stage": eff_stage or "—",
                    "stage_struct": _parse_stage_value(eff_stage),
                    "stage_info": row.get("stage_info") or {},
                    "jukyu_chart": (row.get("memo") or {}).get("jukyu_chart") or "",
                    "gyoutai_theme": (row.get("memo") or {}).get("gyoutai_theme") or "",
                    "gyoutai_themes": list((row.get("memo") or {}).get("gyoutai_themes") or []),
                    # issue #327: ページ2列 (売買戦略 / IN理由 / 売買メモ) の
                    # inline 編集後の表示同期に使う
                    "trade_idea": (row.get("memo") or {}).get("trade_idea") or "",
                    "watch_in_reason": (row.get("memo") or {}).get("watch_in_reason") or "",
                    "takaichi_sensitivity": (row.get("memo") or {}).get("takaichi_sensitivity") or "",
                }
        return jsonify(body)
    _flash_stock_info(code_s, " のメモを保存しました")
    return _redirect_with_return_query(code_s=code_s)


@portfolio_bp.route("/portfolio/add", methods=["POST"])
def add():
    """銘柄を 3監 として新規追加する。除外済みコードを再投入したら復活する。

    挙動:
    - portfolio_shelve に未登録 → stocks_shelve 存在チェック → 新規追加
    - portfolio_shelve に excluded=True で存在 → 復活 (stocks_shelve チェック skip)
    - portfolio_shelve に excluded=False で存在 → 既登録扱い、ValueError flash
    """

    # 追加直後は監視リストを見たいので、return_query 未指定時のデフォルトは watch。
    code_s = (request.form.get("code_s") or "").strip()
    # issue #195: 詳細モーダルから理由を受け取れるように引数化。
    # 未送信フォーム (portfolio ダッシュボード追加) では空文字 → 従来の "WebApp 追加" にフォールバック。
    form_reason = (request.form.get("reason") or "").strip()
    reason = form_reason or "WebApp 追加"
    # issue #220: アクション日付 (YYYY-MM-DD)。未指定なら現在時刻。
    action_date = (request.form.get("action_date") or "").strip() or None
    if not code_s:
        flash("銘柄コードが空です", "error")
        return _redirect_with_return_query(default_status_query="watch")

    try:
        ps.validate_code_s(code_s)
    except (ValueError, TypeError) as e:
        flash(f"不正な銘柄コード: {e}", "error")
        return _redirect_with_return_query(default_status_query="watch")

    normalized = ps.normalize_code_s(code_s)

    # 既存レコード (除外済 含む) があれば stocks_shelve チェックを skip して復活パスへ。
    # 未登録コードのときのみ未知コード防衛を適用する。
    existing = ps.get_record(normalized)
    is_revival = bool(existing and existing.get("excluded", False))
    if existing is None:
        if not get_stock_data(normalized):
            flash(
                f"{normalized} は stocks_shelve に未登録のコードです。先に銘柄DBへの登録が必要です。",
                "error",
            )
            return _redirect_with_return_query(default_status_query="watch")

    try:
        # 復活は「復活」と記録する。フォームの理由 (#509 の発掘元など) があればそれも残す
        ps.add_to_watch(normalized, reason=form_reason if is_revival else reason,
                        action_date=action_date)
    except ValueError as e:
        flash(str(e), "error")
        return _redirect_with_return_query(default_status_query="watch", code_s=normalized)

    name_for_flash = resolve_stock_name(normalized)
    if is_revival:
        flash(f"{normalized} {name_for_flash} をユニバースに復活しました".rstrip(), "info")
    else:
        flash(f"{normalized} {name_for_flash} を監視に追加しました".rstrip(), "info")
    return _redirect_with_return_query(default_status_query="watch", code_s=normalized)


@portfolio_bp.route("/portfolio/status", methods=["POST"])
def set_status():
    """コード指定で保有/準保有/監視へ変更する。

    未登録コードは内部的に 3監 レコードを作ってから、選択された状態へ遷移する。
    これにより画面上の操作を「ユニバース追加」ではなく状態の指定に統一する。
    """

    code_s = (request.form.get("code_s") or "").strip()
    new_status = (request.form.get("new_status") or "").strip()
    reason = (request.form.get("reason") or "").strip() or "WebApp ステータス変更"
    trade_idea = (request.form.get("trade_idea") or "").strip()
    qty_raw = (request.form.get("qty") or "").strip()
    if new_status not in ps.VALID_STATUSES:
        flash(f"不正なステータス: {new_status!r}", "error")
        return _redirect_with_return_query()
    try:
        ps.validate_code_s(code_s)
    except (ValueError, TypeError) as e:
        flash(f"不正な銘柄コード: {e}", "error")
        return _redirect_with_return_query()
    normalized = ps.normalize_code_s(code_s)

    qty = None
    if new_status == "1保":
        try:
            qty = int(qty_raw)
        except ValueError:
            flash("保有に変更するには株数を整数で入力してください", "error")
            return _redirect_with_return_query()
        if qty < 0:
            flash("株数は 0 以上で入力してください", "error")
            return _redirect_with_return_query()

    record = ps.get_record(normalized)
    if record is None:
        if not get_stock_data(normalized):
            flash(f"{normalized} は stocks_shelve に未登録のコードです", "error")
            return _redirect_with_return_query()
        try:
            ps.add_to_watch(normalized, reason=reason)
        except ValueError as e:
            flash(str(e), "error")
            return _redirect_with_return_query()
        record = ps.get_record(normalized)
    elif record.get("excluded"):
        try:
            ps.add_to_watch(normalized, reason=reason)
        except ValueError as e:
            flash(str(e), "error")
            return _redirect_with_return_query()
        record = ps.get_record(normalized)

    old_status = (record or {}).get("status")
    try:
        if new_status == "1保" and old_status != "1保":
            if not trade_idea:
                flash("保有に変更するには売買戦略を選択してください", "error")
                return _redirect_with_return_query()
            ps.seed_trade_ideas()
            ps.update_memo(normalized, {"trade_idea": trade_idea}, reason=reason)
        ps.transition_status(normalized, new_status, reason=reason, qty=qty)
        if new_status == "1保" and qty is not None:
            ps.update_qty(normalized, qty, reason=reason, log_action=old_status == "1保")
    except (KeyError, ValueError, TypeError) as e:
        flash(str(e), "error")
        return _redirect_with_return_query()

    label = STATUS_VALUE_TO_LABEL[new_status]
    _flash_stock_info(normalized, f" のステータスを {label} に変更しました")
    return _redirect_with_return_query(
        default_status_query=STATUS_VALUE_TO_QUERY[new_status], code_s=normalized)


@portfolio_bp.route("/portfolio")
def dashboard():
    """フィルタ型ダッシュボード。

    URL クエリ:
      status:        hold / semi / watch のいずれか単一 (省略時=hold、空文字=全ステータス)
      gyoutai_theme: セクター名の完全一致 (省略時=全セクター)
                     指定時は status を無視して全銘柄から該当セクターを抽出。
      sort:          position / rank / gyoutai / rating
                     (省略時=hold/all は position、semi/watch は rank)
    `page` パラメータは silent に無視 (旧 URL 互換)。
    """
    active_status = _parse_status_filter(request.args)
    active_gyoutai_theme = _parse_gyoutai_theme(request.args)
    active_sort = _parse_sort_key(request.args, active_status)

    # 表示・件数カウントは除外を弾いた visible_records を使う。
    all_records_inc = ps.list_records(include_excluded=True)
    visible_records = [r for r in all_records_inc if not r.get("excluded", False)]

    # 件数 (フィルタ前): hold/semi/watch ごとに常に出す (status select の option ラベル用)
    counts = {q: 0 for q, _, _ in STATUS_CHOICES}
    for r in visible_records:
        st = r.get("status")
        if st in STATUS_VALUE_TO_QUERY:
            counts[STATUS_VALUE_TO_QUERY[st]] += 1

    # issue #215: gyoutai_theme 指定時は status 無視でセクター完全一致のレコードのみ。
    # 未指定時は status フィルタ (None なら全件)。
    if active_gyoutai_theme:
        filtered_records = [
            r for r in visible_records
            if active_gyoutai_theme in ((r.get("memo") or {}).get("gyoutai_themes") or [])
        ]
    elif active_status is None:
        filtered_records = visible_records
    else:
        filtered_records = [r for r in visible_records if r.get("status") == active_status]
    rows = list_portfolio_with_indicators(filtered_records, sort_key=active_sort)

    # 行ごとに遷移先を埋める。
    for row in rows:
        row["transitions"] = (
            _allowed_transitions_from(row.get("status", ""))
        )
        row["memo"] = _augment_stage_chart_meta(dict(row.get("memo") or {}), row.get("effective_stage"))

    # 一括変更モードは表示行があるとき有効
    delete_mode_allowed = bool(rows)

    # POST → リダイレクトの戻り先として使う現状クエリ (status/gyoutai_theme)
    preserve_all_status = "status" in request.args and active_status is None
    return_query = _build_query_string(
        active_status,
        active_gyoutai_theme,
        active_sort,
        include_empty_status=preserve_all_status,
    )
    # テンプレートで select の selected 判定に使う、active_status の query 形式 (例: "hold")
    active_status_query = (
        STATUS_VALUE_TO_QUERY[active_status] if active_status in STATUS_VALUE_TO_QUERY else ""
    )

    # issue #282: テーママスターから候補を取得 (フィルタ select / 入力 select 兼用)
    theme_master = ps.list_themes()

    sort_urls = {
        k: "?" + _build_query_string(
            active_status,
            active_gyoutai_theme,
            k,
            include_empty_status=preserve_all_status,
        )
        for k in (
            "position", "rank", "gyoutai", "rating", "rs",
            "rs_change_1d", "rs_change_5d", "rs_change_20d", "stage",
        )
    }
    rs_change_sort_cycle = {
        "rs_change_1d": sort_urls["rs_change_5d"],
        "rs_change_5d": sort_urls["rs_change_20d"],
        "rs_change_20d": sort_urls["rs_change_1d"],
    }
    rs_change_sort_url = rs_change_sort_cycle.get(active_sort, sort_urls["rs_change_1d"])

    # 保有サマリーの「株数基準日」(qty_as_of) 算出に使う。件数はごく少数 (最大4件)。
    position_sources = ps.list_position_sources()

    # 保有フィルタ表示時のみ、運用総額と保有株数の基準日を集計。
    # gyoutai_theme 指定時は表の行 (rows) がテーマで絞り込まれるが、運用比率ガイドは
    # ポートフォリオ全体の話なので、絞り込みの影響を受けない全保有から集計する
    # (PR #423 レビュー指摘: rows から集計するとテーマ別の一部保有しか見えず、
    # 実際より低い比率やノーポジ判定を表示してしまう)。summarize_hold_positions は
    # 日次ログ (exposure_guide) が使うものと同じ集計関数で、表示とログの数値を
    # 一致させる意味もある。
    hold_summary = None
    if active_status == "1保":
        hold_totals = summarize_hold_positions()
        total_position_value = hold_totals["total_value"]
        cat_values = hold_totals["category_values"]
        breakdown = [
            {
                "category": cat,
                "man": int(round(val / 10000)),
                "ratio": round(val / total_position_value * 100, 1)
                if total_position_value else 0.0,
            }
            for cat, val in cat_values.items()
        ]
        import exposure_guide

        margin_state = exposure_guide.build_margin_state()
        exposure, exposure_note = _build_exposure_summary(margin_state, hold_summary=hold_totals)
        hold_summary = {
            "total_man": int(round(total_position_value / 10000)),
            # 保有株数の真実源は証券会社CSVなので、手動更新時刻ではなく
            # 取込済み position_source の最新 as_of (残高基準日) を出す
            "qty_as_of": max(
                (s["as_of"] for s in position_sources if s.get("as_of")),
                default=None,
            ),
            "breakdown": breakdown,
            # issue #593: 今週の目標の倍率と運用総額の適正エリア
            "exposure": exposure,
            "exposure_note": exposure_note,
            # issue #527: 楽天・SBI の推定維持率
            "margin": margin_state,
            "emotion": exposure_guide.read_emotion(),
        }

    # issue #363: 遷移モーダルの戦略 select に選択肢を出すため、未シード環境ではシード (冪等)
    ps.seed_trade_ideas()
    trade_idea_master = ps.list_trade_ideas()

    return render_template(
        "portfolio_list.html",
        status_choices=STATUS_CHOICES,
        active_status_query=active_status_query,
        active_gyoutai_theme=active_gyoutai_theme or "",
        active_sort=active_sort,
        default_sort=_default_sort_key_for_status(active_status),
        sort_urls=sort_urls,
        rs_change_sort_url=rs_change_sort_url,
        counts=counts,
        rows=rows,
        total=len(rows),
        return_query=return_query,
        emotion_choices=me.EMOTION_CHOICES,
        delete_mode_allowed=delete_mode_allowed,
        status_label=STATUS_VALUE_TO_LABEL,
        theme_master=theme_master,
        gyoutai_themes_max_slots=ps.GYOUTAI_THEMES_MAX_SLOTS,
        trade_idea_options=[t["name"] for t in trade_idea_master],
        trade_idea_descriptions={t["name"]: t["description"] for t in trade_idea_master},
        stop_dialog_strategies=stop_dialog_strategies(trade_idea_master),  # issue #560
        lesson_scenes=lessons_by_scene(load_lessons()),  # issue #591
        stage_options=ps.STAGE_OPTIONS,
        stage_t_options=ps.STAGE_T_OPTIONS,
        chart_style_options=ps.CHART_STYLE_OPTIONS,
        chart_state_options=ps.CHART_STATE_OPTIONS,
        monthly_tag_descriptions=MONTHLY_TAG_DESCRIPTIONS,
        tag_descriptions=TAG_DESCRIPTIONS,
        signal_descriptions=SIGNAL_DESCRIPTIONS,
        hold_summary=hold_summary,
    )


@portfolio_bp.route("/portfolio/charts")
def charts():
    """チャート一覧確認モード (左右2銘柄の自前の週足、issue #231・#585)。

    /portfolio と同じ status / gyoutai_theme フィルタで銘柄を抽出し、
    業態順に並べた全件をテンプレートへ渡す。ページ送り・足切替は
    クライアント側 JS が担当する (サーバー往復なし)。並び順は issue 仕様で
    「portfolio 一覧と同じ順番固定」= 業態順なので sort は受け取らず gyoutai 固定。
    """
    active_status = _parse_status_filter(request.args)
    active_gyoutai_theme = _parse_gyoutai_theme(request.args)

    all_records_inc = ps.list_records(include_excluded=True)
    visible_records = [r for r in all_records_inc if not r.get("excluded", False)]

    # フィルタ抽出は dashboard() と同じ規則 (issue #215): gyoutai_theme 指定時は
    # status 無視で完全一致、未指定かつ status None なら全件、それ以外は status 一致。
    # codes (カンマ区切り) 指定時は status・テーマより優先してその銘柄だけを、渡された順に出す。
    # トップの「今日のアクション」から、行に出ている銘柄だけを見に来るため。status は戻るリンク用
    codes = [c for c in request.args.get("codes", "").split(",") if c]
    if codes:
        filtered_records = [r for r in visible_records if r["code_s"] in codes]
    elif active_gyoutai_theme:
        filtered_records = [
            r for r in visible_records
            if active_gyoutai_theme in ((r.get("memo") or {}).get("gyoutai_themes") or [])
        ]
    elif active_status is None:
        filtered_records = visible_records
    else:
        filtered_records = [r for r in visible_records if r.get("status") == active_status]
    rows = list_portfolio_with_indicators(filtered_records, sort_key="gyoutai")
    if codes:
        rows.sort(key=lambda r: codes.index(r["code_s"]))

    # iframe 表示に必要な最小キーのみ JSON 化して渡す。
    # stage / 更新日 / 需給チャートはチャートページ上での inline 編集の初期値。
    stocks = [
        {
            "code_s": r["code_s"],
            "stock_name": r.get("stock_name") or "",
            "stage": r.get("effective_stage") or "",
            "last_research_update": r.get("effective_update_md") or "",
            "last_research_update_style": (r.get("styles") or {}).get("last_research_update") or "",
            "jukyu_chart": (r.get("memo") or {}).get("jukyu_chart") or "",
            "stage_struct": _parse_stage_value(r.get("effective_stage") or ""),
            "jukyu_chart_struct": _parse_chart_value((r.get("memo") or {}).get("jukyu_chart") or ""),
            "tags": r.get("tags") or "",
            "tags_tooltip": r.get("tags_tooltip") or "",
            "stage_info": r.get("stage_info") or {},
        }
        for r in rows
    ]
    active_status_query = (
        STATUS_VALUE_TO_QUERY[active_status] if active_status in STATUS_VALUE_TO_QUERY else ""
    )
    return render_template(
        "portfolio_charts.html",
        stocks=stocks,
        total=len(stocks),
        active_status_query=active_status_query,
        active_gyoutai_theme=active_gyoutai_theme or "",
        stage_options=ps.STAGE_OPTIONS,
        stage_t_options=ps.STAGE_T_OPTIONS,
        chart_style_options=ps.CHART_STYLE_OPTIONS,
        chart_state_options=ps.CHART_STATE_OPTIONS,
        monthly_tag_descriptions=MONTHLY_TAG_DESCRIPTIONS,
    )


@portfolio_bp.route("/portfolio/charts/weekly/<code_s>")
def charts_weekly(code_s):
    """チャート一覧の1銘柄分の自前の週足 (SVG と凡例用の JSON の HTML 断片、issue #585)。

    描けないときも 200 で説明文を返す (/trade-history/chart と同じ扱い)。
    コードはキャッシュのファイル名に使うので形を確かめる。
    """
    from webapp.weekly_chart import build_weekly_chart_data, render_weekly_chart_html

    if not re.fullmatch(r"[0-9][0-9A-Z]{3}", code_s):
        abort(404)
    data = build_weekly_chart_data(code_s)
    if data is None:
        return render_weekly_chart_html(None)

    llm = ps.latest_stage_llm_map().get(code_s)
    if llm and llm.get("stage") and llm.get("week"):
        data["stage_llm"] = llm

    record = ps.get_record(code_s) or {}
    strategy = (record.get("memo") or {}).get("trade_idea")
    if record.get("status") in ("1保", "2準") and strategy:
        from webapp.action_queue import recent_ma_recovery

        rule = next((idea.get("exit_rule") for idea in ps.list_trade_ideas()
                     if idea.get("name") == strategy), None)
        state = ps.list_exit_alert_states().get(code_s)
        data["recovery"] = recent_ma_recovery(record, rule, state, get_price_day(datetime.datetime.now()))
    return render_weekly_chart_html(data)


@portfolio_bp.route("/portfolio/shikiho")
def shikiho_page():
    """四季報コメント順次更新ページ (issue #313)。

    /portfolio/charts と同じ status / gyoutai_theme フィルタ・業態順で銘柄を抽出し、
    四季報フォーム1セットをクライアント側で銘柄切替する。四季報本体は切替時に
    都度 AJAX 取得 (GET /portfolio/shikiho/<code_s>/data) するため、ここでは
    銘柄リストと「今号入力済みか」フラグだけを渡す。research 未登録銘柄は
    保存 (save_shikiho) が失敗するため対象から除外する。
    """
    active_status = _parse_status_filter(request.args)
    active_gyoutai_theme = _parse_gyoutai_theme(request.args)

    # 銘柄抽出は charts() と同一規則 (issue #215 フィルタ)。
    all_records_inc = ps.list_records(include_excluded=True)
    visible_records = [r for r in all_records_inc if not r.get("excluded", False)]

    if active_gyoutai_theme:
        filtered_records = [
            r for r in visible_records
            if active_gyoutai_theme in ((r.get("memo") or {}).get("gyoutai_themes") or [])
        ]
    elif active_status is None:
        filtered_records = visible_records
    else:
        filtered_records = [r for r in visible_records if r.get("status") == active_status]
    rows = list_portfolio_with_indicators(filtered_records, sort_key="gyoutai")

    current_period = research_shelve.current_shikiho_period()
    # research 全件を1回の open で dict 化 (318銘柄ぶんの open/close を回避)。
    all_research = {r["code_s"]: r for r in research_shelve.list_research_records()}

    stocks = []
    done_count = 0
    for r in rows:
        code_s = r["code_s"]
        rec = all_research.get(code_s)
        if rec is None:
            continue  # research 未登録は save_shikiho が失敗するため対象外
        has_current = research_shelve.has_shikiho_comment(rec, current_period)
        if has_current:
            done_count += 1
        stocks.append({
            "code_s": code_s,
            "stock_name": r.get("stock_name") or "",
            "has_current": has_current,
        })

    active_status_query = (
        STATUS_VALUE_TO_QUERY[active_status] if active_status in STATUS_VALUE_TO_QUERY else ""
    )
    return render_template(
        "portfolio_shikiho.html",
        stocks=stocks,
        total=len(stocks),
        done_count=done_count,
        current_period=current_period,
        active_status_query=active_status_query,
        active_gyoutai_theme=active_gyoutai_theme or "",
    )


@portfolio_bp.route("/portfolio/shikiho/<code_s>/data")
def shikiho_data(code_s):
    """四季報順次更新ページの1銘柄ぶん軽量データ (issue #313)。

    overview + shikiho_comments (降順) を JSON で返す。get_research_record() は
    正規化済みを返すので _normalize は不要。get_research_detail() は post_price_changes
    バックフィル等が走るため使わない。shikiho_page が未登録を除外するため通常
    404 には到達しないが、防御的に残す。
    """
    rec = research_shelve.get_research_record(code_s)
    if rec is None:
        return jsonify({"ok": False, "error": "not found"}), 404
    comments = research_shelve.sort_shikiho_comments_desc(rec.get("shikiho_comments") or [])
    gyoseki = rec.get("shikiho_gyoseki")
    return jsonify({
        "ok": True,
        "overview": rec.get("overview") or "",
        "shikiho_comments": [
            {"period": c.get("period") or "", "comment": c.get("comment") or ""}
            for c in comments
        ],
        # issue #346: 業績予想は貼り付け原文 (再編集用) と整形済み (プレビュー用) を返す
        "shikiho_gyoseki_raw": (gyoseki or {}).get("raw_text") or "",
        "shikiho_gyoseki": gyoseki,
    })


# ===========================================
# セクター別 RS サマリー (issue #283)
# ===========================================

# 許可 sort_key は helper のマッピング (真実の源) から導出する
THEME_SUMMARY_SORT_KEYS = set(THEME_SUMMARY_SORT_FIELDS)
DEFAULT_THEME_SUMMARY_SORT = "rank"


@portfolio_bp.route("/portfolio/themes/summary", methods=["GET"])
def theme_summary():
    """セクター別 RS サマリー (閲覧専用、issue #283)。

    手動付けしたセクター (memo.gyoutai_themes) でユニバースをグルーピングし、
    momentum_pt (中長期) と rs_line 移動平均乖離オシレーター (短期の勢い) を集約表示する。

    URL クエリ:
      sort: rank / momentum / dev_1d / dev_a / dev_b (省略時=rank、issue #531)
    """
    sort_key = (request.args.get("sort") or "").strip()
    if sort_key not in THEME_SUMMARY_SORT_KEYS:
        sort_key = DEFAULT_THEME_SUMMARY_SORT

    snapshots = ps.load_theme_rank_snapshots()
    themes = build_portfolio_theme_summary(sort_key=sort_key, snapshots=snapshots)
    # RS × 買いの優勢 (TMF) の4区分の図 (issue #616)
    rotation_svg = build_sector_rotation_svg(themes, snapshots, get_price_day(datetime.datetime.today()))
    total_members = sum(t["member_count"] for t in themes)

    sort_urls = {
        k: url_for("portfolio.theme_summary", sort=k)
        for k in THEME_SUMMARY_SORT_KEYS
    }
    return render_template(
        "portfolio_theme_summary.html",
        themes=themes,
        total_members=total_members,
        rotation_svg=rotation_svg,
        active_sort=sort_key,
        sort_urls=sort_urls,
    )


# ===========================================
# テーママスター編集 (issue #282)
# ===========================================

@portfolio_bp.route("/portfolio/themes", methods=["GET"])
def themes_index():
    """テーママスター一覧・編集画面を表示する。"""
    themes = ps.list_themes()
    usage = ps.count_theme_usage()
    return render_template(
        "portfolio_themes.html",
        themes=themes,
        usage=usage,
        theme_name_max_len=ps.THEME_NAME_MAX_LEN,
    )


@portfolio_bp.route("/portfolio/themes/create", methods=["POST"])
def themes_create():
    """テーマを新規作成して /portfolio/themes に戻る (PRG)。"""
    name = (request.form.get("name") or "").strip()
    description = (request.form.get("description") or "").strip()
    try:
        ps.create_theme(name, description)
    except (ValueError, TypeError) as e:
        flash(str(e), "error")
        return redirect(url_for("portfolio.themes_index"))
    flash(f"セクター「{name}」を作成しました", "info")
    return redirect(url_for("portfolio.themes_index"))


@portfolio_bp.route("/portfolio/themes/<name>/update", methods=["POST"])
def themes_update(name: str):
    """テーマのリネーム / 説明文編集。

    フォームは name + description の両方を常に送る (portfolio_themes.html は
    edit 開始時に両 input を同時に表示する設計)。よって description フィールドが
    POST に含まれている場合は空文字でも意図的なクリアとして上書きする。
    """
    new_name = (request.form.get("name") or "").strip()
    description = request.form.get("description")
    try:
        ps.update_theme(
            name,
            new_name=new_name if new_name and new_name != name else None,
            description=description if description is not None else None,
        )
    except KeyError:
        flash(f"セクター「{name}」が見つかりません", "error")
        return redirect(url_for("portfolio.themes_index"))
    except (ValueError, TypeError) as e:
        flash(str(e), "error")
        return redirect(url_for("portfolio.themes_index"))
    if new_name and new_name != name:
        flash(f"セクターを「{name}」→「{new_name}」にリネームしました", "info")
    else:
        flash(f"セクター「{name}」を更新しました", "info")
    return redirect(url_for("portfolio.themes_index"))


@portfolio_bp.route("/portfolio/themes/<name>/delete", methods=["POST"])
def themes_delete(name: str):
    """テーマを削除し、全銘柄から除去する。"""
    try:
        affected = ps.delete_theme(name)
    except KeyError:
        flash(f"セクター「{name}」が見つかりません", "error")
        return redirect(url_for("portfolio.themes_index"))
    except (ValueError, TypeError) as e:
        flash(str(e), "error")
        return redirect(url_for("portfolio.themes_index"))
    flash(
        f"セクター「{name}」を削除しました (影響: {affected} 銘柄)",
        "info",
    )
    return redirect(url_for("portfolio.themes_index"))


# ===========================================
# 戦略マスター編集 (issue #335)
# ===========================================

def _exit_rule_from_form():
    """戦略マスター画面の出口ルール入力を shelve 用 dict に正規化する。"""
    ma_kind = (request.form.get("ma_kind") or "").strip() or None
    ma_window_raw = (request.form.get("ma_window") or "").strip()
    stop_loss_raw = (request.form.get("stop_loss_pct") or "").strip()
    try:
        ma_window = int(ma_window_raw) if ma_window_raw else None
        stop_loss_pct = float(stop_loss_raw) if stop_loss_raw else None
    except ValueError as e:
        raise ValueError("MA期間と損切り率は数値で入力してください") from e
    return {
        "ma_kind": ma_kind,
        "ma_window": ma_window,
        "stop_loss_pct": stop_loss_pct,
        "allow_dca_lower": request.form.get("allow_dca_lower") == "true",
    }

@portfolio_bp.route("/portfolio/strategies", methods=["GET"])
def strategies_index():
    """戦略マスター一覧・編集画面を表示する。初回アクセス時にシードを自動投入する。"""
    ps.seed_trade_ideas()
    strategies = ps.list_trade_ideas()
    usage = ps.count_trade_idea_usage()
    return render_template(
        "portfolio_strategies.html",
        strategies=strategies,
        usage=usage,
        strategy_name_max_len=ps.THEME_NAME_MAX_LEN,
        valid_time_horizons=ps.VALID_TIME_HORIZONS,
    )


@portfolio_bp.route("/portfolio/strategies/create", methods=["POST"])
def strategies_create():
    """戦略を新規作成して /portfolio/strategies に戻る (PRG)。"""
    name = (request.form.get("name") or "").strip()
    description = (request.form.get("description") or "").strip()
    time_horizon = (request.form.get("time_horizon") or "").strip()
    try:
        # over_earnings は既存DBとの後方互換のため保持するが、運用に未接続のためUIでは編集しない。
        ps.create_trade_idea(
            name, description, time_horizon,
            exit_rule=_exit_rule_from_form(),
        )
    except (ValueError, TypeError) as e:
        flash(str(e), "error")
        return redirect(url_for("portfolio.strategies_index"))
    flash(f"戦略「{name}」を作成しました", "info")
    return redirect(url_for("portfolio.strategies_index"))


@portfolio_bp.route("/portfolio/strategies/<name>/update", methods=["POST"])
def strategies_update(name: str):
    """戦略のリネーム / 説明文 / 時間軸 / 出口ルールを更新する。"""
    new_name = (request.form.get("name") or "").strip()
    description = request.form.get("description")
    time_horizon = request.form.get("time_horizon")
    try:
        updated = ps.update_trade_idea(
            name,
            new_name=new_name if new_name and new_name != name else None,
            description=description if description is not None else None,
            time_horizon=time_horizon if time_horizon is not None else None,
            # over_earnings は既存値を維持する（後方互換のみ。現行UIからは編集しない）。
            exit_rule=_exit_rule_from_form(),
        )
    except KeyError:
        flash(f"戦略「{name}」が見つかりません", "error")
        return redirect(url_for("portfolio.strategies_index"))
    except (ValueError, TypeError) as e:
        flash(str(e), "error")
        return redirect(url_for("portfolio.strategies_index"))
    if new_name and new_name != name:
        flash(f"戦略を「{name}」→「{new_name}」にリネームしました", "info")
    else:
        flash(f"戦略「{name}」を更新しました", "info")
    # 時間軸を変えると矛盾する seed ひもづけが未分類に戻る。件数を出さないと
    # 履歴の分類が黙って消えたように見えるので、消えたときだけ警告を足す (#419 レビュー)
    dropped = updated.get("dropped_seed_episodes") or 0
    if dropped:
        flash(
            f"時間軸の変更により、保有日数と矛盾する自動ひもづけ {dropped}件 を未分類に戻しました"
            "（手動で選んだものは維持されます）",
            "warning",
        )
    return redirect(url_for("portfolio.strategies_index"))


@portfolio_bp.route("/portfolio/strategies/<name>/delete", methods=["POST"])
def strategies_delete(name: str):
    """戦略を削除し、全銘柄の trade_idea を空にリセットする。"""
    try:
        affected = ps.delete_trade_idea(name)
    except KeyError:
        flash(f"戦略「{name}」が見つかりません", "error")
        return redirect(url_for("portfolio.strategies_index"))
    except (ValueError, TypeError) as e:
        flash(str(e), "error")
        return redirect(url_for("portfolio.strategies_index"))
    flash(
        f"戦略「{name}」を削除しました (影響: {affected} 銘柄)",
        "info",
    )
    return redirect(url_for("portfolio.strategies_index"))
