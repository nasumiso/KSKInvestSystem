"""売買履歴ページルート (issue #351, #357, #387)。

GET  /trade-history                          : 売買履歴/アクションログの2タブ表示
GET  /trade-history/reviews[/<year_month>]    : 保存済み月次レポートの閲覧
POST /trade-history/import                    : 楽天/SBI CSV をアップロード取込 (issue #387 4a)
POST /trade-history/import/quick              : ダウンロードフォルダ (MBA または ~/Downloads) の未取込CSVを自動取込
POST /trade-history/<code_s>/<int:seq>/review-memo : 振り返りメモを保存
     seq は売却ログまたは1保遷移ログの seq。どちらも review_memo に保存可能。
"""

import datetime
import glob
import hashlib
import os
import re
import shutil
import tempfile
import uuid

from flask import (
    Blueprint,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

import import_monex_fills as monex
import import_portfolio_csv as csv_import
import import_rakuten_fills as rakuten
import import_sbi_fills as sbi
import portfolio_shelve as ps
import trade_review
from ks_util import DATA_DIR
from webapp.helpers import _bulk_resolve_stock_names, build_episode_chart, kessan_note
from webapp.trade_episodes import (
    attach_lot_strategies,
    build_episode_for_key,
    build_fill_episodes,
    build_round_trips,
    build_stock_rollups,
    calc_trade_summary,
    count_orphan_strategies,
    episode_hold_days,
    fill_date_range_by_broker,
    lot_match_sells,
    summarize_by_strategy,
)

trade_history_bp = Blueprint("trade_history", __name__)

# 取込成功CSVの保存先 (取引履歴の原本置き場)。issue #387 4a
TRADE_HISTORY_DIR = os.path.join(DATA_DIR, "trade_history")
TRADE_HISTORY_DOWNLOADS_DIR = os.path.expanduser("~/Downloads")


@trade_history_bp.route("/trade-history/reviews", defaults={"year_month": None})
@trade_history_bp.route("/trade-history/reviews/<year_month>")
def review_reports(year_month):
    """保存済みの Markdown レポートだけを読む。月未指定時は最新月を表示する。"""
    from pathlib import Path

    review_dir = Path(trade_review.REVIEW_DIR)
    months = sorted((p.stem for p in review_dir.glob("*.md")
                     if re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", p.stem) and p.is_file()),
                    reverse=True)
    if year_month is not None and year_month not in months:
        abort(404)
    selected_month = year_month or (months[0] if months else None)
    report = (review_dir / f"{selected_month}.md").read_text(encoding="utf-8") if selected_month else ""
    # 保存済みの月にあとから付けた追補 (issue #566)。本レポートは書き換えず、下に並べる
    addendum_path = review_dir / f"{selected_month}.addendum.md"
    addendum = addendum_path.read_text(encoding="utf-8") if selected_month and addendum_path.is_file() else ""
    return render_template("trade_review.html", months=months,
                           selected_month=selected_month, report=report, addendum=addendum)


def _build_rows(ep: dict) -> list:
    """エピソードからサブ行リストを組み立てる。

    保有 → 株数変更（0個以上）→ 売却 の順に並べる。
    株数列: 保有=IN株数（"0 → N" 形式のログがあれば N、なければ空）、
            株数変更=変更後株数（→右辺）、売却=空。
    株数変更の理由列は issue #356 対応まで空欄。
    """
    rows = []

    qty_changes = ep.get("qty_changes", [])

    # IN時株数: 1保ログの qty を優先 (issue #357)、なければ株数変更ログの左辺で補填
    if ep.get("hold_qty") is not None:
        in_qty = str(ep["hold_qty"])
    elif qty_changes:
        first_reason = qty_changes[0].get("reason", "")
        in_qty = first_reason.split("→", 1)[0].strip() if "→" in first_reason else ""
    else:
        in_qty = ""

    rows.append({
        "kind":   "保有",
        "date":   ep["hold_date"],
        "qty":    in_qty,
        "price":  ep.get("hold_price"),
        "reason": ep["hold_reason"],
    })

    for qc in qty_changes:
        reason = qc.get("reason", "")
        before = ""
        after = ""
        if "→" in reason:
            before, after = [part.strip() for part in reason.split("→", 1)]
        before_qty = int(before) if before.isdigit() else None
        after_qty = qc.get("after_qty")
        if after_qty is None and after.isdigit():
            after_qty = int(after)
        if before_qty is None or after_qty is None:
            kind = "株数修正"
        elif after_qty > before_qty:
            kind = "買増"
        elif after_qty < before_qty:
            kind = "一部売却"
        else:
            kind = "株数修正"
        memo = qc.get("memo", "")
        rows.append({
            "kind":   kind,
            "date":   qc["date"],
            "qty":    after,
            "price":  qc.get("price"),
            "reason": memo,  # issue #356: 株数変更メモ（なければ空欄）
        })

    if ep["sell_date"]:
        sell_qty = ep.get("sell_qty")
        rows.append({
            "kind":   "売却",
            "date":   ep["sell_date"],
            "qty":    str(sell_qty) if sell_qty is not None else "",
            "price":  ep.get("sell_price"),
            "reason": ep["sell_reason"],
        })

    return rows


def _last_action_date(ep: dict) -> str:
    """エピソード内の最新アクション日 (保有/株数変更/売却の最大日付)。

    timestamp は売買日であり遡り入力があり得るため、末尾要素ではなく max で取る。
    """
    dates = [ep["hold_date"]]
    dates.extend(qc["date"] for qc in ep["qty_changes"])
    if ep["sell_date"]:
        dates.append(ep["sell_date"])
    return max(dates)


def _split_current_and_past_years(items, keep_open, current_year):
    """売買履歴の一覧を「初期表示分」と「年ごとの過去分」に分ける (issue #406)。

    エピソード数は増え続けるため、全件を初期HTMLに出すと描画コストが嵩む。
    今年の分と、`keep_open` が真のもの (保有中) を初期表示に残し、それ以外を
    最終約定年ごとにまとめて折りたたむ。保有中を年で畳まないのは、古い建玉が
    過去年に埋もれて見落とされるのを防ぐため。

    items は last_trade_date の降順に並んでいる前提 (build_fill_episodes /
    build_stock_rollups と同じ順序)。返り値もその順序を保つ。

    current_year は呼び出し側で1回だけ求めた値を渡す (1リクエスト内で年の基準が
    ずれると、年境界でアコーディオンとサマリーの年が食い違いうる)。

    Returns: (初期表示分, [(年, 件数分のリスト), ...] 年降順)
    """
    current, past_by_year = [], {}
    for item in items:
        year = (item["last_trade_date"] or "")[:4]
        if year >= current_year or keep_open(item):
            current.append(item)
        else:
            past_by_year.setdefault(year, []).append(item)
    past_years = sorted(past_by_year.items(), key=lambda x: x[0], reverse=True)
    return current, past_years


def _summarize_fill_episodes(episodes):
    """エピソード群から (エピソード単位サマリー, 銘柄単位サマリー) を返す。

    issue #398: split_suspect (分割・併合の疑いだが未換算) は残高・損益が誤っている
    可能性があるため、エピソード単位・銘柄単位のどちらの集計からも一貫して除外する。
    build_stock_rollups() 側も同じ方針で除外するが、ここでは母数のカウント
    (closed_count) も除外後で数えたいので先に絞ってから渡す。除外後に集約すれば
    実現損益・期待値はエピソード単位と厳密に一致する (calc_trade_summary が
    金額加重のためグループ化に依存しない)。
    """
    valid = [ep for ep in episodes if not ep.get("split_suspect")]
    pls = [ep["pl"] for ep in valid if ep["closed"] and ep["pl"]]
    # 実現損益 (total_pl) は年の売りで数えるので呼び出し側で付ける
    episode_part = {
        "summary": calc_trade_summary(pls),
        "priced_count": len(pls),
        "closed_count": sum(1 for ep in valid if ep["closed"]),
    }

    rollups = build_stock_rollups(valid)
    stock_pls = [r["pl"] for r in rollups if r["pl"]]
    # クローズ済みエピソードを1件以上持つ銘柄数。has_open (全エピソードのうち
    # 1件でも保有中があるか) とは独立: 6227 のように closed 12 + open 1 の
    # 混在銘柄は has_open=True だが、クローズ済みエピソードを持つのでここに含める。
    stock_part = {
        "summary": calc_trade_summary(stock_pls),
        "priced_count": len(stock_pls),
        "closed_count": sum(
            1 for r in rollups if any(ep["closed"] for ep in r["episodes"])
        ),
    }
    return episode_part, stock_part


@trade_history_bp.route("/trade-history")
def trade_history():
    """売買履歴ページ — 2タブ構成 (issue #387)。

    - 売買履歴タブ: 楽天CSVの実約定 (fill) を約定日降順で一覧
    - アクションログタブ: 手動記録の保有エピソードをサブ行展開で表示
    """
    all_logs = ps.list_action_logs()  # (code_s, seq) 昇順

    episodes = []
    open_episodes = {}  # code_s -> episode dict (未売却)

    for log in all_logs:
        code_s = log["code_s"]
        if log.get("status_to") == "1保":
            # 未クローズのまま再購入（異常系）は先に確定
            if code_s in open_episodes:
                episodes.append(open_episodes.pop(code_s))
            open_episodes[code_s] = {
                "code_s": code_s,
                "stock_name": "",
                "hold_date": log["timestamp"][:10],
                "sell_date": "",
                "hold_reason": log.get("reason", ""),
                "hold_qty": log.get("qty"),       # 1保遷移時のIN株数 (issue #357)
                "hold_price": log.get("price_proxy"),  # 保有開始日の終値プロキシ (issue #361)
                "sell_reason": "",
                "sell_qty": None,
                "sell_price": None,
                "memo_seq": log["seq"],           # 1保ログの seq（未売却時のメモ保存先）
                "hold_seq": log["seq"],           # 1保ログの seq（fill マッチ解決用、issue #360）
                "sell_seq": None,
                "review_memo": log.get("review_memo", ""),
                "qty_changes": [],
            }
        elif log.get("action_type") == "株数変更" and code_s in open_episodes:
            # reason 形式 "500 → 700 (メモ)" → 差分と括弧内メモを分離
            raw_reason = log.get("reason", "")
            diff = raw_reason.split("(")[0].strip()
            memo = ""
            if "(" in raw_reason and raw_reason.endswith(")"):
                memo = raw_reason[raw_reason.index("(") + 1:-1].strip()
            # 変更後株数 (右辺) を int パース。加重平均取得単価の計算に使う (issue #361)
            after_qty = None
            if "→" in diff:
                right = diff.split("→", 1)[1].strip()
                if right.isdigit():
                    after_qty = int(right)
            open_episodes[code_s]["qty_changes"].append({
                "date": log["timestamp"][:10],
                "reason": diff,
                "memo": memo,
                "price": log.get("price_proxy"),  # 株数変更日の終値プロキシ (issue #361)
                "after_qty": after_qty,
            })
        elif log.get("action_type") == "売却" and code_s in open_episodes:
            ep = open_episodes.pop(code_s)
            ep["sell_date"] = log["timestamp"][:10]
            ep["sell_reason"] = log.get("reason", "")
            ep["sell_qty"] = log.get("qty")       # 売却時の保有株数（旧ログは None）
            ep["sell_price"] = log.get("price_proxy")  # 売却日の終値プロキシ (issue #361)
            ep["sell_seq"] = log["seq"]
            ep["memo_seq"] = log["seq"]           # 売却済みはこちらがメモ保存先
            # 保有中に入力したメモを引き継ぐ
            # 売却ログの review_memo が None（未設定）のときのみ1保ログのメモを使う
            # 空文字（明示削除）はそのまま優先する
            sell_memo = log.get("review_memo")
            ep["review_memo"] = sell_memo if sell_memo is not None else ep.get("review_memo", "")
            episodes.append(ep)

    # 未売却（保有中）エピソードを追加
    episodes.extend(open_episodes.values())

    # エピソード内の最新アクション日 (売却 > 株数変更 > 保有) 降順
    episodes.sort(key=_last_action_date, reverse=True)

    # 銘柄名付与・サブ行組み立て (issue #361)
    # 成績サマリー・概算損益は fill 側 (売買履歴タブ) に一本化したため、
    # アクションログ側では計算しない (issue #387 Phase4b)。
    # 銘柄名は一括で引く (1件ずつ引くと銘柄数だけ stocks_shelve を開き直す)
    names = _bulk_resolve_stock_names([ep["code_s"] for ep in episodes])
    for ep in episodes:
        ep["stock_name"] = names.get(ep["code_s"], "")
        ep["rows"] = _build_rows(ep)
        ep["rowspan"] = len(ep["rows"])

    # 直近30件と過去ログに分割
    recent = episodes[:30]
    past = episodes[30:]

    # 過去ログを最新アクション年でグルーピング (ソート基準と揃える)
    past_by_year: dict[str, list] = {}
    for ep in past:
        year = _last_action_date(ep)[:4]
        past_by_year.setdefault(year, []).append(ep)
    # 年降順のリスト [(year, episodes), ...]
    past_years = sorted(past_by_year.items(), key=lambda x: x[0], reverse=True)

    # issue #387 Phase4b: 売買履歴タブ = fill 基準の建玉ラウンド・エピソード。
    # 成績サマリー (勝率/ペイオフ) はクローズ済みで損益算出できたエピソードから算出。
    fill_episodes = build_fill_episodes()

    # 往復行 (issue #421) は明細表示専用のため、共有の build_fill_episodes() ではなく
    # 描画側で付与する。ポートフォリオ画面や CLI・移行スクリプトも
    # build_fill_episodes() を呼ぶが、往復行は使わない。
    fill_strategies = ps.list_fill_strategies()
    kessan_cache: dict = {}
    for ep in fill_episodes:
        ep["round_trips"] = build_round_trips(ep)
        ep["show_chart"] = _show_episode_chart(ep, ep["round_trips"])
        # 建てロットの戦略 (issue #492 段階2)。エピソードの戦略と違う行に印を付ける
        attach_lot_strategies(ep, fill_strategies)
        # 現物は往復行の出口を手で選べる。その候補 (売り fill と、向けられている株数)
        if ep["kind"] == "現物" and not ep.get("split_suspect"):
            ep["lot_match_sells"] = lot_match_sells(ep)
        # 建て日・決済日が決算の何営業日前後か (issue #512)。近い約定だけ注記が付く
        for r in ep["round_trips"]:
            r["open_kessan"] = kessan_note(ep["code_s"], r.get("open_date"), kessan_cache)
            r["close_kessan"] = kessan_note(ep["code_s"], r.get("close_date"), kessan_cache)

    # 年の基準はこの1箇所で決め、サマリーとアコーディオンで共有する。
    current_year = datetime.datetime.now(ps.JST).strftime("%Y")

    # 成績サマリーを年単位で出す。年は last_trade_date の年 = 手仕舞い年
    # (クローズ済みエピソードでは最終約定日が決済日)。「その年に決済した取引の成績」
    # になる。母数はクローズ済みのみなので保有中エピソードはどの年にも入らない。
    eps_by_year: dict[str, list] = {}
    for ep in fill_episodes:
        if not ep["closed"]:
            continue
        year = (ep["last_trade_date"] or "")[:4]
        if year:
            eps_by_year.setdefault(year, []).append(ep)

    # 粒度ごとに [(年, サマリー), ...] 年降順。テンプレート側でどちらを描くか
    # 分岐させず、そのまま同じマクロに渡せる形にしておく。
    episode_summary_years, stock_summary_years = [], []
    # 今年の欄には、いま保有している分すべての含み損益を添える (保有中の行の含み損益の合計)。
    # 過去の年は年末時点の含み損益の記録が無いので出さない。
    open_pls = [ep["open_pl"] for ep in fill_episodes
                if not ep["closed"] and not ep.get("split_suspect") and ep.get("open_pl")]
    unrealized = {
        "total": sum(op["unrealized"] for op in open_pls if op["unrealized"] is not None),
        "missing": sum(1 for op in open_pls if op["unrealized"] is None),
    }
    # 実現損益はその年の売りで確定した分 (往復行の決済日の年、部分売りを含む)。
    # エピソードの損益で数えると、前年の部分売りが決済年に入り、保有中の部分売りが
    # どの年にも入らない。勝率・期待値は従来どおりクローズ済みエピソードで数える。
    realized_by_year: dict[str, float] = {}
    for ep in fill_episodes:
        if ep.get("split_suspect"):
            continue
        for r in ep["round_trips"]:
            if r["closed"] and r["pl"] is not None and r["close_date"]:
                year = r["close_date"][:4]
                realized_by_year[year] = realized_by_year.get(year, 0) + r["pl"]
    for year in sorted(eps_by_year, reverse=True):
        ep_part, stock_part = _summarize_fill_episodes(eps_by_year[year])
        ep_part["total_pl"] = stock_part["total_pl"] = realized_by_year.get(year, 0)
        if year == current_year:
            ep_part["unrealized"] = stock_part["unrealized"] = unrealized
        episode_summary_years.append((year, ep_part))
        stock_summary_years.append((year, stock_part))

    # 初期選択年は今年。今年の決済がまだ無ければ最新年にフォールバックする
    # (年初など、今年の決済ゼロで空サマリーが出るのを防ぐ)。
    selected_summary_year = current_year if current_year in eps_by_year else (
        episode_summary_years[0][0] if episode_summary_years else "")

    # issue #391: 銘柄単位の集約ビュー (一覧テーブル用、全期間)。
    stock_rollups = build_stock_rollups(fill_episodes)

    # issue #406: 売買履歴の2ビューを年単位アコーディオン化して初期HTML量を減らす。
    # 保有中は年に関係なく常に初期表示する (古い建玉が畳まれて見落とされるのを防ぐ)。
    fill_current, fill_past_years = _split_current_and_past_years(
        fill_episodes, lambda ep: not ep["closed"], current_year
    )
    stock_current, stock_past_years = _split_current_and_past_years(
        stock_rollups, lambda r: r["has_open"], current_year
    )

    # 証券会社別の取込済み約定日レンジ (次回インポートの参考、取込のたびに更新される)
    broker_ranges = fill_date_range_by_broker()

    # issue #419: 戦略別の成績 (全期間)。未分類・要再確認は比較の母数から外して下部に出す。
    strategy_summary = summarize_by_strategy(fill_episodes)

    trade_idea_options = [t["name"] for t in ps.list_trade_ideas()]
    orphan_strategies = count_orphan_strategies(fill_episodes)

    return render_template(
        "trade_history.html",
        strategy_summary=strategy_summary,
        trade_idea_options=trade_idea_options,
        orphan_strategies=orphan_strategies,
        recent=recent,
        past_years=past_years,
        fill_episodes=fill_episodes,
        episode_summary_years=episode_summary_years,
        stock_summary_years=stock_summary_years,
        selected_summary_year=selected_summary_year,
        stock_rollups=stock_rollups,
        fill_current=fill_current,
        fill_past_years=fill_past_years,
        stock_current=stock_current,
        stock_past_years=stock_past_years,
        broker_ranges=broker_ranges,
    )


@trade_history_bp.route("/trade-history/import", methods=["POST"])
def import_trade_csv():
    """楽天/SBI/マネックス の約定CSVをアップロード取込する (issue #387 4a)。

    複数ファイルをまとめて選択できる。楽天の期間分割CSV (上期/下期など) のように
    同じ証券会社のファイルが複数あっても構わない — 残高CSVと違い約定履歴は累積の
    ため、1証券会社1ファイルに定まらない。dedup があるので重複はスキップされる。

    ファイルごとに独立して処理し、1つが失敗しても残りの取込は続行する
    (失敗したファイルだけ直して再アップロードすれば済むため)。ヘッダで証券会社を
    自動判定 → 該当パーサーで取込 → 成功したものだけ原本を TRADE_HISTORY_DIR へ
    同名上書きコピー。結果をファイルごとに flash して /trade-history へ戻る。
    """
    files = [f for f in request.files.getlist("csv_files") if f and f.filename]
    if not files:
        flash("CSVファイルが選択されていません。", "error")
        return redirect(url_for("trade_history.trade_history"))

    used_names = set()
    for file in files:
        filename = _safe_csv_filename(file.filename)
        # 同一リクエスト内で原本の保存名が衝突すると後勝ちで上書きされ、
        # 先のファイルの原本が失われる (SBIは同名 SaveFile.csv で降ってくる)。
        filename = _dedupe_filename(filename, used_names)
        used_names.add(filename)
        try:
            _import_one_csv(file, filename)
        except Exception as e:  # noqa: BLE001 - 1ファイルの失敗で他を巻き込まない
            flash(f"取込中にエラーが発生しました ({filename}): {e}", "error")

    return redirect(url_for("trade_history.trade_history"))


@trade_history_bp.route("/trade-history/import/quick", methods=["POST"])
def import_trade_csv_quick():
    """~/Downloads から未取込の取引履歴CSVだけを見つけて取り込む。

    残高CSVと違い、約定履歴CSVは同一証券会社の複数期間ファイルを取り込める。
    そのためファイル名や更新日時ではなく、保存済み原本と内容を照合する。
    """
    try:
        search_dir, place = csv_import.quick_import_source(TRADE_HISTORY_DOWNLOADS_DIR)
    except csv_import.QuickImportSourceError as e:
        flash(f"MBA のダウンロードフォルダに接続できませんでした (MBA のスリープ・リモートログインを確認): {e}", "error")
        return redirect(url_for("trade_history.trade_history"))
    if not import_unimported_trade_csvs(search_dir):
        flash(f"{place} に未取込の取引履歴CSVは見つかりませんでした。", "info")
    return redirect(url_for("trade_history.trade_history"))


def import_unimported_trade_csvs(search_dir: str) -> list:
    """search_dir の未取込の取引履歴CSVを取り込み、ファイルごとの結果を返す。

    クイック取り込みと /portfolio の一括取り込み (#635) の共通部。flash も出す。
    Returns: [{"filename", "broker", "stats"}] (失敗したファイルは broker・stats が None)
    """
    _record_redownloaded_trade_csvs(search_dir)
    results = []
    used_names = set()
    for path in _find_unimported_trade_csvs(search_dir):
        filename = _dedupe_filename(_safe_csv_filename(os.path.basename(path)), used_names)
        used_names.add(filename)
        try:
            broker, stats = _import_csv_path(path, filename) or (None, None)
        except Exception as e:  # noqa: BLE001 - 1ファイルの失敗で他を巻き込まない
            flash(f"取込中にエラーが発生しました ({filename}): {e}", "error")
            broker, stats = None, None
        results.append({"filename": filename, "broker": broker, "stats": stats})
    return results


def _find_unimported_trade_csvs(search_dir: str) -> list:
    """保存済み原本と内容が異なる楽天/SBI/マネックスCSVを返す。

    Downloads には過去分やFinderが作った重複コピーも残るため、既存fillとの
    全件照合はしない。取込成功時に保存する原本のハッシュと比べれば、DBを開かずに
    同じCSVを除外できる。
    """
    saved_hashes = _saved_trade_csv_hashes(TRADE_HISTORY_DIR)
    found = []
    for path in sorted(glob.glob(os.path.join(search_dir, "*.csv"))):
        module = _csv_import_module(path)
        if module is None:
            continue
        try:
            content_hash = _file_sha256(path)
        except OSError:
            continue  # Downloads 側で削除中・読込不能のCSVは候補から外す
        if content_hash not in saved_hashes:
            found.append(path)
    return found


def _record_redownloaded_trade_csvs(search_dir: str) -> None:
    """保存済み原本と同じ内容のCSVを、ダウンロードした時刻で「取込実行」として記録する。

    約定が増えていなければ、落とし直したCSVは原本と同一になり取込対象から外れる。
    それでも「確かめた」ことは残さないと、トップページの催促が消えない (issue #372)。
    記録するのはファイルの更新日時なので、Downloads に残った古いCSVでは催促は消えない。
    """
    saved_hashes = _saved_trade_csv_hashes(TRADE_HISTORY_DIR)
    for path in glob.glob(os.path.join(search_dir, "*.csv")):
        module = _csv_import_module(path)
        if module is None:
            continue
        try:
            if _file_sha256(path) not in saved_hashes:
                continue
            downloaded_at = datetime.datetime.fromtimestamp(os.path.getmtime(path), ps.JST)
        except OSError:
            continue
        ps.record_fill_import(module.BROKER, at=downloaded_at.isoformat())


def _saved_trade_csv_hashes(saved_dir: str) -> set:
    """取込済み原本の内容ハッシュ集合を返す。"""
    if not os.path.isdir(saved_dir):
        return set()
    return {
        _file_sha256(path)
        for path in glob.glob(os.path.join(saved_dir, "*.csv"))
        if os.path.isfile(path)
    }


def _file_sha256(path: str) -> str:
    """CSV内容を比較するためのSHA-256ハッシュを返す。"""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_csv_filename(raw: str) -> str:
    """アップロード名から保存用の安全なファイル名を作る。

    原本は TRADE_HISTORY_DIR へこの名前で保存するため、basename だけでは
    ".." のような名前でディレクトリ外へ逃げられる。区切り文字を除いた上で
    危険な名前を弾き、空になったら既定名にフォールバックする。
    """
    name = os.path.basename((raw or "").replace("\\", "/").strip())
    if name in ("", ".", "..") or "/" in name:
        return "uploaded.csv"
    return name


def _dedupe_filename(filename: str, used: set) -> str:
    """同一リクエスト内で既に使った保存名なら連番を付けて衝突を避ける。"""
    if filename not in used:
        return filename
    stem, ext = os.path.splitext(filename)
    for i in range(2, 100):
        candidate = f"{stem}_{i}{ext}"
        if candidate not in used:
            return candidate
    return f"{stem}_{uuid.uuid4().hex[:8]}{ext}"


def _import_one_csv(file, filename: str) -> None:
    """CSV 1ファイルを判別・取込し、成功なら原本を保存して flash する。

    呼び出し側が例外を握って次のファイルへ進むため、ここでは失敗を隠さない。
    """
    # 一時ファイルに保存 (パーサーはパス受け取りのため)
    fd, tmp_path = tempfile.mkstemp(suffix=".csv")
    os.close(fd)
    try:
        file.save(tmp_path)
        _import_csv_path(tmp_path, filename)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _csv_import_module(csv_path: str):
    """取引履歴CSVの証券会社別パーサーを返す。認識不能なら None。"""
    if rakuten.is_rakuten_csv(csv_path):
        return rakuten
    if sbi.is_sbi_csv(csv_path):
        return sbi
    if monex.is_monex_csv(csv_path):
        return monex
    return None

def _import_csv_path(csv_path: str, filename: str):
    """判別済みまたはDownloads上のCSVを取り込み、原本を保存する。

    Returns: (証券会社名, 取込件数の dict)。認識できなければ None。
    """
    module = _csv_import_module(csv_path)
    if module is None:
        flash(
            f"楽天/SBI/マネックス の取引履歴CSVとして認識できませんでした: {filename}",
            "error",
        )
        return None

    stats = module.import_csv_to_fills(csv_path)

    # 成功: 原本を正式置き場へ同名上書きコピー
    os.makedirs(TRADE_HISTORY_DIR, exist_ok=True)
    shutil.copy2(csv_path, os.path.join(TRADE_HISTORY_DIR, filename))

    flash(
        f"{module.BROKER} CSV 取込完了: {filename} — "
        f"新規 {stats['imported']} 件 / 重複スキップ {stats['skipped_dup']} 件 / "
        f"対象外 {stats['skipped_invalid']} 件",
        "success",
    )
    return module.BROKER, stats


@trade_history_bp.route("/trade-history/fill-memo", methods=["POST"])
def save_fill_memo():
    """fill 建玉ラウンド (エピソード) の振り返りメモを保存する (issue #387 Phase2)。

    エピソードキー (code_s|kind|open_date|close_date) を受け取り上書き保存する。
    空文字は削除扱い。fetch POST / JSON レスポンス。
    振り返りメモはアクションログ側から売買履歴 (fill=真実源) 側へ一本化した。
    """
    episode_key = request.form.get("episode_key", "")
    review_memo = request.form.get("review_memo", "")
    if not episode_key:
        abort(400)
    ps.set_fill_memo(episode_key, review_memo)
    return jsonify({"ok": True})


def _episode_by_key(episode_key):
    """episode_key からエピソードを引く。指紋・保有日数の焼き付けに使う。"""
    for ep in build_fill_episodes():
        if ep["episode_key"] == episode_key:
            return ep
    return None


@trade_history_bp.route("/trade-history/episode-strategy", methods=["POST"])
def save_episode_strategy():
    """エピソードに売買戦略を焼き付ける (issue #419 レイヤー3)。

    空文字は未分類に戻す (キー削除)。クローズ済みなら指紋と保有日数を一緒に
    焼き付ける (保有中は姿が未確定なので None。クローズ確定時に seal が焼く)。
    """
    episode_key = request.form.get("episode_key", "")
    trade_idea = request.form.get("trade_idea", "")
    if not episode_key:
        abort(400)
    ep = _episode_by_key(episode_key)
    if ep is None:
        abort(404)
    try:
        ps.set_episode_strategy(
            episode_key, trade_idea,
            source="manual",
            # 変更履歴に残す理由 (issue #492)。画面に欄はまだ無いので任意
            reason=(request.form.get("reason") or "").strip(),
            fingerprint=(ps.episode_fingerprint(ep["fills"]) if ep["closed"] else None),
            hold_days=episode_hold_days(ep),
        )
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True})


@trade_history_bp.route("/trade-history/lot-strategy", methods=["POST"])
def save_lot_strategy():
    """往復行の建てロットに戦略を付ける (issue #492 段階2)。

    フォーム: episode_key / seqs (建て fill の seq、カンマ区切り) / trade_idea。
    trade_idea が空 (「エピソードと同じ」)、またはエピソードの戦略と同じ値なら
    上書きを消す (保存するのはエピソードの戦略と違うときだけ)。
    """
    episode_key = request.form.get("episode_key", "")
    trade_idea = (request.form.get("trade_idea") or "").strip()
    try:
        seqs = [int(q) for q in (request.form.get("seqs") or "").split(",") if q.strip()]
    except ValueError:
        abort(400)
    if not episode_key or not seqs:
        abort(400)
    ep = build_episode_for_key(episode_key)
    if ep is None:
        abort(404)
    # 他のエピソードの fill や決済側の fill に付けさせない
    open_seqs = {q for r in build_round_trips(ep) for q in r["open_seqs"]}
    if not set(seqs) <= open_seqs:
        abort(400)
    # build_episode_for_key のエピソードには戦略が付いていないので別に引く
    ep_idea = (ps.get_episode_strategy(episode_key) or {}).get("trade_idea", "")
    if not ep_idea:
        # 行だけ分類済みでエピソードは未分類、という状態を作らない
        return jsonify({"ok": False, "error": "先にエピソードに戦略を付けてください"}), 400
    try:
        ps.set_fill_strategies(
            ep["code_s"], seqs, "" if trade_idea == ep_idea else trade_idea,
            reason=(request.form.get("reason") or "").strip(),
        )
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    actual = trade_idea or ep_idea
    return jsonify({"ok": True, "trade_idea": actual, "differs": actual != ep_idea})


@trade_history_bp.route("/trade-history/lot-match", methods=["POST"])
def save_lot_match():
    """現物の往復行で、買いロットを決済した売りに手で結びつける。

    フォーム: episode_key / buy_seqs (往復行の open_seqs、カンマ区切り) / sell_seq
    (空なら指定を消して FIFO に戻す)。売りは同じエピソード・同じ証券会社で、
    fill の並びで買いより後のもの。ほかのロットで株数が埋まっている売りには向けない
    (一部だけ空いているときは受け付け、入りきらない分は FIFO に回る)。
    """
    episode_key = request.form.get("episode_key", "")
    sell_raw = (request.form.get("sell_seq") or "").strip()
    try:
        buy_seqs = [int(q) for q in (request.form.get("buy_seqs") or "").split(",") if q.strip()]
        sell_seq = int(sell_raw) if sell_raw else None
    except ValueError:
        abort(400)
    if not episode_key or not buy_seqs:
        abort(400)
    ep = build_episode_for_key(episode_key)
    if ep is None:
        abort(404)
    if ep["kind"] != "現物":
        return jsonify({"ok": False, "error": "現物の往復行だけ結びつけられます"}), 400
    pos = {f["seq"]: (i, f) for i, f in enumerate(ep["fills"])}
    if not all(q in pos and pos[q][1]["side"] == "buy" for q in buy_seqs):
        abort(400)
    if sell_seq is not None:
        if sell_seq not in pos or pos[sell_seq][1]["side"] != "sell":
            abort(400)
        si, sf = pos[sell_seq]
        if any(pos[q][0] > si or pos[q][1].get("broker") != sf.get("broker") for q in buy_seqs):
            return jsonify({"ok": False, "error": "買った後の、同じ証券会社の売りを選んでください"}), 400
        sell = next(s for s in lot_match_sells(ep) if s["seq"] == sell_seq)
        if sum(qty for b, qty in sell["claims"].items() if b not in buy_seqs) >= sell["qty"]:
            return jsonify({"ok": False, "error": "この売りはほかのロットで埋まっています"}), 400
    ps.set_lot_match(ep["code_s"], buy_seqs, sell_seq)
    return jsonify({"ok": True})


def _show_episode_chart(ep, round_trips):
    """現引で終わるだけの信用ラウンドと、現引で受け入れただけの現物ラウンドを除く。"""
    if round_trips and all(row["genbiki"] for row in round_trips):
        return False
    fills = ep.get("fills") or []
    return not fills or any(fill.get("trade_kind") != "現引" for fill in fills)


@trade_history_bp.route("/trade-history/chart")
def episode_chart():
    """エピソード1件分の週足チャート SVG を返す (issue #366)。

    episode_key は "code_s|kind|first_seq" 形式で `|` を含むため、パスセグメント
    ではなくクエリパラメータで受ける (save_fill_memo が form で受けるのと同じ扱い)。
    描けない場合も 200 で説明文を返す (株価データの欠損は障害ではないため)。
    """
    episode_key = request.args.get("episode_key", "")
    if not episode_key:
        abort(400)
    ep = build_episode_for_key(episode_key)
    if ep is None:
        return '<div class="ep-chart-note">この建玉ラウンドが見つかりません。</div>'
    if not _show_episode_chart(ep, build_round_trips(ep)):
        return "", 204
    # defense=1 のときだけ、エピソードの戦略の出口ルールで防衛線を重ねる (issue #492)。
    # 線を枠に収めるぶん縦軸が広がり株価が小さく見えるので、画面の切り替えで選ばせる。
    # 未分類なら線は出ない
    if request.args.get("defense") != "1":
        return build_episode_chart(ep)
    strategy = ps.get_episode_strategy(episode_key) or {}
    rules = {t["name"]: t.get("exit_rule") for t in ps.list_trade_ideas()}
    return build_episode_chart(ep, exit_rule=rules.get(strategy.get("trade_idea")))
