"""
銘柄詳細ビュールート。

GET  /stock/<code_s>                  : 銘柄の全セクション表示
POST /stock/<code_s>/sentiment/run    : 掲示板の感情分析を非同期起動 (issue #501)
GET  /stock/<code_s>/sentiment/status : 感情分析の実行状況を JSON で返す
"""

import subprocess
import sys

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import date, datetime
from pathlib import Path

from flask import Blueprint, render_template, abort, jsonify, request

import portfolio_shelve as ps
import run_sentiment
import stock_ratings
from sentiment import get_forum_url
from ks_util import log_print, log_warning
from webapp.helpers import (
    get_research_detail,
    get_stock_data,
    get_disclosures,
    has_recent_disclosure,
    get_current_research_data,
    build_stop_dialog_data,
    stop_dialog_strategies,
)
from webapp.routes.portfolio import (
    STATUS_VALUE_TO_LABEL,
    STATUS_VALUE_TO_QUERY,
    _allowed_transitions_from,
)
from research_shelve import VALID_RATINGS, IR_QA_MAX, validate_code_s

from webapp.navigation import get_return_link
from webapp.lessons import lessons_by_scene, load_lessons

detail_bp = Blueprint("detail", __name__)


# ir_docs は Google Drive 上にあり、ローカルに実体の無い (dataless) index.json を
# 読むとダウンロード待ちで止まる、または Errno 11 で落ちる。詳細画面の本体を
# 巻き添えにしないよう、別スレッドで読んで待ち時間を区切る。
_IR_DOCS_TIMEOUT_SEC = 2
_ir_docs_pool = ThreadPoolExecutor(max_workers=2)
_IR_DOCS_UNAVAILABLE = {
    "chuki": [], "periods": [], "unknown": [], "last_collected_at": None,
    "count": "読込不可", "unavailable": True,
}


def _read_ir_docs(code_s):
    from ir_docs import group_ir_docs, tdnet_setsumei_missing  # 遅延 import (pypdf 等を読み込むため)
    # issue #457: 株探に説明資料を出さない銘柄は、会社HPからの取り忘れに気づけるよう表示する
    # issue #473: IR資料モーダルの一覧 (ローカルの index.json だけを見る)
    return tdnet_setsumei_missing(code_s), group_ir_docs(code_s)


def _load_ir_docs(code_s):
    """(説明資料HPのみの日付, IR資料一覧) を返す。読めなければ一覧を読込不可にする。

    タイムアウトしたスレッドはそのまま走らせる (ダウンロードが済めば次回は読める)。
    """
    try:
        return _ir_docs_pool.submit(_read_ir_docs, code_s).result(timeout=_IR_DOCS_TIMEOUT_SEC)
    except (FutureTimeoutError, OSError) as e:
        log_warning(f"[detail] {code_s} の IR資料 index を読めませんでした: {e!r}")
        return None, _IR_DOCS_UNAVAILABLE


# 台帳の変更履歴で「前→後」を出す項目 (それ以外のテキスト項目は「〜を更新」と名前だけ出す)
_RATING_CHANGE_LABELS = {
    "scores.fund": "ファンダ", "scores.mispricing": "未織込",
    "scores.momentum": "モメンタム", "scores.valuation": "Valuation",
    "fair_price": "適正株価", "status": "Status", "confidence": "Confidence",
}
_RATING_TEXT_LABELS = {**dict(stock_ratings.SECTION_LABELS), "name": "銘柄名", "role": "役割"}
_RATING_HISTORY_LIMIT = 5


def _rating_change_value(key, value):
    if value is None:
        return "なし"
    return f"{value:,}円" if key == "fair_price" else str(value)


def _rating_history_rows(entries):
    """台帳の変更履歴を表示用に整える。数値は「前→後」、テキスト項目は名前だけ。"""
    rows = []
    for entry in entries:
        changes = entry.get("changes") or {}
        numbers = [
            f"{label} {_rating_change_value(key, changes[key][0])}→{_rating_change_value(key, changes[key][1])}"
            for key, label in _RATING_CHANGE_LABELS.items() if key in changes
        ]
        texts = [label for key, label in _RATING_TEXT_LABELS.items() if key in changes]
        rows.append({
            "date": (entry.get("at") or "")[:10],
            "reason": entry.get("reason") or "",
            "source": entry.get("source") or "",
            "numbers": numbers,
            "texts": texts,
        })
    return rows


def _rating_view(code_s, stock):
    """個別銘柄ページの台帳の節に渡す値。未登録は {"rating": None}、読めなければ {"error": True}。

    台帳 (stock_ratings) を読むだけで書かない。読めなくてもページ全体は出す。
    """
    from gyoseki import load_kessan_dates  # 遅延 import (今日のアクションと同じ扱い)
    try:
        rating = stock_ratings.get_rating(code_s)
        if rating is None:
            return {"rating": None}
        today = date.today()
        # 最新の決算発表日が台帳の更新日より後なら「決算後は未更新」(今日のアクションの判定と同じ材料)
        past = [d for d in load_kessan_dates(code_s)["kessan"] if d <= today.isoformat()]
        kessan_after_update = past[-1] if past and past[-1] > rating["updated_at"] else None
        # 次の決算予定日 (stocks_shelve の kessanbi は YYYY/MM/DD)。今日以降のときだけ出す
        kessanbi = (stock or {}).get("kessanbi") or ""
        next_kessan = kessanbi if kessanbi >= today.strftime("%Y/%m/%d") else None
        system = rating["system"]
        missing = {
            axis: "・".join(stock_ratings.MISSING_LABELS.get(k, k) for k in system[axis]["missing"])
            for axis in ("valuation", "momentum")
        }
        return {
            "rating": rating,
            "history": _rating_history_rows(stock_ratings.get_history(code_s, limit=_RATING_HISTORY_LIMIT)),
            "kessan_after_update": kessan_after_update,
            "next_kessan": next_kessan,
            "missing": missing,
            "valuation_text": stock_ratings.valuation_detail(system["valuation"], system["reference"]),
            "momentum_text": stock_ratings.momentum_detail(system["momentum"]),
            "sections": stock_ratings.SECTION_LABELS,
            "score_max": stock_ratings.SCORE_MAX,
            "rubric_version": stock_ratings.RUBRIC_VERSION,
        }
    except Exception as e:  # noqa: BLE001
        log_warning(f"[detail] {code_s} の評価台帳を読めませんでした: {e!r}")
        return {"error": True}


@detail_bp.route("/stock/<code_s>")
def stock_detail(code_s: str):
    """銘柄詳細ビュー。

    ResearchDB に未登録だが stocks_shelve に存在する銘柄は、
    追加プロンプトを表示してワンクリックで追加できるようにする。
    """
    return_link = get_return_link(request.args.get("return_to"))
    record = get_research_detail(code_s)
    stock = get_stock_data(code_s)
    if record is None:
        if stock:
            return render_template(
                "detail_add_prompt.html",
                return_link=return_link,
                code_s=code_s,
                stock_name=stock.get("stock_name", ""),
                overview=stock.get("overview", ""),
            )
        abort(404)

    disclosures = get_disclosures(code_s)
    disclosures_has_recent = has_recent_disclosure(disclosures, days=7)

    snapshots = record.get("snapshots") or []
    indicator_snaps = [
        s for s in snapshots
        if s.get("quality_indicators") or s.get("rironkabuka_kairi")
    ]

    portfolio_record = ps.get_record(code_s)
    # issue #195 (codex P2): excluded=True は未登録扱い。
    # 復活は /portfolio/add の add_to_watch() 復活パスに任せる (transition では excluded フラグが下がらず
    # 「変更したつもりがユニバースから除外されたまま」になる事故を防ぐ)
    if portfolio_record and portfolio_record.get("excluded"):
        portfolio_record = None
    portfolio_status = portfolio_record.get("status") if portfolio_record else None
    portfolio_status_label = STATUS_VALUE_TO_LABEL.get(portfolio_status) if portfolio_status else None
    portfolio_status_query = STATUS_VALUE_TO_QUERY.get(portfolio_status) if portfolio_status else None
    # issue #195: モーダル内 select 用の遷移先 [(label, value), ...]。未登録は空リスト。
    portfolio_transitions = (
        _allowed_transitions_from(portfolio_status) if portfolio_status else []
    )
    # issue #363: 遷移モーダルの売買戦略 select 用。未シード環境ではシード (冪等)。
    ps.seed_trade_ideas()
    trade_idea_master = ps.list_trade_ideas()
    trade_idea_options = [t["name"] for t in trade_idea_master]
    trade_idea_descriptions = {t["name"]: t["description"] for t in trade_idea_master}

    # issue #205: セクター inline 編集用の context
    # memo は None や非 dict (旧データ等) を許容する仕様 (_normalize_loaded_memo)
    # なので、dict 以外は空 dict として扱う
    _memo = (portfolio_record or {}).get("memo")
    if not isinstance(_memo, dict):
        _memo = {}
    gyoutai_themes = _memo.get("gyoutai_themes") or []
    # issue #282: テーママスターから候補を取得
    theme_master = ps.list_themes()

    # issue #297: セクター自動提案ボタンの表示条件。
    # 未設定 (全スロット空) かつ事業テキスト (四季報特色・コメント・株探概要) が
    # 1 つでもある銘柄にのみ「🤖 提案」ボタンを出す。
    from theme_suggest import build_business_text  # 遅延 import
    gyoutai_themes_unset = not any((t or "").strip() for t in gyoutai_themes)
    has_business_text = bool(
        build_business_text(
            record.get("overview"),
            record.get("shikiho_comments"),
            stock.get("overview") if stock else None,
        )
    )

    # issue #227: 株価 + RSライン 統合チャート (フル版)
    # market_db のロード失敗時は RS 無しの株価のみで描画 (500 にしない)
    from webapp.helpers import build_stock_chart_payload  # 遅延 import
    _market_db = None
    try:
        from make_market_db import get_market_db  # 遅延 import (循環回避)
        _market_db = get_market_db()
    except Exception:  # noqa: BLE001
        _market_db = None  # 株価のみのフォールバック描画に進む
    try:
        # market_db が None でも build_stock_chart_payload は株価だけで SVG を返す
        price_rs_chart = build_stock_chart_payload(stock, _market_db, mode="full")
    except Exception:  # noqa: BLE001
        price_rs_chart = {"svg": "", "tooltip": "", "blue_dot": False}

    # issue #219: 現在の調査材料 (code_rank.csv 相当)。
    # 既取得の stock / portfolio_status を渡して shelve 二重 open と
    # portfolio_shelve 全件スキャンを回避。失敗時は None で表示スキップ。
    try:
        current_research = get_current_research_data(
            code_s, stock_data=stock, portfolio_status=portfolio_status,
            research_record=record,
        )
    except Exception:  # noqa: BLE001
        current_research = None

    # issue #253: シグナルセルの tooltip + 背景色 / タグセルの tooltip
    from webapp.helpers import (  # 遅延 import
        MONTHLY_TAG_DESCRIPTIONS,
        SIGNAL_DESCRIPTIONS,
        TAG_DESCRIPTIONS,
        _build_signal_display,
        build_tags_tooltip_for_stock,
    )
    try:
        signal_display = _build_signal_display(stock)
    except Exception:  # noqa: BLE001
        signal_display = {"tooltip": "", "style": ""}
    tags_tooltip = build_tags_tooltip_for_stock(stock)

    # issue #172: 振り返りセクション用アクションログ (除外・削除済みでもログは表示する)
    action_logs = list(reversed(ps.list_action_logs(code_s)))

    ir_setsumei_hp_only, ir_docs = _load_ir_docs(code_s)

    import stage_llm  # 遅延 import
    stage_info = stage_llm.build_stage_info(
        (portfolio_record or {}).get("memo") or {},
        ps.list_stage_llm_map().get(code_s),
    )

    return render_template(
        "detail.html",
        stage_info=stage_info,
        return_link=return_link,
        ir_setsumei_hp_only=ir_setsumei_hp_only,
        ir_docs=ir_docs,
        record=record,
        stock=stock,
        price_rs_chart=price_rs_chart,
        disclosures=disclosures,
        disclosures_has_recent=disclosures_has_recent,
        indicator_snaps=indicator_snaps,
        valid_ratings=[r for r in ("S", "A", "B", "C", "D", "E") if r in VALID_RATINGS],
        portfolio_status_label=portfolio_status_label,
        portfolio_status_query=portfolio_status_query,
        portfolio_transitions=portfolio_transitions,
        # issue #363: 遷移モーダルの売買戦略 select 用
        trade_idea_options=trade_idea_options,
        trade_idea_descriptions=trade_idea_descriptions,
        lesson_scenes=lessons_by_scene(load_lessons()),  # issue #591
        # モーダルの株数欄初期値 (保有中のみ意味を持つ。未登録/フォールバックは 0)
        portfolio_qty=(portfolio_record or {}).get("qty") or 0,
        gyoutai_themes=gyoutai_themes,
        theme_master=theme_master,
        gyoutai_themes_max_slots=ps.GYOUTAI_THEMES_MAX_SLOTS,
        current_research=current_research,
        signal_display=signal_display,
        tags_tooltip=tags_tooltip,
        tag_descriptions=TAG_DESCRIPTIONS,
        monthly_tag_descriptions=MONTHLY_TAG_DESCRIPTIONS,
        signal_descriptions=SIGNAL_DESCRIPTIONS,
        gyoutai_themes_unset=gyoutai_themes_unset,
        has_business_text=has_business_text,
        action_logs=action_logs,
        # issue #436: IR問い合わせ回答セクション (上限件数 / 追加フォームの日付初期値)
        ir_qa_max=IR_QA_MAX,
        today_ymd=date.today().strftime("%Y/%m/%d"),
        # issue #501: 掲示板の感情分析 (最新1件)
        sentiment=run_sentiment.load_result(code_s),
        sentiment_running=run_sentiment.is_running(code_s),
        forum_url=get_forum_url(code_s, stock),
        # issue #560: 逆指値の価格ダイアログ
        stop_dialog=build_stop_dialog_data(code_s, record.get("stock_name") or "", stock,
                                           portfolio_record, trade_idea_master),
        stop_dialog_strategies=stop_dialog_strategies(trade_idea_master),
        # issue #572: 評価台帳の節 (AI の評価、読むだけ)
        rating_view=_rating_view(code_s, stock),
    )


_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_RUN_SENTIMENT_SCRIPT = _PROJECT_ROOT / "scripts" / "run_sentiment.py"


@detail_bp.route("/stock/<code_s>/sentiment/run", methods=["POST"])
def sentiment_run(code_s: str):
    """掲示板の感情分析を非同期起動する (issue #501)。

    実行は1分ほどかかるので待たずに 202 を返し、status エンドポイントで poll してもらう。
    実行中の印はここで排他的に作る。子プロセスに作らせると、同時に押されたときの二重起動と、
    起動直後の status が「実行していない」を返す誤判定を防げない。
    """
    try:
        validate_code_s(code_s)
    except ValueError:
        abort(404)
    # ボタンは登録済みの銘柄のページにしか無い。ページが 404 の銘柄では起動しない
    if get_research_detail(code_s) is None:
        abort(404)
    if not run_sentiment.acquire_running_marker(code_s):
        return jsonify({"status": "already_running"}), 409

    log_dir = _PROJECT_ROOT / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / "sentiment.log", "ab") as log_fh:
            log_fh.write(
                f"\n===== {datetime.now().isoformat(timespec='seconds')} "
                f"/stock/{code_s} から感情分析を起動 =====\n".encode("utf-8")
            )
            log_fh.flush()
            subprocess.Popen(
                [sys.executable, str(_RUN_SENTIMENT_SCRIPT), code_s, "--web-trigger"],
                cwd=str(_PROJECT_ROOT / "scripts"),
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,  # webapp 再起動でも実行は継続させる
            )
    except OSError as e:
        run_sentiment.release_running_marker(code_s)
        log_warning(f"[detail] {code_s} の感情分析を起動できませんでした: {e}")
        return jsonify({"status": "spawn_failed", "error": str(e)}), 500

    log_print(f"[detail] {code_s} の感情分析を起動")
    return jsonify({"status": "started"}), 202


@detail_bp.route("/stock/<code_s>/sentiment/status", methods=["GET"])
def sentiment_status(code_s: str):
    """感情分析の実行状況を返す (UI ポーリング用)。executed_at が変われば新しい結果が保存されている。"""
    try:
        validate_code_s(code_s)
    except ValueError:
        abort(404)
    result = run_sentiment.load_result(code_s)
    return jsonify({
        "running": run_sentiment.is_running(code_s),
        "executed_at": result["executed_at"] if result else None,
    })
