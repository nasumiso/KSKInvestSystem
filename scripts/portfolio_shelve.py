#!/usr/bin/env python3
"""
保有銘柄管理DB (portfolio_shelve) の基盤モジュール。

保有銘柄のステータス・手動メモ・アクションログを永続化するための
shelve ベースのラッパー。

既存の stocks_shelve / research_shelve とは別DBとして分離運用する:
- stocks_shelve: 揮発性キャッシュ (常に最新値で上書き)
- research_shelve: 不可逆な蓄積資産 (時系列履歴 + 調査メモ)
- portfolio_shelve: 保有状態 + 売買判断メモ + アクションログ

依存は一方向: portfolio_shelve が他の2DBを参照する形。
他のDBのコードは変更しない。

キー名前空間:
- record:<code_s>            -> 保有レコード本体
- action_log:<code_s>:<seq>  -> アクションログ (削除後も残る)
- _seq:<code_s>              -> アクションログの連番カウンタ

ライフサイクル:
- 追加: (新規) -> 3監 (1保/2準への直接登録は禁止)
- ステータス変更: 3監 <-> 2準 <-> 1保 / 3監 <-> 1保
- 売却: 1保 -> 2準 (アクションログ種別「売却」で記録)
- 削除: 3監 のみ (1保/2準 から直接削除は禁止、レコードは物理削除) ※現在 UI 経路なし
- ユニバース除外: 3監 のみ。`excluded=True` フラグで論理削除し、メモ・ログを保持。
  add_to_watch で同コード再投入すると excluded=False に戻して復活する
"""

import fcntl
import glob
import hashlib
import json
import math
import os
import re
import threading
from contextlib import contextmanager
from datetime import date, datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

from db_shelve import PORTFOLIO_SHELVE, ShelveDB

try:
    from ks_util import DATA_DIR, backup_file, log_print, log_warning
except ImportError:
    import shutil as _shutil

    DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")

    def log_print(*args, **kwargs):
        print(*args, **kwargs)

    def log_warning(*args, **kwargs):
        print("WARNING:", *args, **kwargs)

    def backup_file(fname, day=0, overwrite=False):  # type: ignore[override]
        if not os.path.exists(fname):
            return None
        backup_fname = fname + ".bak_fallback"
        _shutil.copy2(fname, backup_fname)
        return backup_fname


# ===========================================
# スキーマ定数
# ===========================================

# 銘柄コードの正規表現 (CLAUDE.md 規約: "0001"〜"9999" または "215A" 形式)
CODE_S_PATTERN = re.compile(r"^(?:\d{4}|\d{3}[A-Z])$")

# ステータスの許容値
VALID_STATUSES = frozenset({"1保", "2準", "3監"})

# アクションログ種別
VALID_ACTION_TYPES = frozenset(
    {"初回登録", "ステータス変更", "売却", "削除", "ユニバース除外", "株数変更"}
)

# issue #397: action_log の反映元。手入力 (デフォルト) / CSV取込を区別する。
VALID_ACTION_SOURCES = frozenset({"manual", "csv_import"})

# キー名前空間プレフィックス
KEY_RECORD_PREFIX = "record:"
KEY_ACTION_LOG_PREFIX = "action_log:"
KEY_SEQ_PREFIX = "_seq:"
KEY_THEME_PREFIX = "theme:"
KEY_TRADE_IDEA_PREFIX = "trade_idea:"
KEY_TRADE_IDEA_SEED_VERSION = "trade_idea_seed_version"
KEY_EXIT_ALERT_PREFIX = "exit_alert:"
# issue #531: セクター順位の日次スナップショット。キーは theme_rank:YYYY-MM-DD
KEY_THEME_RANK_PREFIX = "theme_rank:"
# issue #360 Phase2: 楽天CSV 由来の約定事実 (fill レイヤー、イミュータブル)
KEY_FILL_PREFIX = "fill:"
KEY_FILL_SEQ_PREFIX = "_fill_seq:"
# issue #387 Phase2: fill 建玉ラウンド (エピソード) 単位の振り返りメモ。
# fill は再取込で作り直されるため、メモは別レイヤーに独立保存し
# エピソードキー (code_s|kind|open_date|close_date) で紐付ける。
KEY_FILL_MEMO_PREFIX = "fill_memo:"
# issue #419: エピソードに焼き付けた売買戦略。メモと同じエピソードキーで紐付けるが、
# 値は戦略マスター登録済みのみ許可する (集計キーなので自由文字列にしない)。
KEY_EPISODE_STRATEGY_PREFIX = "episode_strategy:"
# issue #492 段階2: 建て側の fill (ロット) に付けた戦略。キーは <code_s>|<seq>。
# エピソードの戦略と違うロットにだけ保存し、無ければエピソードの戦略に従う。
# seq は遡り取込でも変わらないので、エピソードのような指紋 (drift 検出) は要らない。
KEY_FILL_STRATEGY_PREFIX = "fill_strategy:"
# 現物の往復行で、手で結びつけた買いと売り。キーは <code_s>、値は
# {"pairs": {"<買いの seq>": <売りの seq>}, "updated_at"}。指定の無い分は FIFO で組む。
KEY_LOT_MATCH_PREFIX = "lot_match:"
# issue #492: 銘柄・エピソードの戦略の変更履歴 (追記のみ)。銘柄ごとのリスト。
# 入った時点の戦略 (source=entry) は、この履歴から「建てた日に有効だった値」を引く。
KEY_STRATEGY_HISTORY_PREFIX = "strategy_history:"
# 履歴の記録開始日 ({"started": "YYYY-MM-DD"})。entry を付ける対象の境界。
KEY_STRATEGY_HISTORY_META = "strategy_history_meta"
# issue #580: ステージの変更履歴 (追記のみ)。銘柄ごとのリスト。
# kind=change は値を変えた、kind=confirm は値はそのままで更新日だけ進めた (見直して据え置いた)。
KEY_STAGE_HISTORY_PREFIX = "stage_history:"
# issue #580: LLM が週足チャートから読んだステージ (追記のみ)。銘柄ごとのリスト。
# 出力は再現できないので揮発 DB ではなくここに置く。人のラベルは書き換えない。
KEY_STAGE_LLM_PREFIX = "stage_llm:"
# issue #397: 証券会社ポートフォリオCSV 由来の保有残高スナップショット。
# (broker, account, kind, code_s) 単位で最新のみ保持 (上書き、fill と違い履歴を持たない)。
KEY_POSITION_PREFIX = "position:"
# ソース単位 (broker, account, kind) の取込メタ。covered 判定 (全ソース同一 as_of) に使う。
KEY_POSITION_SOURCE_PREFIX = "position_source:"
# issue #397 Phase2: CSV取込で検出したが trade_idea 未設定のため 1保 に上げられない
# 新規保有の保留キュー (code_s 単位、1件のみ保持)。
KEY_PENDING_IN_PREFIX = "pending_in:"
# issue #398: 株式分割・併合の換算比率 (yfinance corporate actions 由来のキャッシュ)。
# fill 本体は不変のまま、エピソード再構成時にのみ適用する派生情報として分離保存する。
KEY_SPLIT_ADJ_PREFIX = "split_adj:"
# --check-splits で検知したが split_adj 未登録の銘柄コード (拒否リスト)。
# build_fill_episodes は yfinance を呼ばないため、単価ジャンプが無く保有中の
# 総当たりチェックでのみ見つかるケースを検知できない。ここに記録して埋める。
KEY_SPLIT_PENDING_REVIEW_PREFIX = "split_pending_review:"
# --reject-split で分割・併合ではないと判断したイベント (再検出抑止リスト)。
KEY_SPLIT_REJECTED_REVIEW_PREFIX = "split_rejected_review:"

# テーママスター (issue #282)
THEME_FIELDS = frozenset({"name", "description", "created_at"})
THEME_NAME_MAX_LEN = 30  # UI バッジを崩さない上限
# URL に含めると曖昧になる文字 + HTML/JS リテラルを破壊する文字を name に許可しない
# (`/portfolio/themes/<name>/...` ルートの破綻防止 + テンプレ展開時の注入予防)
_THEME_NAME_FORBIDDEN_RE = re.compile(r"[\/\?\#\&\%\+\<\>\"\'\\\x00-\x1F]")

# PF 全体で 1 つだけ保持するメタキー (どこかの銘柄で qty が変化したら更新)
KEY_QTY_GLOBAL_UPDATED_AT = "_meta:qty_global_updated_at"

# issue #362: エクスポージャーガイドの設定 (PF 全体で 1 つ)。
KEY_EXPOSURE_SETTINGS = "_meta:exposure_settings"

# issue #527: 推定維持率の基準値 (ユーザーが入れた保証金率 + そのときの建玉)。証券会社ごとに1件。
KEY_MARGIN_BASELINE_PREFIX = "margin_baseline:"

# issue #480: 感情スコア (−3〜+3) の入力履歴。キーは入力時刻で、追記のみ。
KEY_EMOTION_PREFIX = "emotion:"

# issue #372: 約定CSVの取込を実行した時刻 ({broker: ISO8601})。
# fill.imported_at は新規 fill にしか付かず、新規0件の取込が跡に残らないため別に持つ。
KEY_FILL_IMPORT_AT = "_meta:fill_import_at"

# issue #480 で使わなくなった (目標は推定維持率ベース。margin_estimate.target_area)。
# 保存済みの設定を読む get_exposure_settings の後方互換のために残す。
# 旧: 基準運用額は「市場中立時の標準運用総額」でユーザーが宣言する値。レンジは基準運用額に対する %。
EXPOSURE_DEFAULTS = {
    "base_amount": 26_500_000,
    "ranges": {
        "confirmed_uptrend": [100, 120],
        "uptrend_under_pressure": [80, 100],
        "market_in_correction": [65, 80],
    },
    "modifiers": {
        # 信用評価損益率は 0% に近いほど過熱 (threshold 以上で発動)
        "credit_eval_rate": {"threshold": -3.0, "penalty": 10},
        # 日本版 F&G は高いほど過熱 (threshold 以上で発動)
        "fng_jp": {"threshold": 75.0, "penalty": 10},
    },
}

# shelve は .dat/.dir/.bak の3点セットで構成される (dbm.dumb)
_SHELVE_EXTENSIONS = (".dat", ".dir", ".bak")

# レコードの既知フィールド (銘柄名は持たない: 表示時に stocks_shelve / research_shelve から都度取得する)
RECORD_FIELDS = frozenset(
    {
        "code_s",
        "status",
        "registered_at",
        "updated_at",
        "memo",
        "excluded",
        "qty",
    }
)

# 旧スキーマ由来で許容するが扱わないフィールド (新スキーマでは未使用、過去データ互換のため warning しない)
LEGACY_RECORD_FIELDS = frozenset({"stock_name"})

MEMO_FIELDS = frozenset(
    {
        "gyoutai_theme",          # 旧: セクター (str/改行区切り、移行期間中のみ残す。issue #187)
        "gyoutai_themes",         # 新: セクター (list[str]、UI では最大2件)
        "watch_in_reason",        # ウォッチ・IN理由
        "trade_idea",             # 売買戦略 (旧: 投資売買アイデア)
        "takaichi_sensitivity",   # 売買メモ (旧: 高市感応度)
        "last_research_update",   # 銘柄調査スプシでの更新日 (M/D 形式、年なし)
        "stage",                  # ステージ評価 (例: "1S", "2S(3T)", "3S")
        "jukyu_chart",            # 需給チャートメモ (例: "月足低位ブレイク CWH")
    }
)

# list[str] として扱う memo フィールド (str 系とバリデーションを分ける)
MEMO_LIST_FIELDS = frozenset({"gyoutai_themes"})

# gyoutai_themes の UI スロット上限 (issue #187)
GYOUTAI_THEMES_MAX_SLOTS = 2

# trade_idea (売買戦略) の定型リスト (issue #327: 自由記述から単一選択式へ移行)。
# 空文字 = 未分類。リスト外の既存値 (旧自由記述) は update_memo で保持を許可する (救済)。
# CSV 移行 (create_record 経由) はこのチェックを通らないため自由記述のまま格納される。
# 時間軸は戦略名に内包する (中期テーマ等)。各戦略の定義・決算またぎ可否は編集画面 issue で管理予定。
# 各戦略の説明 (UI の tooltip 用)。値は戦略の時間軸・狙いを 1 行で表す。
TRADE_IDEA_DESCRIPTIONS = {
    "GARP": "中長期: 安定成長株を押し目・一時的売り込まれ局面で拾う",
    "ピーターリンチ": "中長期: 身近な実感で好印象の銘柄を持つ",
    "中期テーマ": "中期: 相場の物色テーマの波に乗る",
    "中期モメンタム": "中期: 新高値ブレイク順張り 2〜3ヶ月保有 (メイン戦略)",
    "中長期ファンダ": "中長期: ファンダメンタルズの改善を軸に保有する",
    "中期底値リバ": "中期: リバ取り。中長期で強気な銘柄の押し目買い・戻り売りを含む",
    "短期底値リバ": "短期: 下げすぎリバ。サイズ小・機械的利確損切り",
    "短期イベント": "短期: 決算・材料・政策などカタリスト狙い",
    "底値リバ": "短期: 下げすぎリバ。サイズ小・機械的利確損切り",
    "夢枠": "長期: 2〜3年の夢に乗る。現物放置",
    "大型高配当": "恒常: PF安定・信用代用",
}
TRADE_IDEA_OPTIONS = tuple(TRADE_IDEA_DESCRIPTIONS.keys())

# 戦略マスター (issue #335: 定数 shelve 移行・編集画面)
VALID_TIME_HORIZONS = ("短期", "中期", "中長期", "長期", "恒常", "")

# ここは空の DB に入れる初期値。定義の正本は戦略マスター (DB、編集画面で変える) で、
# 既存のマスターはここを変えても上書きされない。中期底値リバは、中核の玉とは別に
# 「戻りで売るつもりで買う」押し目買いのロットも含む (issue #492 の 2026-10-03 の結論)
_TRADE_IDEA_SEED = [
    {"name": "GARP",           "description": "安定成長株を押し目・一時的売り込まれ局面で拾う。業績成長シナリオが崩れたら売る",    "time_horizon": "中長期", "over_earnings": True},
    {"name": "ピーターリンチ", "description": "身近な実感で好印象の銘柄を持つ。身近な実感・好印象が消えたら売る",                  "time_horizon": "中長期", "over_earnings": False},
    {"name": "中期テーマ",     "description": "相場の物色テーマの波に乗る。物色が他テーマへ移ったら売る(50MA割れ、10MA割れ早売り)", "time_horizon": "中期",   "over_earnings": False},
    {"name": "中期モメンタム", "description": "新高値ブレイク順張り 2〜3ヶ月保有。トレンド（チャート）が崩れたら(50MA割れ、10MA割れ早売り)売る", "time_horizon": "中期",   "over_earnings": False},
    {"name": "中長期ファンダ", "description": "6ヶ月~2年くらいのファンダの根拠のある業績成長に乗る。上昇トレンド(ステージ２コア)毀損、ファンダ前提崩れで売る", "time_horizon": "中長期", "over_earnings": True},
    {"name": "短期イベント",   "description": "決算・材料・政策などカタリスト狙い。イベント通過で手仕舞い",                        "time_horizon": "短期",   "over_earnings": True},
    {"name": "底値リバ",       "description": "短期(デイ~数日)下げすぎリバ取り。SRR、感情的値動きなど。10,20等MAタッチ/10%で機械的利確。サイズ小・損切り事前設定", "time_horizon": "短期",   "over_earnings": False},
    {"name": "夢枠",           "description": "2〜3年の夢に乗る。現物放置。売らない",                                              "time_horizon": "長期",   "over_earnings": True},
    {"name": "大型高配当",     "description": "PF安定・信用代用を兼ねる。恒常保有。売らない",                                      "time_horizon": "恒常",   "over_earnings": True},
    {"name": "中期底値リバ",   "description": "中期（数週間~1,2ヶ月）のリバ。50MA等タッチで利確、損切り設定。値頃買いは避ける。中長期で強気な銘柄のレンジ押し目買い・戻り売りを含む", "time_horizon": "中期", "over_earnings": False},
]
_NEW_TRADE_IDEA_SEED_NAMES = {"中長期ファンダ", "中期底値リバ"}

_EXIT_RULES_BY_STRATEGY = {
    "GARP": {"ma_kind": "week", "ma_window": 30, "stop_loss_pct": 20, "allow_dca_lower": False},
    "中期テーマ": {"ma_kind": "day", "ma_window": 50, "stop_loss_pct": 10, "allow_dca_lower": False},
    "中長期ファンダ": {"ma_kind": "week", "ma_window": 40, "stop_loss_pct": 25, "allow_dca_lower": True},
    "中期モメンタム": {"ma_kind": "day", "ma_window": 50, "stop_loss_pct": 10, "allow_dca_lower": False},
    "短期底値リバ": {"ma_kind": None, "ma_window": None, "stop_loss_pct": 7, "allow_dca_lower": False},
    "底値リバ": {"ma_kind": None, "ma_window": None, "stop_loss_pct": 7, "allow_dca_lower": False},
    "短期イベント": {"ma_kind": None, "ma_window": None, "stop_loss_pct": 7, "allow_dca_lower": False},
    "ピーターリンチ": {"ma_kind": "week", "ma_window": 30, "stop_loss_pct": 20, "allow_dca_lower": False},
    "夢枠": {"ma_kind": None, "ma_window": None, "stop_loss_pct": None, "allow_dca_lower": False},
    "大型高配当": {"ma_kind": None, "ma_window": None, "stop_loss_pct": None, "allow_dca_lower": False},
    "中期底値リバ": {"ma_kind": "day", "ma_window": 50, "stop_loss_pct": 10, "allow_dca_lower": False},
}

# issue #344: stage / jukyu_chart を自由記述から選択式へ寄せるための定型候補。
# DB スキーマは変えず、UI 側で分解入力した値を route 層で 1 本の文字列に畳み込む。
STAGE_OPTIONS = (
    "1S", "2S", "3S", "4S", "1Sor3S",
    "1S~2S", "2S~3S", "3S~4S", "4S~1S",
)
STAGE_T_OPTIONS = ("1", "2", "3", "4", "5")
CHART_STYLE_OPTIONS = (
    "週足低位", "週足CWH", "週足VCP", "週足高値",
    "月足低位", "月足CWH", "月足VCP", "月足高値",
)
CHART_STATE_OPTIONS = ("形成", "ブレイク", "ブレイク済み", "ブレイク失敗", "再ブレイク")

ACTION_LOG_FIELDS = frozenset(
    {
        "code_s",
        "seq",
        "timestamp",
        "action_type",
        "status_from",
        "status_to",
        "reason",
        "review_memo",
        "qty",
        # issue #361: 売買イベント日の終値プロキシ。実約定価格 (#360 Phase2) が
        # 入れば price_source="actual" で上書きできる構造。旧ログは list 側で None 補完。
        "price_proxy",   # イベント日 (直前営業日) の終値 (int) or None
        "price_source",  # "close" (終値プロキシ) / 将来 "actual" (実約定)
        # issue #397: 反映元。旧ログは list 側で "manual" 補完 (後方互換)。
        "source",         # "manual" (既定) / "csv_import"
        "source_detail",  # 取込元の識別子 (例 "楽天/信用/2026-08-10")
    }
)

# issue #360 Phase2: fill レコードの既知フィールド。
# CSV 由来の約定事実 (価格・株数・約定日) の真実源。イミュータブルに追記のみ。
FILL_FIELDS = frozenset(
    {
        "code_s",
        "seq",
        "trade_date",     # 約定日 "YYYY-MM-DD"
        "side",           # "buy" / "sell" (建玉方向を正規化)
        "qty",            # 数量[株] (>0)
        "price",          # 単価[円] (>0, float)
        "amount",         # 受渡金額[円] (楽天符号のまま int)
        "trade_kind",     # 元の取引区分 (現物 / 信用新規 / 信用返済 / 現物(単元未満))
        "dedup_key",      # 冪等取込用ハッシュ
        "imported_at",    # 取込時刻 ISO8601
        "broker",         # 取込元証券会社 ("楽天" / "SBI")。issue #387 Phase3
        "settle_pl",      # 決済損益[円] (SBI 信用返済行のみ。無ければ None)。issue #387 Phase3
        "tate_date",      # 建約定日 "YYYY-MM-DD" (楽天 信用返済行のみ)。issue #387 Phase4b
        "tate_price",     # 建単価[円] (楽天 信用返済行のみ、float)。issue #387 Phase4b
    }
)

# 建玉方向の正規化 (楽天 売買区分 → side)
SIDE_BUY = "buy"
SIDE_SELL = "sell"


# 許可されるステータス遷移 (status_from, status_to)
# (None, "3監") は新規追加。それ以外は (from, to) の組
ALLOWED_TRANSITIONS = frozenset(
    {
        (None, "3監"),     # 新規追加 (1保/2準 への直接登録禁止)
        ("3監", "2準"),
        ("2準", "3監"),
        ("2準", "1保"),
        ("1保", "2準"),    # = 売却
        ("3監", "1保"),
        ("1保", "3監"),
    }
)

# 出口ルールで指定できるMA期間。exit_line.evaluate_exit_signal() が実際に
# 判定できる組み合わせと一致させること (日足50MA / 週足30・40MA)。
EXIT_RULE_MA_WINDOWS = {"day": (50,), "week": (30, 40)}


# ===========================================
# バリデーション・正規化
# ===========================================

# JST タイムゾーン (timestamp の付与に使う)
JST = timezone(timedelta(hours=9))


def normalize_code_s(code_s: Any) -> str:
    """銘柄コード文字列を正規化する。

    - 文字列型でない場合は TypeError
    - 前後の空白を除去
    - 英字部分を大文字化
    """
    if not isinstance(code_s, str):
        raise TypeError(f"code_s must be str, got {type(code_s).__name__}")
    return code_s.strip().upper()


def validate_code_s(code_s: Any) -> None:
    """銘柄コードを検証する。"""
    normalized = normalize_code_s(code_s)
    if not CODE_S_PATTERN.match(normalized):
        raise ValueError(
            f"invalid code_s: {code_s!r} (正規化後={normalized!r}、"
            "期待形式は4文字の数字または3桁数字+大文字1文字)"
        )


_etf_codes_cache: Optional[frozenset] = None


def load_etf_code_set() -> frozenset:
    """ETF コード集合を `DATA_DIR/ETF_code.txt` から読む (issue #387)。

    ファイルはタブ区切り (`1357\t日経Ｄインバ`) でコードは先頭列。
    株式売買の分析対象外なので、fill 取込時に除外するのに使う。
    プロセス内でキャッシュする (取込ループから毎行呼ばれるため)。
    """
    global _etf_codes_cache
    if _etf_codes_cache is None:
        codes = set()
        try:
            with open(os.path.join(DATA_DIR, "ETF_code.txt"), "r") as f:
                for line in f:
                    code = line.strip().split("\t")[0].strip()
                    if code:
                        codes.add(normalize_code_s(code))
        except OSError as e:
            log_warning(f"ETF_code.txt を読めませんでした (ETF除外をスキップ): {e}")
        _etf_codes_cache = frozenset(codes)
    return _etf_codes_cache


def is_etf_code(code_s: Any) -> bool:
    """銘柄コードが ETF (ETF_code.txt 掲載) かどうか。"""
    return normalize_code_s(code_s) in load_etf_code_set()


def validate_status(status: Any) -> None:
    """ステータスを検証する。"""
    if status not in VALID_STATUSES:
        raise ValueError(
            f"invalid status: {status!r} (許容値: {sorted(VALID_STATUSES)})"
        )


def validate_action_type(action_type: Any) -> None:
    """アクションログ種別を検証する。"""
    if action_type not in VALID_ACTION_TYPES:
        raise ValueError(
            f"invalid action_type: {action_type!r} "
            f"(許容値: {sorted(VALID_ACTION_TYPES)})"
        )


def validate_action_source(source: Any) -> None:
    """アクションログ反映元 (issue #397) を検証する。"""
    if source not in VALID_ACTION_SOURCES:
        raise ValueError(
            f"invalid source: {source!r} (許容値: {sorted(VALID_ACTION_SOURCES)})"
        )


def _validate_qty(qty: Any) -> None:
    """保有株数を検証する (issue #269)。

    - 整数型 (bool は除外: True/False が 1/0 として通るのを防ぐ)
    - 0 以上
    """
    if isinstance(qty, bool) or not isinstance(qty, int):
        raise TypeError(f"qty must be int, got {type(qty).__name__}")
    if qty < 0:
        raise ValueError(f"qty must be >= 0, got {qty}")


def validate_transition(status_from: Optional[str], status_to: str) -> None:
    """ステータス遷移を検証する。

    status_from=None は新規追加を表す。
    """
    if status_from is not None:
        validate_status(status_from)
    validate_status(status_to)
    if (status_from, status_to) not in ALLOWED_TRANSITIONS:
        raise ValueError(
            f"invalid transition: {status_from!r} -> {status_to!r} "
            f"(許可されていない遷移)"
        )


def now_iso() -> str:
    """現在時刻を ISO 8601 文字列 (JST) で返す。"""
    return datetime.now(JST).isoformat()


_ACTION_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def validate_as_of(as_of: str) -> None:
    """ポジション取込の基準日を実在する当日以前の YYYY-MM-DD として検証する。"""
    if not isinstance(as_of, str) or not _ACTION_DATE_RE.fullmatch(as_of):
        raise ValueError(f"as_of は YYYY-MM-DD 形式で指定してください: {as_of!r}")
    try:
        parsed = date.fromisoformat(as_of)
    except ValueError as e:
        raise ValueError(f"as_of のパースに失敗: {as_of!r} ({e})") from e
    today = datetime.now(JST).date()
    if parsed > today:
        raise ValueError(
            f"as_of に未来日は指定できません: {as_of} (今日={today.isoformat()})"
        )


def _parse_action_date_to_iso(action_date: str) -> str:
    """YYYY-MM-DD を JST 12:00 の ISO 8601 文字列に変換する。

    issue #220: UI 側 <input type="date"> から受け取る日付を action_log の
    timestamp として保存する。00:00 だと JST 表示時に前日扱いになる縁起問題を
    避けるため固定 12:00 を当てる。

    未来日 (`datetime.now(JST).date()` 基準) は ValueError。
    `ks_util.get_price_day()` の業務日は使わない (17:00 前に前日を返すため、
    実カレンダーの今日入力を誤って弾いてしまう)。
    """
    if not isinstance(action_date, str) or not _ACTION_DATE_RE.match(action_date):
        raise ValueError(
            f"action_date は YYYY-MM-DD 形式で指定してください: {action_date!r}"
        )
    try:
        parsed = datetime.strptime(action_date, "%Y-%m-%d").date()
    except ValueError as e:
        raise ValueError(f"action_date のパースに失敗: {action_date!r} ({e})") from e
    today = datetime.now(JST).date()
    if parsed > today:
        raise ValueError(
            f"action_date に未来日は指定できません: {action_date} (今日={today.isoformat()})"
        )
    return datetime(parsed.year, parsed.month, parsed.day, 12, 0, 0, tzinfo=JST).isoformat()


# ===========================================
# issue #361: 売買日の営業日正規化 + 終値プロキシ取得
# ===========================================

def _weekday_date(d: date) -> date:
    """土(weekday=5)/日(6)なら直前金曜に丸める。平日はそのまま。

    ks_util.recent_weekday は内部の get_price_day が 17:00 境界で 12:00 の
    timestamp を前日化してしまうため使わず、date だけを見て土日を丸める。
    祝日は考慮しない (終値は _close_on_or_before が直前営業日を返すため概算許容)。
    """
    wd = d.weekday()
    if wd == 5:
        return d - timedelta(days=1)
    if wd == 6:
        return d - timedelta(days=2)
    return d


def _normalize_weekend_iso(iso_timestamp: str) -> str:
    """timestamp の日付が土日なら直前金曜の JST 12:00 ISO 文字列を返す。平日は元のまま。

    timestamp = ユーザーが意図した「売買日」。土日値は入力ミスであり、営業日への
    正規化は改ざんではなく訂正 (issue #361)。新規記録・バックフィルで共有する。
    """
    try:
        d = date.fromisoformat(iso_timestamp[:10])
    except (ValueError, TypeError):
        return iso_timestamp
    fixed = _weekday_date(d)
    if fixed == d:
        return iso_timestamp
    return datetime(fixed.year, fixed.month, fixed.day, 12, 0, 0, tzinfo=JST).isoformat()


def _close_on_or_before(price_log: list, target_dt: date) -> Optional[int]:
    """price_log から target_dt 以下の最新営業日終値を返す。無ければ None。

    price_log: [(date, int終値), ...] (順序非依存)。
    webapp.helpers._split_log_around_kessanbi と同ロジック (逆依存を避け内製)。
    """
    if not price_log:
        return None
    try:
        sorted_log = sorted(price_log, key=lambda x: x[0])  # 昇順
    except (TypeError, IndexError):
        return None
    before: Optional[int] = None
    for entry in sorted_log:
        try:
            entry_dt, entry_pr = entry[0], entry[1]
        except (IndexError, TypeError):
            continue
        if not isinstance(entry_dt, date):
            continue
        if entry_dt <= target_dt:
            before = entry_pr  # 昇順なので最後に上書きされた値が「以下の最新営業日」
    return before


def _fetch_price_proxy(code_s: str, iso_timestamp: str) -> Optional[int]:
    """stocks_shelve の price_log から timestamp 日付以下の最新営業日終値を引く。

    price_log 窓外 (直近30営業日より古い) ・未取得 (当日終値未確定) なら None。
    DB 無し等の例外は握りつぶして None。循環回避のため遅延 import。
    """
    try:
        target_dt = date.fromisoformat(iso_timestamp[:10])
    except (ValueError, TypeError):
        return None
    try:
        from db_shelve import STOCKS_SHELVE
        with ShelveDB(STOCKS_SHELVE, read_only=True) as db:
            rec = db.get(normalize_code_s(code_s))
        price_log = (rec or {}).get("price_log") or []
    except Exception:
        return None
    return _close_on_or_before(price_log, target_dt)


def _needs_price_proxy(action_type: Optional[str], status_to: Optional[str]) -> bool:
    """終値プロキシ付与・土日補正の対象イベントか判定する。

    対象 = 売買日の意味を持つ 1保 (保有開始) / 株数変更 / 売却。
    初回登録(3監)・監視系ステータス変更・ユニバース除外は対象外。
    """
    if status_to == "1保":
        return True
    return action_type in {"株数変更", "売却"}


# ===========================================
# キー組立
# ===========================================

def _record_key(code_s: str) -> str:
    return f"{KEY_RECORD_PREFIX}{code_s}"


def _action_log_key(code_s: str, seq: int) -> str:
    return f"{KEY_ACTION_LOG_PREFIX}{code_s}:{seq:06d}"


def _seq_key(code_s: str) -> str:
    return f"{KEY_SEQ_PREFIX}{code_s}"


def _action_log_prefix_for(code_s: str) -> str:
    return f"{KEY_ACTION_LOG_PREFIX}{code_s}:"


def _fill_key(code_s: str, seq: int) -> str:
    return f"{KEY_FILL_PREFIX}{code_s}:{seq:06d}"


def _fill_seq_key(code_s: str) -> str:
    return f"{KEY_FILL_SEQ_PREFIX}{code_s}"


def _fill_prefix_for(code_s: str) -> str:
    return f"{KEY_FILL_PREFIX}{code_s}:"


# ===========================================
# プロセス間排他制御
# ===========================================

_flock_holder = threading.local()


def _lock_path_for(db_path: Optional[str] = None) -> str:
    base = db_path if db_path is not None else PORTFOLIO_SHELVE
    return base + ".lock"


@contextmanager
def _flock(db_path: Optional[str] = None):
    """portfolio_shelve 書き込み用の排他ロック。

    research_shelve と同じパターン。同一スレッドのリエントラントは深さで管理。
    """
    if getattr(_flock_holder, "depth", 0) > 0:
        _flock_holder.depth += 1
        try:
            yield
        finally:
            _flock_holder.depth -= 1
        return

    lock_file = _lock_path_for(db_path)
    lock_dir = os.path.dirname(lock_file)
    if lock_dir and not os.path.exists(lock_dir):
        os.makedirs(lock_dir, exist_ok=True)
    fd = open(lock_file, "a")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _flock_holder.depth = 1
        try:
            yield
        finally:
            _flock_holder.depth = 0
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        fd.close()


def _resolve_db_path(db_path: Optional[str]) -> str:
    return db_path if db_path is not None else PORTFOLIO_SHELVE


# ===========================================
# ファクトリ
# ===========================================

def create_memo(
    *,
    gyoutai_theme: str = "",
    gyoutai_themes: Optional[List[str]] = None,
    watch_in_reason: str = "",
    trade_idea: str = "",
    takaichi_sensitivity: str = "",
    last_research_update: str = "",
    stage: str = "",
    jukyu_chart: str = "",
) -> Dict[str, Any]:
    """手動メモ dict を生成する。"""
    return {
        "gyoutai_theme": gyoutai_theme,
        "gyoutai_themes": list(gyoutai_themes) if gyoutai_themes else [],
        "watch_in_reason": watch_in_reason,
        "trade_idea": trade_idea,
        "takaichi_sensitivity": takaichi_sensitivity,
        "last_research_update": last_research_update,
        "stage": stage,
        "jukyu_chart": jukyu_chart,
    }


def _normalize_loaded_memo(memo: Any) -> Dict[str, Any]:
    """shelve から読み込んだ memo に新フィールドのデフォルトを補完する。

    旧データに `gyoutai_themes` がない場合 `[]` を埋めて、UI/集計ヘルパーが
    KeyError を踏まないようにする (issue #187 後方互換)。
    """
    if not isinstance(memo, dict):
        return memo
    result = dict(memo)
    if "gyoutai_themes" not in result:
        result["gyoutai_themes"] = []
    return result


def _normalize_loaded_record(record: Any) -> Any:
    """shelve から読み込んだ record の memo / qty を正規化する (issue #187, #269)。"""
    if not isinstance(record, dict):
        return record
    result = dict(record)
    if "memo" in result:
        result["memo"] = _normalize_loaded_memo(result.get("memo"))
    # 旧データに qty が無ければ 0 を補完 (issue #269)
    result.setdefault("qty", 0)
    return result


def create_record(
    code_s: str,
    *,
    status: str = "3監",
    memo: Optional[Dict[str, str]] = None,
    registered_at: Optional[str] = None,
    updated_at: Optional[str] = None,
    qty: int = 0,
) -> Dict[str, Any]:
    """portfolio レコード dict を生成する。

    銘柄名はこのレコードには保存しない (要件 §4: 指標データは保存せず stocks_shelve から
    都度参照する原則を銘柄名にも適用)。

    - code_s は normalize_code_s で大文字化される
    - status はデフォルト "3監" (新規追加用)
    - memo が None なら空メモで埋める
    - registered_at / updated_at が None なら現在時刻を埋める
    - qty: 保有株数 (issue #269、1保 のときのみ意味を持つ、デフォルト 0)
    """
    validate_code_s(code_s)
    normalized_code = normalize_code_s(code_s)
    validate_status(status)
    if memo is None:
        memo = create_memo()
    elif not isinstance(memo, dict):
        raise TypeError(f"memo must be dict, got {type(memo).__name__}")
    _validate_qty(qty)
    timestamp = registered_at or now_iso()
    return {
        "code_s": normalized_code,
        "status": status,
        "registered_at": timestamp,
        "updated_at": updated_at or timestamp,
        "memo": dict(memo),
        "excluded": False,
        "qty": int(qty),
    }


# ===========================================
# CRUD: レコード
# ===========================================

def get_record(
    code_s: str,
    *,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """1銘柄の保有レコードを取得する。存在しなければ None。"""
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        record = db.get(_record_key(normalized))
    return _normalize_loaded_record(record) if record is not None else None


def list_records(
    status: Optional[str] = None,
    *,
    include_excluded: bool = False,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """保有レコードを一覧取得する。

    - status: None で全件、"1保"/"2準"/"3監" 指定で絞り込み
    - include_excluded: False (既定) なら excluded=True のレコードを除外。
      True なら除外フラグ無視で全件返す (DB 整合性チェックや fallback 判定用)
    - 結果は code_s 昇順
    """
    if status is not None:
        validate_status(status)
    path = _resolve_db_path(db_path)
    results: List[Dict[str, Any]] = []
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_RECORD_PREFIX):
            if not isinstance(value, dict):
                continue
            if status is not None and value.get("status") != status:
                continue
            if not include_excluded and value.get("excluded", False):
                continue
            results.append(_normalize_loaded_record(value))
    results.sort(key=lambda r: r.get("code_s", ""))
    return results


def _next_seq(db: ShelveDB, code_s: str) -> int:
    """指定銘柄の次のアクションログ seq を返し、カウンタを進める。

    db は既にオープン済みの ShelveDB。呼び出し側で flock 保持を前提とする。
    """
    seq_k = _seq_key(code_s)
    current = db.get(seq_k, 0)
    nxt = int(current) + 1
    db[seq_k] = nxt
    return nxt


def append_action_log(
    code_s: str,
    action_type: str,
    *,
    status_from: Optional[str] = None,
    status_to: Optional[str] = None,
    reason: str = "",
    review_memo: str = "",
    qty: Optional[int] = None,
    timestamp: Optional[str] = None,
    source: str = "manual",
    source_detail: str = "",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """アクションログを1件追加する。

    内部利用および移行スクリプトからの直接利用を想定。
    transition_status / add_to_watch / delete_record からも呼ばれる。
    レコードを物理削除した後でもログ追記は可能 (ログだけ残す要件のため)。

    source: 反映元 ("manual" 既定 / "csv_import"、issue #397)。

    Returns: 追記したログエントリ
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    validate_action_type(action_type)
    if status_from is not None:
        validate_status(status_from)
    if status_to is not None:
        validate_status(status_to)
    if not isinstance(reason, str):
        raise TypeError(f"reason must be str, got {type(reason).__name__}")
    if not isinstance(review_memo, str):
        raise TypeError(f"review_memo must be str, got {type(review_memo).__name__}")
    validate_action_source(source)
    if not isinstance(source_detail, str):
        raise TypeError(f"source_detail must be str, got {type(source_detail).__name__}")
    ts = timestamp or now_iso()

    # issue #361: 売買日イベント (1保/株数変更/売却) は終値プロキシを自動付与する。
    # 土日 timestamp は入力ミスとして直前営業日に正規化 (新規記録・バックフィルで統一)。
    extra: Dict[str, Any] = {}
    if _needs_price_proxy(action_type, status_to):
        ts = _normalize_weekend_iso(ts)
        extra["price_proxy"] = _fetch_price_proxy(normalized, ts)
        extra["price_source"] = "close"

    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            seq = _next_seq(db, normalized)
            entry = {
                "code_s": normalized,
                "seq": seq,
                "timestamp": ts,
                "action_type": action_type,
                "status_from": status_from,
                "status_to": status_to,
                "reason": reason,
                "review_memo": review_memo,
                "qty": qty,
                "source": source,
                "source_detail": source_detail,
                **extra,
            }
            db[_action_log_key(normalized, seq)] = entry
    log_print(
        "portfolio_shelve: action_log 追記",
        normalized,
        action_type,
        f"seq={seq}",
    )
    return entry


def list_action_logs(
    code_s: Optional[str] = None,
    *,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """アクションログを取得する。

    - code_s 指定時はその銘柄のみ、None で全銘柄
    - 結果は (code_s, seq) 昇順
    """
    if code_s is not None:
        validate_code_s(code_s)
        normalized = normalize_code_s(code_s)
        prefix = _action_log_prefix_for(normalized)
    else:
        prefix = KEY_ACTION_LOG_PREFIX
    path = _resolve_db_path(db_path)
    results: List[Dict[str, Any]] = []
    with ShelveDB(path) as db:
        for key, value in db.items(prefix):
            if not isinstance(value, dict):
                continue
            value.setdefault("review_memo", "")
            value.setdefault("qty", None)
            # issue #361: 旧ログの後方互換補完 (物理スキーマ変更なし・マイグレーション不要)
            value.setdefault("price_proxy", None)
            value.setdefault("price_source", None)
            # issue #397: 旧ログは手入力扱い
            value.setdefault("source", "manual")
            value.setdefault("source_detail", "")
            results.append(value)
    results.sort(
        key=lambda r: (r.get("code_s", ""), r.get("seq", 0)),
    )
    return results


def update_action_log_review_memo(
    code_s: str,
    seq: int,
    review_memo: str,
    *,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """アクションログエントリの review_memo フィールドを上書きする (issue #351)。

    - 対象エントリが存在しない場合は KeyError
    - review_memo は str のみ許容
    Returns: 更新後のログエントリ
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    if not isinstance(review_memo, str):
        raise TypeError(f"review_memo must be str, got {type(review_memo).__name__}")
    key = _action_log_key(normalized, seq)
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            entry = db.get(key)
            if entry is None:
                raise KeyError(f"action_log not found: code_s={code_s!r}, seq={seq}")
            entry["review_memo"] = review_memo
            db[key] = entry
    return entry
def backfill_price_proxies(
    *,
    overwrite: bool = False,
    db_path: Optional[str] = None,
) -> Dict[str, int]:
    """全 action_log の売買日イベント (1保/株数変更/売却) に終値プロキシを一括付与する。

    同時に土日 timestamp を直前営業日に正規化する (issue #361)。
    終値は既存 DB の price_log (直近30営業日) の範囲のみ。窓外は price_proxy=None のまま。

    overwrite=False: price_proxy が既に非 None のイベントはスキップ (冪等)。None のみ再取得。
    overwrite=True:  price_source != "actual" のイベントを全て再取得。
    実約定 (price_source="actual", #360 Phase2) は overwrite でも timestamp/proxy とも触らない。

    Returns: {"updated", "skipped", "no_price", "date_fixed"}
    """
    path = _resolve_db_path(db_path)
    stats = {"updated": 0, "skipped": 0, "no_price": 0, "date_fixed": 0}
    with _flock(db_path):
        with ShelveDB(path) as db:
            for key in [k for k in db.keys() if k.startswith(KEY_ACTION_LOG_PREFIX)]:
                entry = db[key]
                if not isinstance(entry, dict):
                    continue
                if not _needs_price_proxy(entry.get("action_type"), entry.get("status_to")):
                    continue
                # 実約定は不可侵 (プロキシが実約定に負ける構造)
                if entry.get("price_source") == "actual":
                    stats["skipped"] += 1
                    continue
                # 冪等: overwrite でなければ既に埋まっているものはスキップ
                if not overwrite and entry.get("price_proxy") is not None:
                    stats["skipped"] += 1
                    continue

                ts = entry.get("timestamp", "")
                fixed_ts = _normalize_weekend_iso(ts)
                date_changed = fixed_ts != ts
                proxy = _fetch_price_proxy(entry.get("code_s", ""), fixed_ts)

                if not date_changed and proxy == entry.get("price_proxy") \
                        and entry.get("price_source") == "close":
                    # 変化なし (窓外で None のまま等)
                    if proxy is None:
                        stats["no_price"] += 1
                    else:
                        stats["skipped"] += 1
                    continue

                entry["timestamp"] = fixed_ts
                entry["price_proxy"] = proxy
                entry["price_source"] = "close"
                db[key] = entry
                if date_changed:
                    stats["date_fixed"] += 1
                if proxy is None:
                    stats["no_price"] += 1
                else:
                    stats["updated"] += 1
    log_print(
        "portfolio_shelve: backfill_price_proxies",
        f"updated={stats['updated']}",
        f"skipped={stats['skipped']}",
        f"no_price={stats['no_price']}",
        f"date_fixed={stats['date_fixed']}",
    )
    return stats


# ===========================================
# issue #360 Phase2: fill レイヤー (楽天CSV 由来の約定事実)
# ===========================================

# 楽天 売買区分 → side 正規化テーブル。買付/買建=buy、売付/売埋=sell。
_SIDE_BY_BUY_SELL = {
    "買付": SIDE_BUY,
    "買建": SIDE_BUY,
    "売付": SIDE_SELL,
    "売埋": SIDE_SELL,
}


def normalize_side(baibai_kubun: str) -> str:
    """楽天 売買区分文字列を side ("buy"/"sell") に正規化する。

    未知の区分は ValueError (取込時に弾いて確認リスト行きにする)。
    """
    side = _SIDE_BY_BUY_SELL.get((baibai_kubun or "").strip())
    if side is None:
        raise ValueError(f"未知の売買区分: {baibai_kubun!r}")
    return side


def make_dedup_key(
    *,
    trade_date: str,
    code_s: str,
    trade_kind: str,
    baibai_kubun: str,
    qty: int,
    price: float,
    amount: int,
    occurrence: int,
) -> str:
    """fill の冪等取込用ハッシュを生成する。

    楽天CSVには注文番号列が無いため、行の内容 + 同一CSV内の出現順 (occurrence) で
    一意キーを作る。同日同単価の別注文 (正当な重複) は occurrence 違いで別 fill になり、
    再ダウンロードでは順序が保たれ同じ occurrence になるため冪等。
    """
    raw = "|".join(
        [
            trade_date,
            code_s,
            trade_kind,
            baibai_kubun,
            str(qty),
            f"{price:.4f}",
            str(amount),
            str(occurrence),
        ]
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def create_fill(
    code_s: str,
    *,
    trade_date: str,
    side: str,
    qty: int,
    price: float,
    amount: int,
    trade_kind: str,
    dedup_key: str,
    broker: Optional[str] = None,
    settle_pl: Optional[int] = None,
    tate_date: Optional[str] = None,
    tate_price: Optional[float] = None,
    settle_fee: Optional[float] = None,
) -> Dict[str, Any]:
    """fill レコード dict を生成する (バリデーション付き)。

    broker: 取込元証券会社 ("楽天"/"SBI")。settle_pl: 決済損益[円] (SBI 信用返済のみ)。
    tate_date/tate_price: 建約定日/建単価 (楽天 信用返済のみ)。issue #387 Phase4b。
    settle_fee: SBI信用返済の手数料・諸経費と税額の合計。建玉照合用。
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    if side not in (SIDE_BUY, SIDE_SELL):
        raise ValueError(f"invalid side: {side!r} (許容値: {SIDE_BUY!r}/{SIDE_SELL!r})")
    if not _ACTION_DATE_RE.match(trade_date):
        raise ValueError(f"trade_date は YYYY-MM-DD 形式で指定してください: {trade_date!r}")
    if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
        raise ValueError(f"qty must be a positive int, got {qty!r}")
    if not isinstance(price, (int, float)) or price <= 0:
        raise ValueError(f"price must be > 0, got {price!r}")
    return {
        "code_s": normalized,
        "seq": None,          # append_fill で採番
        "trade_date": trade_date,
        "side": side,
        "qty": int(qty),
        "price": float(price),
        "amount": int(amount),
        "trade_kind": trade_kind,
        "dedup_key": dedup_key,
        "imported_at": now_iso(),
        "broker": broker,
        "settle_pl": int(settle_pl) if settle_pl is not None else None,
        "tate_date": tate_date,
        "tate_price": float(tate_price) if tate_price is not None else None,
        "settle_fee": float(settle_fee) if settle_fee is not None else None,
    }


def _next_fill_seq(db: ShelveDB, code_s: str) -> int:
    """指定銘柄の次の fill seq を返し、カウンタを進める (action_log とは別系統)。"""
    seq_k = _fill_seq_key(code_s)
    current = db.get(seq_k, 0)
    nxt = int(current) + 1
    db[seq_k] = nxt
    return nxt


# 再取込時に既存 fill へ後付けで埋めてよいフィールド (dedup_key に含まれず、
# 古い取込では欠けている派生情報)。値が None→非None のときだけ埋める。issue #387 Phase4b
_FILL_BACKFILL_FIELDS = ("tate_date", "tate_price", "settle_pl", "broker", "settle_fee")


# 後付けされるとエピソードの区切り・保有日数が変わるフィールド (issue #419 レビュー)。
# tate_date は carry_over 判定と hold_days の両方を決めるため、後から入ると
# 「通常ラウンド → 期首持越し」「保有日数が変わる」という形でエピソードの姿が変わる。
# 指紋は seq 列のハッシュなので後付けでは変化せず、strategy_drift が立たない。
_FILL_SHAPE_FIELDS = ("tate_date",)

# 「姿が変わったので要再確認」を表す指紋のセンチネル。実際の指紋は sha1 の先頭12桁
# (16進) なので、この値と衝突しない。
_FINGERPRINT_STALE = "stale-backfill"


def _backfill_fill(value: Dict[str, Any], fill: Dict[str, Any]) -> bool:
    """後続CSVで確定した fill の補完可能な値を反映する。"""
    updated = False
    for field in _FILL_BACKFILL_FIELDS:
        if value.get(field) is None and fill.get(field) is not None:
            value[field] = fill[field]
            updated = True
    # 楽天の未確定CSVは受渡金額を 0 として出す。後続CSVの確定値で置換する。
    if value.get("amount") == 0 and fill.get("amount") not in (None, 0):
        value["amount"] = fill["amount"]
        # 現引は確定時に単価も諸経費込みに変わる (dedup_key に単価を含めていない)
        if value.get("trade_kind") == "現引" and fill.get("price"):
            value["price"] = fill["price"]
        updated = True
    return updated


def _shape_changed_by_backfill(value: Dict[str, Any], fill: Dict[str, Any]) -> bool:
    """後付けでエピソードの姿 (区切り・保有日数) が変わるかを、埋める前に判定する。"""
    return any(value.get(f) is None and fill.get(f) is not None
               for f in _FILL_SHAPE_FIELDS)


def _invalidate_episode_fingerprints(db: ShelveDB, code_s: str) -> int:
    """指定銘柄のエピソード戦略から指紋を落とし、要再確認に落とす (flock 内から呼ぶ)。

    指紋を None にすると read 側 (build_fill_episodes) が strategy_drift を
    立てられなくなるため、代わりに空文字を入れて「焼いてあるが現在の姿と一致しない」
    状態を作る。seal_episode_fingerprints は fingerprint 未設定のものだけ拾うので、
    空文字を残すと再 seal されずに要再確認のまま残ってしまう。よって現在の指紋を
    知らないこの場では、確実に不一致になるセンチネルを入れる。

    戻り値: 印を立てたレコード数
    """
    touched = 0
    for key in list(db.keys()):
        if not key.startswith(KEY_EPISODE_STRATEGY_PREFIX):
            continue
        record = db[key]
        if not isinstance(record, dict) or not record.get("trade_idea"):
            continue
        episode_key = record.get("episode_key", key[len(KEY_EPISODE_STRATEGY_PREFIX):])
        if str(episode_key).split("|")[0] != code_s:
            continue
        if not record.get("fingerprint"):
            continue  # 未確定 (保有中) はもともと drift 判定の対象外
        record["fingerprint"] = _FINGERPRINT_STALE
        db[key] = record
        touched += 1
    return touched


def append_fill(
    fill: Dict[str, Any],
    *,
    db_path: Optional[str] = None,
) -> tuple:
    """fill を1件追記する (dedup_key で冪等)。

    同一 code_s に同じ dedup_key の fill が既にあればスキップ (取込済み)。ただし
    建玉情報など後続CSVで確定する値は既存レコードへ後付けする。
    新規なら _fill_seq を採番して保存する。

    Returns: (fill, is_new: bool) — is_new=False は重複スキップ (既存 fill を返す)
    """
    if not isinstance(fill, dict):
        raise TypeError(f"fill must be dict, got {type(fill).__name__}")
    code_s = normalize_code_s(fill["code_s"])
    dedup_key = fill["dedup_key"]
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            prefix = _fill_prefix_for(code_s)
            for key, value in db.items(prefix):
                if isinstance(value, dict) and value.get("dedup_key") == dedup_key:
                    # 埋める前に判定する (埋めた後では None→非None が消えて分からない)
                    shape_changed = _shape_changed_by_backfill(value, fill)
                    if _backfill_fill(value, fill):
                        db[key] = value
                        if shape_changed:
                            # 建日が後から入るとエピソードの区切り・保有日数が変わるが、
                            # 指紋 (seq 列のハッシュ) は変化しないので drift を検出できない。
                            # この銘柄の戦略ひもづけに要再確認の印を立てて、戦略別比較の
                            # 母数から外す (issue #419 レビュー)
                            n = _invalidate_episode_fingerprints(db, code_s)
                            if n:
                                log_print(
                                    "portfolio_shelve: 建日の後付けで要再確認",
                                    code_s, f"episodes={n}",
                                )
                    return value, False  # 既に取込済み (冪等)
            seq = _next_fill_seq(db, code_s)
            stored = dict(fill)
            stored["seq"] = seq
            db[_fill_key(code_s, seq)] = stored
    return stored, True


def list_fills(
    code_s: Optional[str] = None,
    *,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """fill を取得する。code_s 指定でその銘柄のみ、None で全銘柄。(code_s, seq) 昇順。"""
    if code_s is not None:
        validate_code_s(code_s)
        prefix = _fill_prefix_for(normalize_code_s(code_s))
    else:
        prefix = KEY_FILL_PREFIX
    path = _resolve_db_path(db_path)
    results: List[Dict[str, Any]] = []
    with ShelveDB(path) as db:
        for key, value in db.items(prefix):
            if not isinstance(value, dict):
                continue
            results.append(value)
    results.sort(key=lambda r: (r.get("code_s", ""), r.get("seq", 0)))
    return results


# ===========================================
# fill 建玉ラウンド (エピソード) 単位の振り返りメモ (issue #387 Phase2)
# ===========================================

def fill_episode_key(code_s: str, kind: str, first_seq: int) -> str:
    """fill エピソード (建玉ラウンド) を一意に識別するキーを組み立てる。

    キーは 銘柄+口座種別+ラウンド先頭 fill の seq。first_seq は建玉開始時に
    確定し、その後の買い増し・部分売り・返済・売却で fill が増えても不変。
    これにより:
      - 保有中に付けたメモが売却後 (close_date 確定) も同じキーで追える。
      - 同一銘柄・同一区分で同日に複数回ラウンドトリップしても、各ラウンドの
        先頭 seq は異なるためキーが衝突しない。
    fill の seq は銘柄内で単調増加する固有値 (append_fill が採番)。
    """
    normalized = normalize_code_s(code_s)
    return f"{normalized}|{kind}|{first_seq}"


def _fill_memo_storage_key(episode_key: str) -> str:
    return f"{KEY_FILL_MEMO_PREFIX}{episode_key}"


def get_fill_memo(episode_key: str, *, db_path: Optional[str] = None) -> str:
    """fill エピソードの振り返りメモを取得する。未設定は空文字。"""
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        value = db.get(_fill_memo_storage_key(episode_key))
    if isinstance(value, dict):
        return value.get("review_memo", "") or ""
    return ""


def set_fill_memo(episode_key: str, review_memo: str, *,
                  db_path: Optional[str] = None) -> None:
    """fill エピソードの振り返りメモを上書き保存する。空文字は削除扱い。"""
    if not isinstance(review_memo, str):
        raise TypeError(f"review_memo must be str, got {type(review_memo).__name__}")
    path = _resolve_db_path(db_path)
    storage_key = _fill_memo_storage_key(episode_key)
    with _flock(db_path):
        with ShelveDB(path) as db:
            if review_memo.strip() == "":
                if storage_key in db:
                    del db[storage_key]
            else:
                db[storage_key] = {
                    "episode_key": episode_key,
                    "review_memo": review_memo,
                    "updated_at": now_iso(),
                }
    log_print("portfolio_shelve: fill_memo 更新", episode_key)


def list_fill_memos(*, db_path: Optional[str] = None) -> Dict[str, str]:
    """全 fill エピソードメモを {episode_key: review_memo} で一括取得する。"""
    path = _resolve_db_path(db_path)
    results: Dict[str, str] = {}
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_FILL_MEMO_PREFIX):
            if not isinstance(value, dict):
                continue
            memo = value.get("review_memo", "") or ""
            if memo:
                results[value.get("episode_key", key[len(KEY_FILL_MEMO_PREFIX):])] = memo
    return results


# ===========================================
# エピソードに焼き付けた売買戦略 (issue #419)
# ===========================================

def episode_fingerprint(fills: List[Dict[str, Any]]) -> str:
    """エピソードの「姿」を表す指紋。所属 fill の seq 列のハッシュ。

    episode_key (code_s|kind|first_seq) は不変ではない。seq は約定日順ではなく
    取込順の追番で、エピソードは trade_date 順に再構成して min(seq) を first_seq と
    するため、過去約定の後追い取込でラウンドの区切りが変わるとキーが別のエピソードを
    指しうる。保存時の指紋を残しておけば、読み取り時の再計算と突き合わせて
    「キーは生きているが中身が変わった」ズレを検出できる。

    open_date と先頭 seq では不十分。1エピソードが後追い取込で2つに分裂した場合、
    先頭側は open_date も先頭 seq も元のまま残りうる。seq 列なら fill が抜ければ
    必ず変わる。
    """
    seqs = ",".join(str(f.get("seq")) for f in fills)
    return hashlib.sha1(seqs.encode("utf-8")).hexdigest()[:12]


def _episode_strategy_storage_key(episode_key: str) -> str:
    return f"{KEY_EPISODE_STRATEGY_PREFIX}{episode_key}"


def get_episode_strategy(episode_key: str, *,
                         db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """エピソードの戦略レコードを取得する。未設定 (未分類) は None。"""
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        value = db.get(_episode_strategy_storage_key(episode_key))
    return dict(value) if isinstance(value, dict) else None


def _append_strategy_history(db: ShelveDB, code_s: str, entry: Dict[str, Any]) -> None:
    """戦略の変更履歴を1件追記する (呼び出し側で _flock + ShelveDB を保持)。"""
    key = f"{KEY_STRATEGY_HISTORY_PREFIX}{code_s}"
    history = list(db.get(key) or [])
    history.append(entry)
    db[key] = history


def exit_rule_id(exit_rule: Dict[str, Any]) -> str:
    """出口ルールの識別子。出口アラートの cycle_id の末尾に入る。"""
    return json.dumps(exit_rule, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _strategy_change_context(db: ShelveDB, code_s: str, record: Dict[str, Any],
                             old_idea: str, new_idea: str) -> Dict[str, Any]:
    """保有中に戦略を変えた時点の出口ルールと防衛線の状態 (issue #492 5c)。

    呼び出し側で _flock + ShelveDB を保持する。後から復元できないものだけを残す:
    出口アラートは cycle_id に戦略と出口ルールを含むので戦略を変えると消え、
    戦略マスターの出口ルールは後から編集できる。終値と平均取得単価は日足と fill
    から計算できるので残さない。
    """
    def rule_of(name: str) -> Optional[Dict[str, Any]]:
        master = db.get(f"{KEY_TRADE_IDEA_PREFIX}{name}") if name else None
        rule = master.get("exit_rule") if isinstance(master, dict) else None
        return dict(rule) if isinstance(rule, dict) else None

    old_rule = rule_of(old_idea)
    alert = None
    state = db.get(_exit_alert_key(code_s))
    # 別の戦略や、出口ルールを編集する前の状態が残っていても写さない
    # (画面側の get_exit_alert_state が捨てる条件に合わせる)
    if (isinstance(state, dict) and old_rule is not None
            and str(state.get("cycle_id", "")).endswith(f"|{old_idea}|{exit_rule_id(old_rule)}")):
        events = [e for e in state.get("events") or [] if isinstance(e, dict)]
        alert = {
            "cycle_id": state["cycle_id"],
            "triggered": bool(state.get("triggered")),
            "first_date": events[0].get("date") if events else None,
            "event_count": len(events),
            "last_event": dict(events[-1]) if events else None,
        }
    return {"qty": record.get("qty"), "old_exit_rule": old_rule,
            "new_exit_rule": rule_of(new_idea), "exit_alert": alert}


def _ensure_strategy_history_baseline(db: ShelveDB) -> None:
    """履歴の記録開始時に、全銘柄の今の戦略を基準値 (source=baseline) として残す。

    呼び出し側で _flock + ShelveDB を保持し、戦略の変更を書き込む**前**に呼ぶ。
    基準値が無いと、開始後に一度も戦略を変えない銘柄や、開始直後に変えた銘柄の
    変更前の値を「建てた日に有効だった値」として引けない。2回目以降は何もしない。
    """
    if KEY_STRATEGY_HISTORY_META in db:
        return
    today = datetime.now(JST).date().isoformat()
    at = now_iso()
    for key in [k for k in db.keys() if k.startswith(KEY_RECORD_PREFIX)]:
        record = db[key]
        if not isinstance(record, dict):
            continue
        idea = (record.get("memo") or {}).get("trade_idea") or ""
        if not idea:
            continue
        _append_strategy_history(db, record.get("code_s") or key[len(KEY_RECORD_PREFIX):], {
            "scope": "stock", "effective_date": today, "recorded_at": at,
            "old": "", "new": idea, "source": "baseline", "reason": "",
        })
    db[KEY_STRATEGY_HISTORY_META] = {"started": today}
    log_print("portfolio_shelve: 戦略の変更履歴を開始", today)


def ensure_strategy_history_baseline(*, db_path: Optional[str] = None) -> str:
    """履歴の基準値を確保し、記録開始日を返す。"""
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            _ensure_strategy_history_baseline(db)
            return db[KEY_STRATEGY_HISTORY_META]["started"]


def list_strategy_history(code_s: str, *, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """銘柄の戦略の変更履歴 (追記順)。"""
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        return [dict(h) for h in db.get(f"{KEY_STRATEGY_HISTORY_PREFIX}{normalize_code_s(code_s)}") or []]


def _append_list(db: ShelveDB, key: str, entry: Dict[str, Any]) -> None:
    """追記のみのリストに1件足す (呼び出し側で _flock + ShelveDB を保持)。"""
    db[key] = list(db.get(key) or []) + [entry]


def _stage_history_entry(current_memo: Dict[str, Any],
                         fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """メモ更新がステージの変更・据え置きに当たれば、履歴の1件を返す (issue #580)。

    ステージの値が変われば change。値は同じで更新日 (last_research_update) だけ
    変われば confirm (チャート一覧の「据え置き」や更新日の手入力)。他のメモと一緒に
    更新日が変わったときは、ステージを見直したとは限らないので confirm にしない。
    """
    old = current_memo.get("stage", "") or ""
    new = fields.get("stage", old)
    if new != old:
        kind = "change"
    elif (old and not set(fields) - {"stage", "last_research_update"}
          and fields.get("last_research_update", "") != (current_memo.get("last_research_update") or "")):
        kind = "confirm"
    else:
        return None
    return {"date": datetime.now(JST).date().isoformat(), "recorded_at": now_iso(),
            "kind": kind, "old": old, "new": new}


def list_stage_history(code_s: str, *, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """銘柄のステージの変更履歴 (追記順、issue #580)。"""
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        return [dict(h) for h in db.get(f"{KEY_STAGE_HISTORY_PREFIX}{normalize_code_s(code_s)}") or []]


def append_stage_llm(code_s: str, entry: Dict[str, Any], *, db_path: Optional[str] = None) -> None:
    """LLM が読んだステージを1件追記する (issue #580)。人のラベル (memo.stage) には触れない。"""
    normalized = normalize_code_s(code_s)
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            _append_list(db, f"{KEY_STAGE_LLM_PREFIX}{normalized}", dict(entry))


def latest_stage_llm_map(*, db_path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """銘柄ごとの、LLM の最新の読み取り (issue #580)。読み取りの無い銘柄は含まない。"""
    path = _resolve_db_path(db_path)
    out: Dict[str, Dict[str, Any]] = {}
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_STAGE_LLM_PREFIX):
            if isinstance(value, list) and value:
                out[key[len(KEY_STAGE_LLM_PREFIX):]] = dict(value[-1])
    return out


def _add_weekdays(day: str, n: int) -> str:
    """day から n 平日後の日付 (祝日カレンダーは持たない方針なので平日で数える)。"""
    d = date.fromisoformat(day)
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d.isoformat()


def strategy_effective_at(history: List[Dict[str, Any]], open_date: str,
                          *, window_weekdays: int = 5) -> Optional[str]:
    """銘柄の戦略の履歴から、建てた日に有効だった戦略を返す (issue #492 5d)。

    open_date 以前に有効になった最後の値。空 (買ってから「1保」にして戦略を
    付けた) なら、open_date の後 window_weekdays 平日以内に最初に付いた値。
    それより後に付いた値は入った時点の意図とみなさず None を返す。
    基準値は記録開始時点の既存の値なので、有効日にかかわらず最初に並べる
    (開始後に過去日付で記録した変更より後ろに来ると、変更前の値に巻き戻る)。
    """
    def order(h: Dict[str, Any]) -> tuple:
        eff = "" if h.get("source") == "baseline" else h.get("effective_date") or ""
        return (eff, h.get("recorded_at") or "")

    stock = sorted((h for h in history if h.get("scope") == "stock"), key=order)
    value = ""
    for h in stock:
        if order(h)[0] <= open_date:
            value = h.get("new") or ""
    if value:
        return value
    limit = _add_weekdays(open_date, window_weekdays)
    for h in stock:
        if open_date < order(h)[0] <= limit and h.get("new"):
            return h["new"]
    return None


def set_episode_strategy(episode_key: str, trade_idea: str, *,
                         source: str = "manual",
                         reason: str = "",
                         fingerprint: Optional[str] = None,
                         hold_days: Optional[int] = None,
                         db_path: Optional[str] = None) -> None:
    """エピソードに戦略を焼き付ける。空文字はキー削除 (未分類に戻す)。

    「未分類 = キーが存在しない」の1通りだけを不変条件とする。trade_idea="" の
    レコードを残すと、銘柄単位の一括付与 (未設定のみ埋める) から漏れ、二度と
    一括付与で拾えないエピソードが生まれるため、入口でここに正規化する。

    値は戦略マスター登録済みのみ許可 (update_memo の trade_idea 検証と同じ厳しさ)。
    fill_memo が自由文字列なのは振り返りメモだからで、戦略は集計キーなので同列に
    扱わない。ただし現に入っている値と同じなら許容する (旧値の救済)。

    fingerprint はクローズ済みエピソードの場合のみ呼び出し側が渡す。保有中は
    買い増し・部分利確で seq 列が伸びるのが正常動作なので None (未確定) とし、
    クローズ確定後に seal_episode_fingerprints() が焼き付ける。

    hold_days も同様にクローズ済みのみ。戦略マスターの time_horizon が後から
    変更されたときの再評価に使う (エピソード再構成を portfolio_shelve に持ち込まず、
    判定に必要な保有日数だけを焼き付けておく)。
    """
    if not isinstance(trade_idea, str):
        raise TypeError(f"trade_idea must be str, got {type(trade_idea).__name__}")
    if source not in ("seed", "manual", "entry"):
        raise ValueError(
            f"source {source!r} は無効です (許容値: ['seed', 'manual', 'entry'])")
    path = _resolve_db_path(db_path)
    storage_key = _episode_strategy_storage_key(episode_key)
    normalized = trade_idea.strip()

    def log_change(db: ShelveDB, old: str) -> None:
        # issue #492: 値が変わるときだけ残す (seal が同じ値で指紋を焼く呼び出しは除く)。
        # 有効日は付けた日。入った時点の意図は銘柄の戦略の履歴から引く (5d)
        if old == normalized:
            return
        _append_strategy_history(db, episode_key.split("|")[0], {
            "scope": "episode", "episode_key": episode_key,
            "effective_date": datetime.now(JST).date().isoformat(), "recorded_at": now_iso(),
            "old": old, "new": normalized, "source": source, "reason": reason,
        })

    with _flock(db_path):
        with ShelveDB(path) as db:
            current = db.get(storage_key)
            current_idea = current.get("trade_idea") if isinstance(current, dict) else None
            if normalized == "":
                if storage_key in db:
                    del db[storage_key]
                    log_change(db, current_idea or "")
                    log_print("portfolio_shelve: episode_strategy 削除", episode_key)
                return
            if normalized != current_idea and not _trade_idea_exists(db, normalized):
                raise ValueError(
                    f"portfolio_shelve: trade_idea {normalized!r} はマスター未登録のため"
                    f"新規付与できません"
                )
            log_change(db, current_idea or "")
            db[storage_key] = {
                "episode_key": episode_key,
                "trade_idea": normalized,
                "source": source,
                "fingerprint": fingerprint,
                "hold_days": hold_days,
                "updated_at": now_iso(),
            }
    log_print("portfolio_shelve: episode_strategy 更新", episode_key, normalized)


def list_episode_strategies(*, db_path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """全エピソード戦略を {episode_key: record} で一括取得する。"""
    path = _resolve_db_path(db_path)
    results: Dict[str, Dict[str, Any]] = {}
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_EPISODE_STRATEGY_PREFIX):
            if not isinstance(value, dict):
                continue
            if not value.get("trade_idea"):
                continue
            episode_key = value.get("episode_key", key[len(KEY_EPISODE_STRATEGY_PREFIX):])
            results[episode_key] = dict(value)
    return results


def _fill_strategy_storage_key(code_s: str, seq: int) -> str:
    return f"{KEY_FILL_STRATEGY_PREFIX}{code_s}|{int(seq)}"


def set_fill_strategies(code_s: str, seqs: List[int], trade_idea: str, *,
                        reason: str = "",
                        db_path: Optional[str] = None) -> None:
    """建て側の fill (ロット) に戦略を付ける。空文字は上書きを消す (issue #492 段階2)。

    seqs 全部に同じ値を書く。1本の信用返済が複数の建て fill をまとめて返済した
    往復行は建て fill が複数あり、行単位で付け替えるため。値は戦略マスター登録済みのみ
    (set_episode_strategy と同じ厳しさ)。値が変わったら変更履歴に1件残す。

    「エピソードの戦略と違うときだけ保存する」の判断は呼び出し側 (ルート) で行う。
    ここはエピソードを知らないので、渡された値をそのまま書く。
    """
    if not isinstance(trade_idea, str):
        raise TypeError(f"trade_idea must be str, got {type(trade_idea).__name__}")
    validate_code_s(code_s)
    seqs = [int(q) for q in seqs]
    if not seqs:
        raise ValueError("seqs が空です")
    normalized = trade_idea.strip()
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            if normalized and not _trade_idea_exists(db, normalized):
                raise ValueError(
                    f"portfolio_shelve: trade_idea {normalized!r} はマスター未登録のため"
                    f"付与できません"
                )
            olds = [(db.get(_fill_strategy_storage_key(code_s, q)) or {}).get("trade_idea", "")
                    for q in seqs]
            if all(old == normalized for old in olds):
                return
            for q in seqs:
                key = _fill_strategy_storage_key(code_s, q)
                if not normalized:
                    if key in db:
                        del db[key]
                    continue
                db[key] = {
                    "code_s": code_s, "seq": q, "trade_idea": normalized, "source": "manual",
                    # 後付けかどうかは、付けた日と建てた日の差で読み取り側が判定する
                    "assigned_at": datetime.now(JST).date().isoformat(),
                    "updated_at": now_iso(),
                }
            _append_strategy_history(db, code_s, {
                "scope": "lot", "seqs": seqs,
                "effective_date": datetime.now(JST).date().isoformat(), "recorded_at": now_iso(),
                "old": olds[0], "new": normalized, "source": "manual", "reason": reason,
            })
    log_print("portfolio_shelve: fill_strategy 更新", code_s, seqs, normalized or "(削除)")


def list_fill_strategies(*, db_path: Optional[str] = None) -> Dict[Tuple[str, int], Dict[str, Any]]:
    """ロットの戦略を {(code_s, seq): record} で一括取得する。"""
    path = _resolve_db_path(db_path)
    results: Dict[Tuple[str, int], Dict[str, Any]] = {}
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_FILL_STRATEGY_PREFIX):
            if not isinstance(value, dict) or not value.get("trade_idea"):
                continue
            results[(value["code_s"], int(value["seq"]))] = dict(value)
    return results


def set_lot_match(code_s: str, buy_seqs: List[int], sell_seq: Optional[int], *,
                  db_path: Optional[str] = None) -> None:
    """現物の買いロット (buy_seqs) を、決済した売り (sell_seq) に結びつける。

    sell_seq=None で buy_seqs の指定を消す (FIFO に戻す)。同じ銘柄の他の買いの指定は
    残す。指定が成り立つか (同じエピソード・売りが後・空きがある) はルートで確かめる。
    """
    validate_code_s(code_s)
    buy_seqs = [int(q) for q in buy_seqs]
    if not buy_seqs:
        raise ValueError("buy_seqs が空です")
    key = f"{KEY_LOT_MATCH_PREFIX}{code_s}"
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            pairs = dict((db.get(key) or {}).get("pairs") or {})
            for q in buy_seqs:
                if sell_seq is None:
                    pairs.pop(str(q), None)
                else:
                    pairs[str(q)] = int(sell_seq)
            if pairs:
                db[key] = {"pairs": pairs, "updated_at": now_iso()}
            elif key in db:
                del db[key]
    log_print("portfolio_shelve: lot_match 更新", code_s, buy_seqs,
              sell_seq if sell_seq is not None else "(FIFO)")


def list_lot_matches(*, db_path: Optional[str] = None) -> Dict[str, Dict[int, int]]:
    """手で結びつけた買いと売りを {code_s: {買いの seq: 売りの seq}} で一括取得する。"""
    path = _resolve_db_path(db_path)
    results: Dict[str, Dict[int, int]] = {}
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_LOT_MATCH_PREFIX):
            if not isinstance(value, dict):
                continue
            results[key[len(KEY_LOT_MATCH_PREFIX):]] = {
                int(b): int(s) for b, s in (value.get("pairs") or {}).items()}
    return results


def _rewrite_trade_idea_in_fills(db: ShelveDB, old_name: str, new_name: Optional[str]) -> int:
    """全 fill_strategy:* の trade_idea を追従させる (_rewrite_trade_idea_in_episodes と対)。

    new_name=None (戦略削除) は上書きを消し、ロットをエピソードの戦略に戻す。
    追従しないと、改名後に成績が旧名・新名に割れ、削除済みの戦略で集計が残る。
    呼び出し側で _flock + ShelveDB セッションを保持していること前提。
    """
    affected = 0
    for key in [k for k in db.keys() if k.startswith(KEY_FILL_STRATEGY_PREFIX)]:
        record = db[key]
        if not isinstance(record, dict) or record.get("trade_idea") != old_name:
            continue
        if new_name is None:
            del db[key]
            _append_strategy_history(db, record["code_s"], {
                "scope": "lot", "seqs": [record["seq"]],
                "effective_date": datetime.now(JST).date().isoformat(), "recorded_at": now_iso(),
                "old": old_name, "new": "", "source": "master_delete",
                "reason": "戦略マスターから削除",
            })
        else:
            db[key] = {**record, "trade_idea": new_name, "updated_at": now_iso()}
        affected += 1
    return affected


def _trade_idea_exists(db: ShelveDB, name: str) -> bool:
    """戦略マスターに name が登録されているか (flock 内から呼ぶ)。"""
    return _trade_idea_key(name) in db


# time_horizon ごとに許容する保有日数 (下限, 上限)。None は制限なし。
# 戦略の時間軸と実際の保有期間が矛盾するものをシードしないための足切り。
# 例: 「中長期ファンダ」を 0〜7日の回転に付けると、その戦略の平均保有日数が
# 数日になり戦略定義が崩壊する。汚れた集計は空欄より有害という判断。
TIME_HORIZON_HOLD_DAYS = {
    "短期": (None, 20),
    "中期": (10, 180),
    "中長期": (30, None),
    "長期": (30, None),
    "恒常": (None, None),
    "": (None, None),
}


def is_hold_days_consistent(time_horizon: str, hold_days: Optional[int]) -> bool:
    """保有日数が戦略の time_horizon と矛盾しないか。

    hold_days=None (保有中で未確定、または日数不明) は判定できないので True。
    """
    if hold_days is None:
        return True
    lo, hi = TIME_HORIZON_HOLD_DAYS.get(time_horizon, (None, None))
    if lo is not None and hold_days < lo:
        return False
    if hi is not None and hold_days > hi:
        return False
    return True


def _drop_inconsistent_seeds(db: ShelveDB, name: str, time_horizon: str) -> int:
    """time_horizon と矛盾する source=seed のエピソード戦略をキーごと削除する。

    人が確認した manual は対象外 (機械が人の判断を覆さない)。
    呼び出し側で _flock + ShelveDB セッションを保持していること前提。

    戻り値: 未分類に戻したエピソード数
    """
    dropped = 0
    keys = [k for k in db.keys() if k.startswith(KEY_EPISODE_STRATEGY_PREFIX)]
    for key in keys:
        record = db[key]
        if not isinstance(record, dict):
            continue
        if record.get("trade_idea") != name or record.get("source") != "seed":
            continue
        if is_hold_days_consistent(time_horizon, record.get("hold_days")):
            continue
        del db[key]
        dropped += 1
    return dropped


# ===========================================
# issue #397: ポートフォリオCSV由来の保有スナップショット (position レイヤー)
# ===========================================

# 期待するソース一式 (broker, kind)。1ファイルがその (broker, kind) の
# 全口座区分を網羅する前提 (楽天現物は実データで確認済み、SBI現物はユーザー確認済み)。
EXPECTED_POSITION_SOURCES = (
    ("楽天", "現物"),
    ("楽天", "信用"),
    ("SBI", "現物"),
    ("SBI", "信用"),
)

POSITION_KINDS = frozenset({"現物", "信用", "信用売建"})


def _position_key(broker: str, account: str, kind: str, code_s: str) -> str:
    return f"{KEY_POSITION_PREFIX}{broker}:{account}:{kind}:{normalize_code_s(code_s)}"


def _position_source_key(broker: str, account: str, kind: str) -> str:
    return f"{KEY_POSITION_SOURCE_PREFIX}{broker}:{account}:{kind}"


def upsert_position(
    broker: str,
    account: str,
    kind: str,
    code_s: str,
    qty: int,
    *,
    avg_price: Optional[float] = None,
    price: Optional[float] = None,
    as_of: str,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """CSV由来の保有残高スナップショットを (broker, account, kind, code_s) 単位で上書き保存する。

    price は CSV の現在値 (issue #605)。銘柄 DB に終値が無い ETF の終値の代わりに使う。

    fill と異なり履歴を持たない (最新のみ)。kind="信用売建" は merged_qty の
    集計対象から除外される (issue #397 §2-0: 空売りは検出のみ)。
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    if kind not in POSITION_KINDS:
        raise ValueError(f"invalid kind: {kind!r} (許容値: {sorted(POSITION_KINDS)})")
    if not isinstance(qty, int) or qty < 0:
        raise ValueError(f"qty must be int >= 0, got {qty!r}")
    validate_as_of(as_of)
    entry = {
        "code_s": normalized,
        "broker": broker,
        "account": account,
        "kind": kind,
        "qty": qty,
        "avg_price": float(avg_price) if avg_price is not None else None,
        "price": float(price) if price is not None else None,
        "as_of": as_of,
        "imported_at": now_iso(),
    }
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            db[_position_key(broker, account, kind, normalized)] = entry
    return entry


def list_positions(
    code_s: Optional[str] = None,
    *,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """position を取得する。code_s 指定でその銘柄のみ、None で全件。"""
    if code_s is not None:
        validate_code_s(code_s)
    normalized = normalize_code_s(code_s) if code_s is not None else None
    path = _resolve_db_path(db_path)
    results: List[Dict[str, Any]] = []
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_POSITION_PREFIX):
            if not isinstance(value, dict):
                continue
            if normalized is not None and value.get("code_s") != normalized:
                continue
            results.append(value)
    results.sort(key=lambda r: (r.get("code_s", ""), r.get("broker", ""), r.get("account", ""), r.get("kind", "")))
    return results


def delete_positions_for_source(
    broker: str,
    kind: str,
    *,
    db_path: Optional[str] = None,
) -> int:
    """指定 broker/kind の前回 position スナップショットを削除する。"""
    target_kinds = {kind}
    if kind == "信用":
        target_kinds.add("信用売建")
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            keys = [
                key for key, value in db.items(KEY_POSITION_PREFIX)
                if isinstance(value, dict)
                and value.get("broker") == broker
                and value.get("kind") in target_kinds
            ]
            for key in keys:
                del db[key]
    return len(keys)


def delete_position_sources_for_source(
    broker: str,
    kind: str,
    *,
    db_path: Optional[str] = None,
) -> int:
    """指定 broker/kind の前回 position_source メタデータを全口座分削除する。"""
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            keys = [
                key for key, value in db.items(KEY_POSITION_SOURCE_PREFIX)
                if isinstance(value, dict)
                and value.get("broker") == broker
                and value.get("kind") == kind
            ]
            for key in keys:
                del db[key]
    return len(keys)


def upsert_position_source(
    broker: str,
    account: str,
    kind: str,
    *,
    as_of: str,
    row_count: int,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """ソース単位 (broker, account, kind) の取込メタを上書き保存する。

    covered 判定 (§5-2) の材料。銘柄が0件のソース (全部売った口座) も
    row_count=0 で記録できる。
    """
    validate_as_of(as_of)
    entry = {
        "broker": broker,
        "account": account,
        "kind": kind,
        "as_of": as_of,
        "row_count": row_count,
        "imported_at": now_iso(),
    }
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            db[_position_source_key(broker, account, kind)] = entry
    return entry


def list_position_sources(*, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """全 position_source を取得する。"""
    path = _resolve_db_path(db_path)
    results: List[Dict[str, Any]] = []
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_POSITION_SOURCE_PREFIX):
            if not isinstance(value, dict):
                continue
            results.append(value)
    results.sort(key=lambda r: (r.get("broker", ""), r.get("account", ""), r.get("kind", "")))
    return results


def compute_merged_qty(
    code_s: str,
    *,
    db_path: Optional[str] = None,
) -> int:
    """指定銘柄の position を合算した総保有株数を返す (issue #397 §5-2)。

    kind="信用売建" (空売り) は合算から除外する。
    """
    total = 0
    for pos in list_positions(code_s, db_path=db_path):
        if pos.get("kind") == "信用売建":
            continue
        total += pos.get("qty", 0)
    return total


def is_covered(
    code_s: str,
    *,
    expected_sources: tuple = EXPECTED_POSITION_SOURCES,
    db_path: Optional[str] = None,
) -> bool:
    """指定銘柄が covered (4ソース全てが取込済み) かどうかを判定する。

    - 期待する (broker, kind) それぞれについて position_source が存在すること
    - 当該銘柄が「信用売建」の position を持つ場合は強制的に False
      (空売りは自動更新対象外、issue #397 §2-0)

    position_source の as_of は一致を要求しない (issue #397 Phase3b:
    楽天だけ今回更新し SBI は前回分を引き継ぐ、といった部分更新を許容するため)。
    位置情報の有無 (position) 自体はソース側に銘柄が無い (=保有ゼロ) 場合も
    正常なので判定に使わない。判定材料は position_source (ソースが取り込まれたか) のみ。
    """
    positions = list_positions(code_s, db_path=db_path)
    if any(p.get("kind") == "信用売建" for p in positions):
        return False

    sources = list_position_sources(db_path=db_path)
    source_map = {(s["broker"], s["kind"]): s for s in sources}
    for broker, kind in expected_sources:
        if (broker, kind) not in source_map:
            return False
    return True


def _pending_in_key(code_s: str) -> str:
    return f"{KEY_PENDING_IN_PREFIX}{normalize_code_s(code_s)}"


def upsert_pending_in(
    code_s: str,
    qty: int,
    as_of: str,
    *,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """CSV取込で検出したが trade_idea 未設定の新規保有を保留キューに積む (issue #397 Phase2)。

    同一銘柄は最新の qty/as_of で上書き (複数回の取込で同じ銘柄が検出され続けても重複しない)。
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    entry = {
        "code_s": normalized,
        "qty": int(qty),
        "as_of": as_of,
        "detected_at": now_iso(),
    }
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            db[_pending_in_key(normalized)] = entry
    return entry


def list_pending_in(*, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """保留キュー全件を返す (issue #397 Phase2)。"""
    path = _resolve_db_path(db_path)
    results: List[Dict[str, Any]] = []
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_PENDING_IN_PREFIX):
            if not isinstance(value, dict):
                continue
            results.append(value)
    results.sort(key=lambda r: r.get("code_s", ""))
    return results


def remove_pending_in(code_s: str, *, db_path: Optional[str] = None) -> bool:
    """保留キューから1件削除する (確定して 1保 に遷移したとき、または CSV側で
    merged_qty が0に戻ったときに呼ぶ)。存在しなければ False。"""
    validate_code_s(code_s)
    key = _pending_in_key(code_s)
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            if key not in db:
                return False
            del db[key]
    return True
# 株式分割・併合の換算比率キャッシュ (issue #398)
# ===========================================

def _split_adj_storage_key(code_s: str) -> str:
    return f"{KEY_SPLIT_ADJ_PREFIX}{normalize_code_s(code_s)}"


def get_split_adjustments(code_s: str, *, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """銘柄の分割・併合イベントを ex_date 昇順で返す (未登録なら空リスト)。

    各要素は {"ex_date": "YYYY-MM-DD", "ratio": float}。ratio は新株数/旧株数
    (0.05 = 20株->1株併合、2.0 = 1株->2株分割)。
    """
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        value = db.get(_split_adj_storage_key(code_s))
    if not isinstance(value, dict):
        return []
    events = value.get("events") or []
    return sorted(events, key=lambda e: e["ex_date"])


def list_all_split_adjustments(*, db_path: Optional[str] = None) -> Dict[str, List[Dict[str, Any]]]:
    """全銘柄の分割・併合イベントを {code_s: [events...]} で一括取得する。

    build_fill_episodes の全銘柄ループで銘柄ごとに DB を開き直す N+1 を避けるため。
    """
    path = _resolve_db_path(db_path)
    results: Dict[str, List[Dict[str, Any]]] = {}
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_SPLIT_ADJ_PREFIX):
            if not isinstance(value, dict):
                continue
            events = value.get("events") or []
            if events:
                code_s = value.get("code_s", key[len(KEY_SPLIT_ADJ_PREFIX):])
                results[code_s] = sorted(events, key=lambda e: e["ex_date"])
    return results


def add_split_adjustment(code_s: str, ex_date: str, ratio: float, *,
                         db_path: Optional[str] = None) -> Dict[str, Any]:
    """分割・併合イベントを1件追加する (同一 ex_date は上書き、dedup)。

    登録すると同銘柄の split_pending_review (未登録の疑いマーク) も解除する。
    """
    if not _ACTION_DATE_RE.match(ex_date):
        raise ValueError(f"ex_date は YYYY-MM-DD 形式で指定してください: {ex_date!r}")
    if not isinstance(ratio, (int, float)) or not math.isfinite(ratio) or ratio <= 0:
        raise ValueError(f"ratio must be > 0, got {ratio!r}")
    path = _resolve_db_path(db_path)
    storage_key = _split_adj_storage_key(code_s)
    pending_key = _split_pending_review_storage_key(code_s)
    with _flock(db_path):
        with ShelveDB(path) as db:
            value = db.get(storage_key)
            events = list(value.get("events", [])) if isinstance(value, dict) else []
            events = [e for e in events if e["ex_date"] != ex_date]
            events.append({"ex_date": ex_date, "ratio": float(ratio)})
            events.sort(key=lambda e: e["ex_date"])
            stored = {
                "code_s": normalize_code_s(code_s),
                "events": events,
                "updated_at": now_iso(),
                "source": "yfinance",
            }
            db[storage_key] = stored
            # pending は銘柄単位ではなくイベント日単位で解除する。同一銘柄に複数の
            # 未登録イベントがある状態で1件だけ登録した場合、残りのイベントの
            # pending フラグは消さない (PRレビュー #405 P1 対応)。"unknown" は
            # yfinance 取得失敗時に ex_date 不明のまま積まれたマーカーで、以後
            # ex_date が判明して登録できた時点で「不明だった」状態は解消したとみなし
            # 合わせて解除する (PRレビュー対応: unknown は ex_date と一致しないため
            # 残り続け、以後も保有中エピソードの残高・損益が非表示のままになる)。
            pending_value = db.get(pending_key)
            if isinstance(pending_value, dict):
                spans = pending_value.get("spans", {}) or {}
                ratios = pending_value.get("ratios", {}) or {}

                def _covered(marker: str) -> bool:
                    """登録済みイベントがこの暫定マーカーの乖離を説明しきれるか。

                    週足照合の暫定日は「後側の約定日」であって実際の権利落ち日では
                    ないため、日付一致では解除できない。検出区間 (before, after] に
                    入る登録イベントを集め、その比率の積が観測比率と一致して初めて
                    解除する (PRレビュー #440 P1・2周目 P2 対応)。

                    区間内に複数の分割があるとき1件登録しただけで解除すると、残る
                    分割が未登録のまま誤った残高・損益が集計へ戻ってしまうため、
                    日付だけでは判定しない。観測比率が無い古いレコードは、日付が
                    区間に入るかだけで判定する (従来動作)。
                    """
                    span = spans.get(marker)
                    if not span or len(span) != 2:
                        return False
                    if not (span[0] < ex_date <= span[1]):
                        return False
                    observed = ratios.get(marker)
                    if observed is None:
                        return True
                    # この区間に入る登録済みイベント (今回の分を含む) の積。
                    product = 1.0
                    for ev in events:
                        if span[0] < ev["ex_date"] <= span[1]:
                            product *= ev["ratio"]
                    if product <= 0 or observed <= 0:
                        return False
                    # 比率は推定値なので厳密一致は求めない (10% の許容)。
                    return abs(math.log(product / observed)) < math.log(1.1)

                remaining = [d for d in pending_value.get("ex_dates", [])
                            if d != ex_date and d != "unknown" and not _covered(d)]
                if remaining:
                    pending_value["ex_dates"] = remaining
                    pending_value["spans"] = {k: v for k, v in spans.items()
                                              if k in remaining}
                    pending_value["ratios"] = {k: v for k, v in ratios.items()
                                               if k in remaining}
                    db[pending_key] = pending_value
                else:
                    del db[pending_key]
    log_print("portfolio_shelve: split_adj 登録", code_s, ex_date, ratio)
    return stored


def _split_pending_review_storage_key(code_s: str) -> str:
    return f"{KEY_SPLIT_PENDING_REVIEW_PREFIX}{normalize_code_s(code_s)}"


def _split_rejected_review_storage_key(code_s: str) -> str:
    return f"{KEY_SPLIT_REJECTED_REVIEW_PREFIX}{normalize_code_s(code_s)}"


def mark_split_pending_review(code_s: str, *, reason: str, ex_date: Optional[str] = None,
                              span: Optional[Tuple[str, str]] = None,
                              ratio: Optional[float] = None,
                              db_path: Optional[str] = None) -> None:
    """--check-splits の (a)/(b) 検知結果を、webapp からも見える形で残す。

    build_fill_episodes は yfinance を呼ばないため、単価ジャンプが無く
    エピソード期間総当たりチェックでのみ見つかったケース (9252 相当) を検知できない。
    この拒否リストに載せておけば、次回 webapp 表示時にも split_suspect を
    付与できる (yfinance 呼び出しなし)。

    ex_date (yfinance が示す権利落ち日) が分かれば ex_dates リストに積む。
    add_split_adjustment はイベント単位で ex_dates から解除するため、同一銘柄に
    複数の未登録イベントがあっても、登録済みの日付だけが解除される
    (PRレビュー #405 P1 対応: 銘柄単位で丸ごと解除すると、他の未登録イベントの
    警告が消えてしまう)。ex_date 不明 (単価ジャンプ検知は yfinance 未参照でも
    呼ばれる) の場合は "unknown" として積み、build_fill_episodes 側は
    ex_dates の有無に関わらず銘柄が pending なら警告する (安全側)。

    span (before_date, after_date) は検出できた区間、ratio はその区間で観測された
    換算比率。週足照合は実際の権利落ち日を知らず「後側の約定日」を暫定 ex_date として
    積むため、正しい権利落ち日 (通常は2約定日の間) を登録しても日付が一致せず暫定
    マーカーが残り続ける。区間を持たせておけば add_split_adjustment 側で解除できる
    (PRレビュー #440 P1 対応)。

    比率も持つのは、区間内に複数の分割がある場合に1件登録しただけで区間全体を
    解除してしまわないため。登録済み比率の積が観測比率を説明できて初めて解除する
    (PRレビュー #440 2周目 P2 対応)。
    """
    path = _resolve_db_path(db_path)
    pending_key = _split_pending_review_storage_key(code_s)
    with _flock(db_path):
        with ShelveDB(path) as db:
            value = db.get(pending_key)
            ex_dates = list(value.get("ex_dates", [])) if isinstance(value, dict) else []
            spans = dict(value.get("spans", {})) if isinstance(value, dict) else {}
            ratios = dict(value.get("ratios", {})) if isinstance(value, dict) else {}
            marker = ex_date or "unknown"
            if marker not in ex_dates:
                ex_dates.append(marker)
            if span is not None:
                spans[marker] = [span[0], span[1]]
            if ratio is not None:
                ratios[marker] = float(ratio)
            db[pending_key] = {
                "code_s": normalize_code_s(code_s),
                "reason": reason,
                "ex_dates": ex_dates,
                "spans": spans,
                "ratios": ratios,
                "marked_at": now_iso(),
            }


def mark_split_rejected_review(code_s: str, *, reason: str, ex_date: Optional[str] = None,
                               db_path: Optional[str] = None) -> None:
    """分割・併合ではないと判断した検知結果を再検出抑止用に保存する。"""
    if ex_date is not None and ex_date != "unknown" and not _ACTION_DATE_RE.match(ex_date):
        raise ValueError(f"ex_date は YYYY-MM-DD 形式で指定してください: {ex_date!r}")
    path = _resolve_db_path(db_path)
    rejected_key = _split_rejected_review_storage_key(code_s)
    with _flock(db_path):
        with ShelveDB(path) as db:
            value = db.get(rejected_key)
            ex_dates = list(value.get("ex_dates", [])) if isinstance(value, dict) else []
            marker = ex_date or "unknown"
            if marker not in ex_dates:
                ex_dates.append(marker)
            db[rejected_key] = {
                "code_s": normalize_code_s(code_s),
                "reason": reason,
                "ex_dates": ex_dates,
                "marked_at": now_iso(),
            }


def clear_split_pending_review(code_s: str, *, ex_date: Optional[str] = None,
                               db_path: Optional[str] = None) -> bool:
    """split_pending_review を手動解除する。

    ex_date 指定時はその日付だけを解除し、未指定なら同銘柄の pending を全解除する。
    分割・併合ではないと判断した誤検知を解除するための操作。
    """
    if ex_date is not None and ex_date != "unknown" and not _ACTION_DATE_RE.match(ex_date):
        raise ValueError(f"ex_date は YYYY-MM-DD 形式で指定してください: {ex_date!r}")
    path = _resolve_db_path(db_path)
    pending_key = _split_pending_review_storage_key(code_s)
    with _flock(db_path):
        with ShelveDB(path) as db:
            value = db.get(pending_key)
            if not isinstance(value, dict):
                return False
            if ex_date is None:
                del db[pending_key]
                return True
            remaining = [d for d in value.get("ex_dates", []) if d != ex_date]
            if len(remaining) == len(value.get("ex_dates", [])):
                return False
            if remaining:
                value["ex_dates"] = remaining
                db[pending_key] = value
            else:
                del db[pending_key]
            return True


def reject_split_pending_review(code_s: str, *, ex_date: Optional[str] = None,
                                reason: str = "分割ではないと判断",
                                db_path: Optional[str] = None) -> bool:
    """pending_review を却下し、同じイベントを再検出しないよう保存する。"""
    if ex_date is not None:
        mark_split_rejected_review(code_s, reason=reason, ex_date=ex_date, db_path=db_path)
        clear_split_pending_review(code_s, ex_date=ex_date, db_path=db_path)
        return True

    pending_events = list_pending_review_events(db_path=db_path).get(normalize_code_s(code_s), [])
    if pending_events:
        for marker in pending_events:
            mark_split_rejected_review(code_s, reason=reason, ex_date=marker, db_path=db_path)
    else:
        mark_split_rejected_review(code_s, reason=reason, db_path=db_path)
        return True
    return clear_split_pending_review(code_s, db_path=db_path)


def list_pending_review_codes(*, db_path: Optional[str] = None) -> List[str]:
    """split_pending_review が付いている銘柄コードの一覧を返す。"""
    path = _resolve_db_path(db_path)
    codes = []
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_SPLIT_PENDING_REVIEW_PREFIX):
            if isinstance(value, dict):
                codes.append(value.get("code_s", key[len(KEY_SPLIT_PENDING_REVIEW_PREFIX):]))
    return codes


def list_pending_review_events(*, db_path: Optional[str] = None) -> Dict[str, List[str]]:
    """split_pending_review の未登録イベント日を銘柄別に返す。

    ex_date 不明時の "unknown" もそのまま含める。呼び出し側は日付範囲で
    絞れるものだけ絞り、不明分は従来どおり安全側で扱う。
    """
    path = _resolve_db_path(db_path)
    results: Dict[str, List[str]] = {}
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_SPLIT_PENDING_REVIEW_PREFIX):
            if not isinstance(value, dict):
                continue
            code_s = value.get("code_s", key[len(KEY_SPLIT_PENDING_REVIEW_PREFIX):])
            results[code_s] = list(value.get("ex_dates", []))
    return results


def list_rejected_review_events(*, db_path: Optional[str] = None) -> Dict[str, List[str]]:
    """却下済みの分割・併合検知イベント日を銘柄別に返す。"""
    path = _resolve_db_path(db_path)
    results: Dict[str, List[str]] = {}
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_SPLIT_REJECTED_REVIEW_PREFIX):
            if not isinstance(value, dict):
                continue
            code_s = value.get("code_s", key[len(KEY_SPLIT_REJECTED_REVIEW_PREFIX):])
            results[code_s] = list(value.get("ex_dates", []))
    return results


# ===========================================
# 高レベル操作
# ===========================================

def add_to_watch(
    code_s: str,
    *,
    memo: Optional[Dict[str, str]] = None,
    reason: str = "",
    action_date: Optional[str] = None,
    source: str = "manual",
    source_detail: str = "",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """銘柄を 3監 として登録、または除外済みレコードをユニバース復活させる。

    銘柄名は持たない (表示時に stocks_shelve / research_shelve から都度取得)。

    挙動:
    - 既存レコードなし → 新規追加 (3監)。「初回登録」ログを reason 引数で記録
    - 既存レコードあり & excluded=True → 復活 (excluded=False に戻す)。
      memo / status は既存値を保持。「ユニバース除外」ログを reason="復活" で記録
      (reason を渡したときは "復活 (<reason>)"。#509 の発掘元を復活でも残すため)
    - 既存レコードあり & excluded=False → ValueError (重複登録防止)
    - action_date (YYYY-MM-DD) を指定すると、action_log の timestamp を
      その日の JST 12:00 に固定する (issue #220)。未指定なら現在時刻
    - source: 反映元 ("manual" 既定 / "csv_import"、issue #397)

    Returns: 追加または復活したレコード
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    action_ts = _parse_action_date_to_iso(action_date) if action_date else None
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            key = _record_key(normalized)
            existing = db.get(key)
            if existing is not None and isinstance(existing, dict):
                if existing.get("excluded", False):
                    existing["excluded"] = False
                    existing["updated_at"] = now_iso()
                    db[key] = existing
                    revived_record = existing
                    revived = True
                else:
                    raise ValueError(
                        f"portfolio_shelve: {normalized} は既に登録済みです"
                    )
            else:
                record = create_record(normalized, status="3監", memo=memo)
                db[key] = record
                revived_record = record
                revived = False
        if revived:
            # 復活時は reason を「復活」で始める (除外ログとの判別用)
            append_action_log(
                normalized,
                "ユニバース除外",
                reason=f"復活 ({reason})" if reason else "復活",
                timestamp=action_ts,
                source=source,
                source_detail=source_detail,
                db_path=db_path,
            )
            log_print("portfolio_shelve: ユニバース復活", normalized)
        else:
            append_action_log(
                normalized,
                "初回登録",
                status_from=None,
                status_to="3監",
                reason=reason,
                timestamp=action_ts,
                source=source,
                source_detail=source_detail,
                db_path=db_path,
            )
            log_print("portfolio_shelve: 3監 追加", normalized)
            _ensure_research_record(normalized)
    return revived_record


def _ensure_research_record(code_s: str) -> None:
    """監視登録した銘柄に research レコードが無ければ最小限のものを作る。

    「監視する銘柄には調査レコードがある」という不変条件を成立させる。
    これが無いと、銘柄ページは research 未登録時に追加プロンプトを出すだけで
    メモ編集に入れず (webapp/routes/detail.py)、save_memo() も未登録なら
    ValueError になるため、イナゴ元などの手動メモの保存先が存在しなくなる。

    銘柄名は stocks_shelve から引く。取れなければ空文字で作る (表示時に解決される)。
    既に research レコードがあれば何もしない (上書きしない)。
    失敗しても監視登録自体は成立させたいので、例外は握って警告に留める。
    """
    try:
        import research_shelve as rs  # 遅延 import (読み込み順の結合を避ける)

        if rs.get_research_record(code_s) is not None:
            return
        stock_name = ""
        try:
            from db_shelve import STOCKS_SHELVE, ShelveDB as _ShelveDB

            with _ShelveDB(STOCKS_SHELVE, read_only=True) as sdb:
                stock = sdb.get(code_s)
            if isinstance(stock, dict):
                stock_name = stock.get("stock_name") or ""
        except Exception:  # noqa: BLE001 - 銘柄名が引けなくても空で登録する
            stock_name = ""
        rs.upsert_research_record(rs.create_research_record(code_s, stock_name))
        log_print("portfolio_shelve: research レコード自動作成", code_s)
    except Exception as e:  # noqa: BLE001 - 監視登録自体は成立させる
        log_warning(f"portfolio_shelve: research レコード自動作成に失敗 {code_s}: {e}")


def upsert_record(
    record: Dict[str, Any],
    *,
    db_path: Optional[str] = None,
) -> None:
    """レコードを追加または上書きする (移行スクリプト用)。

    add_to_watch / transition_status と異なりアクションログは追記しない。
    呼び出し側で必要なら append_action_log を別途呼ぶこと。
    """
    if not isinstance(record, dict):
        raise TypeError(f"record must be dict, got {type(record).__name__}")
    if "code_s" not in record:
        raise ValueError("record に code_s が必須です")
    validate_code_s(record["code_s"])
    if "status" in record:
        validate_status(record["status"])
    normalized = normalize_code_s(record["code_s"])
    stored = dict(record)
    stored["code_s"] = normalized

    unknown = set(stored.keys()) - RECORD_FIELDS - LEGACY_RECORD_FIELDS
    if unknown:
        log_warning(
            "portfolio_shelve: 未知のレコードフィールドを保存します:",
            sorted(unknown),
        )

    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            existed = _record_key(normalized) in db
            db[_record_key(normalized)] = stored
    if existed:
        log_print("portfolio_shelve: レコード更新", normalized)
    else:
        log_print("portfolio_shelve: レコード追加", normalized)


def update_qty(
    code_s: str,
    qty: int,
    *,
    reason: str = "",
    action_date: Optional[str] = None,
    log_action: bool = True,
    source: str = "manual",
    source_detail: str = "",
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """既存レコードの保有株数を更新する (issue #269)。

    - 差分なしは no-op で early return (戻り値も現レコード)
    - レコード未登録は KeyError
    - 不正値 (非整数 / 負数) は TypeError / ValueError
    - action_date (YYYY-MM-DD) を指定すると、action_log の timestamp を
      JST 12:00 の ISO 8601 文字列に変換して記録する
    - log_action=False のときは action_log を追記しない (1保遷移の初回セット用)
    - source: 反映元 ("manual" 既定 / "csv_import"、issue #397)

    Returns: 更新後のレコード。差分なしの場合は現レコードをそのまま返す。
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    _validate_qty(qty)
    qty_int = int(qty)
    action_ts = _parse_action_date_to_iso(action_date) if action_date else None

    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            key = _record_key(normalized)
            if key not in db:
                raise KeyError(
                    f"portfolio_shelve: {normalized} はレコード未登録です"
                )
            record = db[key]
            current_qty = record.get("qty", 0)
            if current_qty == qty_int:
                return _normalize_loaded_record(record)
            record["qty"] = qty_int
            db[key] = record
            db[KEY_QTY_GLOBAL_UPDATED_AT] = now_iso()
    log_print("portfolio_shelve: 株数更新", normalized, f"{current_qty} -> {qty_int}")
    if log_action:
        append_action_log(
            code_s,
            "株数変更",
            reason=f"{current_qty} → {qty_int}" + (f" ({reason})" if reason else ""),
            timestamp=action_ts,
            source=source,
            source_detail=source_detail,
            db_path=db_path,
        )
    return _normalize_loaded_record(record)


def get_qty_global_updated_at(
    *,
    db_path: Optional[str] = None,
) -> Optional[str]:
    """PF 全体で最後に qty が変化した ISO 8601 タイムスタンプを返す。

    どの銘柄でも qty が変化していない (初期状態) なら None。
    保有銘柄リストの更新タイミングを「PF 全体で 1 つの時刻」として可視化するためのメタ情報。
    """
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        return db.get(KEY_QTY_GLOBAL_UPDATED_AT)


def record_fill_import(broker: str, *, at: Optional[str] = None,
                       db_path: Optional[str] = None) -> None:
    """約定CSVの取込を実行した時刻を証券会社別に記録する (issue #372)。

    at: 記録する時刻 (ISO8601)。省略時は現在時刻。既存の記録より古ければ何もしない。
    """
    at = at or now_iso()
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            stamps = dict(db.get(KEY_FILL_IMPORT_AT) or {})
            prev = stamps.get(broker)
            if prev and datetime.fromisoformat(prev) >= datetime.fromisoformat(at):
                return
            stamps[broker] = at
            db[KEY_FILL_IMPORT_AT] = stamps


def get_fill_import_at(*, db_path: Optional[str] = None) -> Dict[str, str]:
    """証券会社別の、約定CSVの取込を最後に実行した時刻を返す。未記録なら空 dict。"""
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        return dict(db.get(KEY_FILL_IMPORT_AT) or {})


def get_exposure_settings(
    *,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """エクスポージャーガイドの設定を返す (issue #362)。

    保存されていないキーは EXPOSURE_DEFAULTS で補完する
    (設定項目を後から増やしても既存 DB がそのまま動くようにするため)。
    """
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        saved = db.get(KEY_EXPOSURE_SETTINGS) or {}
    if not isinstance(saved, dict):
        saved = {}
    settings = {
        "base_amount": saved.get("base_amount", EXPOSURE_DEFAULTS["base_amount"]),
        "ranges": dict(EXPOSURE_DEFAULTS["ranges"]),
        "modifiers": {k: dict(v) for k, v in EXPOSURE_DEFAULTS["modifiers"].items()},
    }
    saved_ranges = saved.get("ranges")
    if isinstance(saved_ranges, dict):
        for state, rng in saved_ranges.items():
            if state in settings["ranges"]:
                settings["ranges"][state] = list(rng)
    saved_modifiers = saved.get("modifiers")
    if isinstance(saved_modifiers, dict):
        for name, mod in saved_modifiers.items():
            if name in settings["modifiers"] and isinstance(mod, dict):
                settings["modifiers"][name].update(mod)
    return settings


def _validate_exposure_settings(settings: Any) -> Dict[str, Any]:
    """エクスポージャー設定を検証して正規化する。不正なら例外。"""
    if not isinstance(settings, dict):
        raise TypeError("exposure settings must be dict")

    base_amount = settings.get("base_amount", EXPOSURE_DEFAULTS["base_amount"])
    if not isinstance(base_amount, (int, float)) or isinstance(base_amount, bool):
        raise TypeError("base_amount must be a number")
    if not math.isfinite(base_amount):
        raise ValueError("base_amount must be finite")
    if base_amount <= 0:
        raise ValueError("base_amount must be positive")

    ranges = settings.get("ranges", EXPOSURE_DEFAULTS["ranges"])
    if not isinstance(ranges, dict):
        raise TypeError("ranges must be dict")
    normalized_ranges = {}
    for state, rng in ranges.items():
        if state not in EXPOSURE_DEFAULTS["ranges"]:
            raise ValueError(f"unknown market state in ranges: {state}")
        if not isinstance(rng, (list, tuple)) or len(rng) != 2:
            raise ValueError(f"ranges[{state}] must be [lower, upper]")
        lower, upper = rng
        for v in (lower, upper):
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                raise TypeError(f"ranges[{state}] must contain numbers")
            if not math.isfinite(v):
                raise ValueError(f"ranges[{state}] must be finite")
        if lower < 0 or upper < 0:
            raise ValueError(f"ranges[{state}] must be non-negative")
        if lower > upper:
            raise ValueError(f"ranges[{state}] lower must be <= upper")
        normalized_ranges[state] = [lower, upper]

    modifiers = settings.get("modifiers", EXPOSURE_DEFAULTS["modifiers"])
    if not isinstance(modifiers, dict):
        raise TypeError("modifiers must be dict")
    normalized_modifiers = {}
    for name, mod in modifiers.items():
        if name not in EXPOSURE_DEFAULTS["modifiers"]:
            raise ValueError(f"unknown modifier: {name}")
        if not isinstance(mod, dict):
            raise TypeError(f"modifiers[{name}] must be dict")
        threshold = mod.get("threshold")
        penalty = mod.get("penalty")
        if not isinstance(threshold, (int, float)) or isinstance(threshold, bool):
            raise TypeError(f"modifiers[{name}].threshold must be a number")
        if not isinstance(penalty, (int, float)) or isinstance(penalty, bool):
            raise TypeError(f"modifiers[{name}].penalty must be a number")
        if not math.isfinite(threshold) or not math.isfinite(penalty):
            raise ValueError(f"modifiers[{name}] must be finite")
        if penalty < 0:
            raise ValueError(f"modifiers[{name}].penalty must be non-negative")
        normalized_modifiers[name] = {"threshold": threshold, "penalty": penalty}

    return {
        "base_amount": base_amount,
        "ranges": normalized_ranges,
        "modifiers": normalized_modifiers,
    }


def set_exposure_settings(
    settings: Dict[str, Any],
    *,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """エクスポージャーガイドの設定を保存する (issue #362)。

    未指定のキーは現在の設定 (無ければデフォルト) を引き継ぐ。
    ranges / modifiers は項目単位でマージするため、1ステートだけ更新しても
    他ステートのカスタム値は保持される (PR #423 レビュー指摘)。
    """
    current = get_exposure_settings(db_path=db_path)
    merged = dict(current)
    for key, value in settings.items():
        if key in ("ranges", "modifiers") and isinstance(value, dict):
            nested = dict(current.get(key) or {})
            for name, item in value.items():
                # modifiers は threshold/penalty 単位でも部分更新できるようにする
                if (key == "modifiers" and isinstance(item, dict)
                        and isinstance(nested.get(name), dict)):
                    nested[name] = {**nested[name], **item}
                else:
                    nested[name] = item
            merged[key] = nested
        else:
            merged[key] = value
    validated = _validate_exposure_settings(merged)
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            db[KEY_EXPOSURE_SETTINGS] = validated
    log_print("portfolio_shelve: エクスポージャー設定更新", validated)
    return validated


def set_margin_baseline(baseline: Dict[str, Any], *, db_path: Optional[str] = None) -> None:
    """推定維持率の基準値を証券会社ごとに上書き保存する (issue #527)。"""
    broker = baseline.get("broker")
    if not broker or not isinstance(baseline.get("rate_pct"), (int, float)):
        raise ValueError("margin baseline needs broker and rate_pct")
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            db[f"{KEY_MARGIN_BASELINE_PREFIX}{broker}"] = baseline


def list_margin_baselines(*, db_path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """推定維持率の基準値を {broker: baseline} で返す (issue #527)。"""
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        return {v["broker"]: v for _, v in db.items(KEY_MARGIN_BASELINE_PREFIX)
                if isinstance(v, dict) and v.get("broker")}


def add_emotion_score(score: int, note: str = "", *, db_path: Optional[str] = None) -> Dict[str, Any]:
    """感情スコアを1件追記する (issue #480)。同じ日に入れ直したら、新しい方が有効になる。"""
    if not isinstance(score, int) or not -3 <= score <= 3:
        raise ValueError("emotion score must be an int in -3..3")
    recorded_at = now_iso()
    entry = {"date": recorded_at[:10], "score": score, "note": note.strip(),
             "recorded_at": recorded_at}
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            db[f"{KEY_EMOTION_PREFIX}{recorded_at}"] = entry
    return entry


def list_emotion_scores(*, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """感情スコアの入力履歴を、入力の古い順に返す (issue #480)。"""
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        rows = [v for _, v in db.items(KEY_EMOTION_PREFIX) if isinstance(v, dict)]
    return sorted(rows, key=lambda r: r.get("recorded_at") or "")


def get_position_latest_as_of(
    *,
    db_path: Optional[str] = None,
) -> Optional[str]:
    """CSV取込済み position_source の as_of (残高基準日) の最新値を返す。

    保有株数の真実源は証券会社CSVなので、「保有株数がいつ時点のものか」は
    qty の変化時刻ではなくこの基準日で表す (issue #397)。
    まだ一度も取り込んでいなければ None。
    """
    as_ofs = [
        s["as_of"] for s in list_position_sources(db_path=db_path) if s.get("as_of")
    ]
    return max(as_ofs) if as_ofs else None


def transition_status(
    code_s: str,
    new_status: str,
    *,
    reason: str = "",
    action_date: Optional[str] = None,
    qty: Optional[int] = None,
    source: str = "manual",
    source_detail: str = "",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """既存レコードのステータスを変更する。

    - 1保 -> 2準 は内部的に「売却」として action_type=売却 で記録
    - それ以外の遷移は action_type=ステータス変更
    - 遷移バリデーション (ALLOWED_TRANSITIONS) を満たさなければ ValueError
    - レコードが存在しない場合は KeyError
    - action_date (YYYY-MM-DD) を指定すると、action_log の timestamp を
      その日の JST 12:00 に固定する (issue #220)。未指定なら現在時刻
    - qty: 1保遷移時のIN株数をログに記録する (issue #357)。売却時は record["qty"] を使用
    - source: 反映元 ("manual" 既定 / "csv_import"、issue #397)

    Returns: 更新後のレコード
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    validate_status(new_status)
    if not isinstance(reason, str):
        raise TypeError(f"reason must be str, got {type(reason).__name__}")

    action_ts = _parse_action_date_to_iso(action_date) if action_date else None

    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            key = _record_key(normalized)
            if key not in db:
                raise KeyError(
                    f"portfolio_shelve: {normalized} はレコード未登録です"
                )
            record = db[key]
            old_status = record.get("status")
            if old_status == new_status:
                # 同一ステータスへの遷移は no-op (バリデーション前に判定)
                log_print(
                    "portfolio_shelve: 同一ステータスのため遷移スキップ",
                    normalized,
                    new_status,
                )
                return record
            validate_transition(old_status, new_status)
            record["status"] = new_status
            record["updated_at"] = now_iso()
            db[key] = record
            # 1保 → 2準 (売却) だけ防御履歴を残し、準保有でも MA 回復を判定する (issue #526)。
            # 1保→3監 も許可されているため、それ以外で残すと 1保→3監→1保 で旧「防歴」を
            # 引き継ぐ (PR #409 レビュー)。2準→1保 も消す: 約定履歴の無い保有は cycle_id が
            # manual:{registered_at} のままで、買い直しても cycle_id の不一致で消えない
            if old_status in ("1保", "2準") and (old_status, new_status) != ("1保", "2準"):
                alert_key = _exit_alert_key(normalized)
                if alert_key in db:
                    del db[alert_key]
        # アクションログ種別: 1保→2準 は売却、それ以外はステータス変更
        action_type = "売却" if old_status == "1保" and new_status == "2準" else "ステータス変更"
        # 1保遷移は引数 qty を優先（update_qty より先に呼ばれるため record["qty"] は旧値）
        # 売却時は record["qty"]（保有株数）をログに記録 (issue #357)
        if new_status == "1保":
            log_qty = qty
        elif new_status == "2準":
            log_qty = record.get("qty")
        else:
            log_qty = None
        # 売却時: 直前の1保ログに入力済みの振り返りメモを売却ログへ引き継ぐ
        inherited_memo = ""
        if action_type == "売却":
            hold_logs = list_action_logs(normalized, db_path=db_path)
            hold_log = next(
                (l for l in reversed(hold_logs) if l.get("status_to") == "1保"),
                None,
            )
            if hold_log:
                inherited_memo = hold_log.get("review_memo", "")
        append_action_log(
            normalized,
            action_type,
            status_from=old_status,
            status_to=new_status,
            reason=reason,
            review_memo=inherited_memo,
            qty=log_qty,
            timestamp=action_ts,
            source=source,
            source_detail=source_detail,
            db_path=db_path,
        )
        if new_status == "1保":
            remove_pending_in(normalized, db_path=db_path)
    log_print(
        "portfolio_shelve: ステータス変更",
        normalized,
        f"{old_status} -> {new_status}",
    )
    return record


def delete_record(
    code_s: str,
    *,
    reason: str = "",
    db_path: Optional[str] = None,
) -> bool:
    """レコードを物理削除する (3監 のみ可能)。

    - 1保/2準 を削除しようとすると ValueError
    - レコードが存在しない場合は False を返す
    - 削除に成功した場合は アクションログ「削除」を 1 件記録 (ログは残る)

    Returns: 削除に成功すれば True、未存在なら False
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    if not isinstance(reason, str):
        raise TypeError(f"reason must be str, got {type(reason).__name__}")

    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            key = _record_key(normalized)
            if key not in db:
                return False
            record = db[key]
            current_status = record.get("status")
            if current_status != "3監":
                raise ValueError(
                    f"portfolio_shelve: {normalized} は status={current_status!r} のため "
                    "削除できません (3監 のみ削除可能、先に 3監 へ遷移してください)"
                )
            del db[key]
        append_action_log(
            normalized,
            "削除",
            status_from="3監",
            status_to=None,
            reason=reason,
            db_path=db_path,
        )
    log_print("portfolio_shelve: レコード削除", normalized)
    return True


EXCLUDABLE_STATUSES = frozenset({"2準", "3監"})


def exclude_from_universe(
    code_s: str,
    *,
    reason: str = "",
    db_path: Optional[str] = None,
) -> bool:
    """2準/3監 レコードをユニバースから除外する (物理削除はしない)。

    - 1保 を除外しようとすると ValueError (保有中銘柄の誤除外を防ぐ)
    - レコードが存在しない場合は False を返す
    - 既に除外済みなら no-op で False を返す
    - 成功時はアクションログ「ユニバース除外」を 1 件記録

    Returns: 除外を新規に行った場合 True、未存在/既除外なら False
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    if not isinstance(reason, str):
        raise TypeError(f"reason must be str, got {type(reason).__name__}")

    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            key = _record_key(normalized)
            if key not in db:
                return False
            record = db[key]
            if record.get("excluded", False):
                return False
            current_status = record.get("status")
            if current_status not in EXCLUDABLE_STATUSES:
                raise ValueError(
                    f"portfolio_shelve: {normalized} は status={current_status!r} のため "
                    "ユニバース除外できません (2準/3監 のみ除外可能)"
                )
            record["excluded"] = True
            record["updated_at"] = now_iso()
            db[key] = record
        append_action_log(
            normalized,
            "ユニバース除外",
            reason=reason,
            db_path=db_path,
        )
    log_print("portfolio_shelve: ユニバース除外", normalized)
    return True


# ===========================================
# テーママスター (issue #282)
# ===========================================

def _theme_key(name: str) -> str:
    return f"{KEY_THEME_PREFIX}{name}"


def validate_theme_name(name: Any) -> str:
    """テーマ name を検証して正規化済み name を返す。

    - str でない → TypeError
    - strip() 後に空 → ValueError
    - 長さ > THEME_NAME_MAX_LEN → ValueError
    - URL 禁止文字 (/ ? # & % + 制御文字) を含む → ValueError

    正規化: strip() のみ (大文字小文字は維持、内部空白も維持)
    """
    if not isinstance(name, str):
        raise TypeError(f"theme name must be str, got {type(name).__name__}")
    normalized = name.strip()
    if not normalized:
        raise ValueError("theme name は空にできません")
    if len(normalized) > THEME_NAME_MAX_LEN:
        raise ValueError(
            f"theme name は {THEME_NAME_MAX_LEN} 文字以内: {name!r} ({len(normalized)} 文字)"
        )
    m = _THEME_NAME_FORBIDDEN_RE.search(normalized)
    if m:
        raise ValueError(
            f"theme name に使用できない文字が含まれています: {name!r} (禁止: / ? # & % + 制御文字)"
        )
    return normalized


def _validate_theme_description(description: Any) -> str:
    if description is None:
        return ""
    if not isinstance(description, str):
        raise TypeError(
            f"theme description must be str or None, got {type(description).__name__}"
        )
    return description


def list_themes(*, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """テーママスターを name 昇順で取得する。"""
    path = _resolve_db_path(db_path)
    results: List[Dict[str, Any]] = []
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_THEME_PREFIX):
            if not isinstance(value, dict):
                continue
            results.append(dict(value))
    results.sort(key=lambda r: r.get("name", ""))
    return results


def get_theme(name: str, *, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """1件取得 (存在しなければ None)。"""
    normalized = validate_theme_name(name)
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        value = db.get(_theme_key(normalized))
    return dict(value) if isinstance(value, dict) else None


def create_theme(
    name: str,
    description: str = "",
    *,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """テーマを新規作成する。重複は ValueError。"""
    normalized = validate_theme_name(name)
    desc = _validate_theme_description(description)
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            key = _theme_key(normalized)
            if key in db:
                raise ValueError(f"theme {normalized!r} は既に存在します")
            record = {
                "name": normalized,
                "description": desc,
                "created_at": now_iso(),
            }
            db[key] = record
    log_print("portfolio_shelve: theme 作成", normalized)
    return dict(record)


def update_theme(
    name: str,
    new_name: Optional[str] = None,
    description: Optional[str] = None,
    *,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """テーマを更新する (リネーム / 説明文編集)。

    - new_name が現行と異なれば旧キー削除 + 新キー作成 + 全 record の memo[gyoutai_themes] 書き換え
    - description が None でなければその値で上書き
    - 同 _flock + 同 ShelveDB セッション内で完結 (途中失敗で不整合を残さない)

    戻り値: 更新後の theme レコード
    """
    normalized = validate_theme_name(name)
    new_normalized = validate_theme_name(new_name) if new_name is not None else None
    desc_value = _validate_theme_description(description) if description is not None else None

    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            old_key = _theme_key(normalized)
            if old_key not in db:
                raise KeyError(f"theme {normalized!r} は存在しません")
            current = dict(db[old_key])

            renaming = new_normalized is not None and new_normalized != normalized
            if renaming:
                new_key = _theme_key(new_normalized)
                if new_key in db:
                    raise ValueError(f"theme {new_normalized!r} は既に存在します")
                current["name"] = new_normalized
            if desc_value is not None:
                current["description"] = desc_value

            if renaming:
                # 旧キー削除 + 新キー作成 + 銘柄側書き換え
                del db[old_key]
                db[new_key] = current
                affected_codes = _rewrite_theme_in_records(
                    db, normalized, new_normalized
                )
            else:
                db[old_key] = current
                affected_codes = []

    if renaming:
        log_print(
            "portfolio_shelve: theme リネーム",
            f"{normalized} -> {new_normalized}",
            f"affected={len(affected_codes)}",
        )
    else:
        log_print("portfolio_shelve: theme 更新", normalized)
    return dict(current)


def delete_theme(name: str, *, db_path: Optional[str] = None) -> int:
    """テーマを削除する。全 record から該当 name を除去。

    戻り値: 影響を受けた銘柄数
    """
    normalized = validate_theme_name(name)
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            key = _theme_key(normalized)
            if key not in db:
                raise KeyError(f"theme {normalized!r} は存在しません")
            del db[key]
            affected_codes = _rewrite_theme_in_records(db, normalized, None)
    log_print(
        "portfolio_shelve: theme 削除",
        normalized,
        f"affected={len(affected_codes)}",
    )
    return len(affected_codes)


def count_theme_usage(*, db_path: Optional[str] = None) -> Dict[str, int]:
    """name -> 使用銘柄数 を返す (編集画面表示用)。"""
    path = _resolve_db_path(db_path)
    counts: Dict[str, int] = {}
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_RECORD_PREFIX):
            if not isinstance(value, dict):
                continue
            memo = value.get("memo") or {}
            for theme in (memo.get("gyoutai_themes") or []):
                if isinstance(theme, str) and theme:
                    counts[theme] = counts.get(theme, 0) + 1
    return counts


def _rewrite_theme_in_records(
    db: ShelveDB,
    old_name: str,
    new_name: Optional[str],
) -> List[str]:
    """全 record:* を走査し、memo[gyoutai_themes] 内の old_name を new_name に置換する。

    - new_name=None なら除去 (削除)
    - new_name 指定で同一スロットに新 name が既に存在する場合は重複除去
    - 変更があった record は updated_at を now_iso() に更新
    - 戻り値: 変更があった code_s のリスト (action_log 追記用)

    呼び出し側で _flock + ShelveDB セッションを保持していること前提。
    """
    affected: List[str] = []
    record_keys = [k for k in db.keys() if k.startswith(KEY_RECORD_PREFIX)]
    for key in record_keys:
        record = db[key]
        if not isinstance(record, dict):
            continue
        memo = record.get("memo") or {}
        themes = memo.get("gyoutai_themes") or []
        if not isinstance(themes, list) or old_name not in themes:
            continue
        new_themes: List[str] = []
        for t in themes:
            if t == old_name:
                if new_name is None:
                    continue
                if new_name in new_themes:
                    continue  # リネーム後に重複する場合は除去
                new_themes.append(new_name)
            else:
                if t in new_themes:
                    continue
                new_themes.append(t)
        if new_themes == list(themes):
            continue
        new_memo = dict(memo)
        new_memo["gyoutai_themes"] = new_themes
        new_record = dict(record)
        new_record["memo"] = new_memo
        new_record["updated_at"] = now_iso()
        db[key] = new_record
        affected.append(record.get("code_s") or key[len(KEY_RECORD_PREFIX):])
    return affected


# ===========================================
# 戦略マスター CRUD (issue #335)
# ===========================================

def _trade_idea_key(name: str) -> str:
    return f"{KEY_TRADE_IDEA_PREFIX}{name}"


def _exit_alert_key(code_s: str) -> str:
    return f"{KEY_EXIT_ALERT_PREFIX}{code_s}"


def _validate_exit_rule(exit_rule: Any) -> Dict[str, Any]:
    """出口ルールを正規化する。"""
    if exit_rule is None:
        return {"ma_kind": None, "ma_window": None, "stop_loss_pct": None, "allow_dca_lower": False}
    if not isinstance(exit_rule, dict):
        raise TypeError("exit_rule must be dict or None")
    ma_kind = exit_rule.get("ma_kind")
    ma_window = exit_rule.get("ma_window")
    stop_loss_pct = exit_rule.get("stop_loss_pct")
    allow_dca_lower = exit_rule.get("allow_dca_lower", False)
    if ma_kind not in (None, "day", "week"):
        raise ValueError("exit_rule.ma_kind must be day, week or None")
    if ma_kind is None and ma_window is not None:
        raise ValueError("exit_rule.ma_window requires ma_kind")
    # evaluate_exit_signal() が見るのは日足50MAと週足30/40MAだけ。それ以外を
    # 保存できるとMAアラートが黙って無効になるので、実装済みの組み合わせに限る
    if ma_kind is not None and ma_window not in EXIT_RULE_MA_WINDOWS.get(ma_kind, ()):
        allowed = "/".join(str(w) for w in EXIT_RULE_MA_WINDOWS[ma_kind])
        raise ValueError(f"exit_rule.ma_window for {ma_kind} must be {allowed}")
    if stop_loss_pct is not None and (not isinstance(stop_loss_pct, (int, float)) or not 0 < stop_loss_pct < 100):
        raise ValueError("exit_rule.stop_loss_pct must be 0-100 or None")
    if not isinstance(allow_dca_lower, bool):
        raise TypeError("exit_rule.allow_dca_lower must be bool")
    return {"ma_kind": ma_kind, "ma_window": ma_window, "stop_loss_pct": stop_loss_pct,
            "allow_dca_lower": allow_dca_lower}


def list_exit_alert_states(*, db_path: Optional[str] = None) -> Dict[str, Any]:
    """全銘柄の出口アラート状態を1回の open で読む ({code_s: 保存されている値})。

    一覧画面で銘柄ごとに get_exit_alert_state() を呼ぶと銘柄数だけ DB を開き直すため、
    先にこれで読んで preloaded に渡す。
    """
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        return {key[len(KEY_EXIT_ALERT_PREFIX):]: value
                for key, value in db.items(KEY_EXIT_ALERT_PREFIX)}


def get_exit_alert_state(code_s: str, cycle_id: str, *, db_path: Optional[str] = None,
                         preloaded: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """現在の建玉サイクルに対応する出口アラート状態を取得する。

    preloaded (list_exit_alert_states() の戻り値) を渡すと DB を開かずにそこから引く。

    サイクル不一致のレコードは既定値を返すだけでなく削除する。残しておくと
    戦略A(防記録)→戦略B(違反なし)→戦略A のように cycle_id が元へ戻ったとき、
    旧 triggered が復活して「防歴」を誤表示する (PR #409 レビュー)。
    """
    normalized = normalize_code_s(code_s)
    path = _resolve_db_path(db_path)
    if preloaded is not None:
        state = preloaded.get(normalized)
    else:
        with ShelveDB(path) as db:
            state = db.get(_exit_alert_key(normalized))
    if not isinstance(state, dict) or state.get("cycle_id") != cycle_id:
        if state is not None:
            reset_exit_alert_state(normalized, db_path=db_path)
        return {"cycle_id": cycle_id, "triggered": False, "events": []}
    return dict(state)


def record_exit_alert_event(code_s: str, cycle_id: str, event: Dict[str, Any], *, db_path: Optional[str] = None) -> Dict[str, Any]:
    """出口アラートを日付単位で重複なく記録する。"""
    normalized = normalize_code_s(code_s)
    if not isinstance(cycle_id, str) or not cycle_id:
        raise ValueError("cycle_id must be non-empty str")
    if not isinstance(event, dict) or not event.get("date"):
        raise ValueError("event.date is required")
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            key = _exit_alert_key(normalized)
            current = db.get(key)
            if not isinstance(current, dict) or current.get("cycle_id") != cycle_id:
                current = {"cycle_id": cycle_id, "triggered": False, "events": []}
            events = list(current.get("events") or [])
            if not any(e.get("date") == event["date"] for e in events if isinstance(e, dict)):
                events.append(dict(event))
            current["events"] = events
            current["triggered"] = True
            db[key] = current
    return dict(current)


def record_exit_recovery(code_s: str, cycle_id: str, recovery: Dict[str, Any], *,
                         db_path: Optional[str] = None) -> None:
    """「防」のあと MA の上に戻った日を、日付単位で重複なく記録する (issue #526)。

    events (防の日) とは別の recoveries に持つ。events の先頭・末尾を初点灯・最新の防として
    読む箇所があるため混ぜない。cycle_id が今の記録と違えば何もしない。
    """
    from exit_line import is_valid_ma_recovery

    normalized = normalize_code_s(code_s)
    if not isinstance(recovery, dict) or not recovery.get("date"):
        raise ValueError("recovery.date is required")
    if not is_valid_ma_recovery(recovery):
        return
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            key = _exit_alert_key(normalized)
            current = db.get(key)
            if not isinstance(current, dict) or current.get("cycle_id") != cycle_id:
                return
            recoveries = list(current.get("recoveries") or [])
            if any(r["date"] == recovery["date"] for r in recoveries if is_valid_ma_recovery(r)):
                return
            # 同日の旧い誤記録は、正しい回復が確認できたときに置き換える。
            recoveries = [r for r in recoveries if not isinstance(r, dict) or r.get("date") != recovery["date"]]
            recoveries.append(dict(recovery))
            current["recoveries"] = recoveries
            db[key] = current


def reset_exit_alert_state(code_s: str, *, db_path: Optional[str] = None) -> None:
    """銘柄の出口アラート履歴を削除する。"""
    normalized = normalize_code_s(code_s)
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            key = _exit_alert_key(normalized)
            if key in db:
                del db[key]


def save_theme_rank_snapshot(day: date, ranks: Dict[str, Dict[str, Any]], *,
                             overwrite: bool = True, db_path: Optional[str] = None) -> bool:
    """セクター順位 ({テーマ: {score, rank, count}}) を日付ごとに保存する (issue #531)。

    同じ日は上書きする (日次バッチの再実行で冪等)。overwrite=False なら既存の日を残し、
    書かなかったときは False を返す (過去分の補完が日次の記録を潰さないため)。
    """
    key = f"{KEY_THEME_RANK_PREFIX}{day.isoformat()}"
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            if not overwrite and key in db:
                return False
            db[key] = {theme: dict(v) for theme, v in ranks.items()}
    return True


def load_theme_rank_snapshots(*, db_path: Optional[str] = None) -> Dict[date, Dict[str, Dict[str, Any]]]:
    """セクター順位のスナップショットを {日付: {テーマ: {score, rank, count}}} で返す。"""
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        return {date.fromisoformat(key[len(KEY_THEME_RANK_PREFIX):]): value
                for key, value in db.items(KEY_THEME_RANK_PREFIX)}


def validate_strategy_name(name: Any) -> str:
    """戦略 name を検証して正規化済み name を返す (validate_theme_name と同じルール)。"""
    try:
        return validate_theme_name(name)
    except TypeError as e:
        raise TypeError(str(e).replace("theme name", "strategy name")) from e
    except ValueError as e:
        raise ValueError(str(e).replace("theme name", "strategy name")) from e


def list_trade_ideas(*, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """戦略マスターを name 昇順で取得する。"""
    path = _resolve_db_path(db_path)
    results: List[Dict[str, Any]] = []
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_TRADE_IDEA_PREFIX):
            if not isinstance(value, dict):
                continue
            results.append(dict(value))
    results.sort(key=lambda r: r.get("name", ""))
    return results


def get_trade_idea(name: str, *, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """1件取得 (存在しなければ None)。"""
    normalized = validate_strategy_name(name)
    path = _resolve_db_path(db_path)
    with ShelveDB(path) as db:
        value = db.get(_trade_idea_key(normalized))
    return dict(value) if isinstance(value, dict) else None


def _validate_trade_idea_fields(
    time_horizon: Any,
    over_earnings: Any,
) -> tuple:
    """time_horizon / over_earnings の型・値チェック。正規化後の (time_horizon, over_earnings) を返す。"""
    if time_horizon is None:
        time_horizon = ""
    if not isinstance(time_horizon, str):
        raise TypeError(f"time_horizon must be str or None, got {type(time_horizon).__name__}")
    if time_horizon not in VALID_TIME_HORIZONS:
        raise ValueError(f"time_horizon {time_horizon!r} は無効です (許容値: {list(VALID_TIME_HORIZONS)})")
    if over_earnings is None:
        over_earnings = False
    if not isinstance(over_earnings, bool):
        raise TypeError(f"over_earnings must be bool or None, got {type(over_earnings).__name__}")
    return time_horizon, over_earnings


def create_trade_idea(
    name: str,
    description: str = "",
    time_horizon: str = "",
    over_earnings: bool = False,
    exit_rule: Any = None,
    *,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """戦略を新規作成する。重複は ValueError。"""
    normalized = validate_strategy_name(name)
    desc = _validate_theme_description(description)
    th, oe = _validate_trade_idea_fields(time_horizon, over_earnings)
    rule = _validate_exit_rule(exit_rule)
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            key = _trade_idea_key(normalized)
            if key in db:
                raise ValueError(f"strategy {normalized!r} は既に存在します")
            record = {
                "name": normalized,
                "description": desc,
                "time_horizon": th,
                "over_earnings": oe,
                "exit_rule": rule,
                "created_at": now_iso(),
            }
            db[key] = record
    log_print("portfolio_shelve: strategy 作成", normalized)
    return dict(record)


def update_trade_idea(
    name: str,
    new_name: Optional[str] = None,
    description: Optional[str] = None,
    time_horizon: Optional[str] = None,
    over_earnings: Optional[bool] = None,
    exit_rule: Any = None,
    *,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """戦略を更新する (リネーム / 説明文 / 時間軸 / 決算またぎ編集)。

    - new_name が現行と異なれば旧キー削除 + 新キー作成 + 全 record の memo[trade_idea] 書き換え
    - 同 _flock + 同 ShelveDB セッション内で完結

    戻り値: 更新後の strategy レコード
    """
    normalized = validate_strategy_name(name)
    new_normalized = validate_strategy_name(new_name) if new_name is not None else None
    desc_value = _validate_theme_description(description) if description is not None else None
    if time_horizon is not None or over_earnings is not None:
        th_value, oe_value = _validate_trade_idea_fields(
            time_horizon if time_horizon is not None else "",
            over_earnings if over_earnings is not None else False,
        )
    else:
        th_value, oe_value = None, None

    rule_value = _validate_exit_rule(exit_rule) if exit_rule is not None else None
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            old_key = _trade_idea_key(normalized)
            if old_key not in db:
                raise KeyError(f"strategy {normalized!r} は存在しません")
            current = dict(db[old_key])

            renaming = new_normalized is not None and new_normalized != normalized
            if renaming:
                new_key = _trade_idea_key(new_normalized)
                if new_key in db:
                    raise ValueError(f"strategy {new_normalized!r} は既に存在します")
                current["name"] = new_normalized
            if desc_value is not None:
                current["description"] = desc_value
            if time_horizon is not None:
                current["time_horizon"] = th_value
            if over_earnings is not None:
                current["over_earnings"] = oe_value
            if rule_value is not None:
                current["exit_rule"] = rule_value

            dropped_seeds = 0
            if renaming:
                del db[old_key]
                db[new_key] = current
                affected_codes = _rewrite_trade_idea_in_records(db, normalized, new_normalized)
                # 戦略名は集計の表示ラベルで実体は同じ戦略。旧名を残すと戦略別
                # テーブルに旧名と新名が別行で並び、成績が分断される。
                affected_episodes = _rewrite_trade_idea_in_episodes(
                    db, normalized, new_normalized
                )
                _rewrite_trade_idea_in_fills(db, normalized, new_normalized)
                # 履歴の旧名も追従させる。残すと「建てた日に有効だった値」が
                # マスター未登録の旧名になり、入った時点の戦略を付けられない (issue #492)
                _rename_trade_idea_in_history(db, normalized, new_normalized)
            else:
                db[old_key] = current
                affected_codes = []
                affected_episodes = 0

            # time_horizon を変えると、既存の source=seed が新しい定義と矛盾しうる。
            # シード時・クローズ時の足切りはどちらも通らないので、ここで再評価する。
            # 人が確認した manual は機械が覆さない。
            if time_horizon is not None:
                dropped_seeds = _drop_inconsistent_seeds(
                    db, new_normalized if renaming else normalized, th_value
                )
                affected_episodes += dropped_seeds

    if renaming:
        log_print(
            "portfolio_shelve: strategy リネーム",
            f"{normalized} -> {new_normalized}",
            f"affected={len(affected_codes)}",
            f"episodes={affected_episodes}",
        )
    else:
        log_print(
            "portfolio_shelve: strategy 更新",
            normalized,
            f"episodes={affected_episodes}",
        )
    # 時間軸変更で未分類に戻した seed 件数を呼び出し側へ返す。UI で件数を出さないと
    # 「更新しました」だけが表示され、履歴の分類が黙って消えたように見える (#419 レビュー)。
    # 既存キーは変えず、参考値として添えるだけに留める
    result = dict(current)
    result["dropped_seed_episodes"] = dropped_seeds
    return result


def delete_trade_idea(name: str, *, db_path: Optional[str] = None) -> int:
    """戦略を削除する。全 record の memo[trade_idea] を空文字にリセット。

    戻り値: 影響を受けた銘柄数
    """
    normalized = validate_strategy_name(name)
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            key = _trade_idea_key(normalized)
            if key not in db:
                raise KeyError(f"strategy {normalized!r} は存在しません")
            del db[key]
            affected_codes = _rewrite_trade_idea_in_records(db, normalized, None)
            # エピソード側はキーごと削除して未分類に戻す (空文字を残さない)
            affected_episodes = _rewrite_trade_idea_in_episodes(db, normalized, None)
            _rewrite_trade_idea_in_fills(db, normalized, None)
    log_print(
        "portfolio_shelve: strategy 削除",
        normalized,
        f"affected={len(affected_codes)}",
        f"episodes={affected_episodes}",
    )
    return len(affected_codes)


def count_trade_idea_usage(*, db_path: Optional[str] = None) -> Dict[str, int]:
    """name -> 使用銘柄数 を返す (編集画面表示用)。"""
    path = _resolve_db_path(db_path)
    counts: Dict[str, int] = {}
    with ShelveDB(path) as db:
        for key, value in db.items(KEY_RECORD_PREFIX):
            if not isinstance(value, dict):
                continue
            memo = value.get("memo") or {}
            idea = memo.get("trade_idea") or ""
            if idea:
                counts[idea] = counts.get(idea, 0) + 1
    return counts


def seed_trade_ideas(*, db_path: Optional[str] = None) -> int:
    """不足している既定戦略と出口ルールを補完する（冪等）。投入数を返す。"""
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            existing = [k for k in db.keys() if k.startswith(KEY_TRADE_IDEA_PREFIX)]
            seeded = 0
            if existing:
                for key in existing:
                    record = dict(db[key])
                    if not record.get("exit_rule") and record.get("name") in _EXIT_RULES_BY_STRATEGY:
                        record["exit_rule"] = _validate_exit_rule(_EXIT_RULES_BY_STRATEGY[record["name"]])
                        db[key] = record
                if db.get(KEY_TRADE_IDEA_SEED_VERSION):
                    seeds = []
                else:
                    existing_names = {key[len(KEY_TRADE_IDEA_PREFIX):] for key in existing}
                    # 旧DBでは既定戦略を意図的に削除済みか判別できないため、今回新設した
                    # 戦略だけを補完し、既存の削除・改名操作は保持する。
                    seeds = [
                        seed for seed in _TRADE_IDEA_SEED
                        if seed["name"] in _NEW_TRADE_IDEA_SEED_NAMES
                        and seed["name"] not in existing_names
                    ]
            else:
                seeds = [] if db.get(KEY_TRADE_IDEA_SEED_VERSION) else _TRADE_IDEA_SEED
            for seed in seeds:
                record = {
                    "name": seed["name"],
                    "description": seed["description"],
                    "time_horizon": seed["time_horizon"],
                    "over_earnings": seed["over_earnings"],
                    "exit_rule": _validate_exit_rule(_EXIT_RULES_BY_STRATEGY.get(seed["name"])),
                    "created_at": now_iso(),
                }
                db[_trade_idea_key(seed["name"])] = record
                seeded += 1
            db[KEY_TRADE_IDEA_SEED_VERSION] = 1
    if seeded:
        log_print("portfolio_shelve: strategy シード投入", f"{seeded} 件")
    return seeded


def _rewrite_trade_idea_in_records(
    db: ShelveDB,
    old_name: str,
    new_name: Optional[str],
) -> List[str]:
    """全 record:* を走査し、memo[trade_idea] が old_name の銘柄を new_name に書き換える。

    - new_name=None なら空文字にリセット (削除時)
    - 変更があった record は updated_at を更新
    - 戻り値: 変更があった code_s のリスト

    呼び出し側で _flock + ShelveDB セッションを保持していること前提。
    """
    affected: List[str] = []
    if new_name is None:
        # 削除は銘柄の戦略の変更 (出口ルールが外れる) なので履歴に残す (issue #492)
        _ensure_strategy_history_baseline(db)
    record_keys = [k for k in db.keys() if k.startswith(KEY_RECORD_PREFIX)]
    for key in record_keys:
        record = db[key]
        if not isinstance(record, dict):
            continue
        memo = record.get("memo") or {}
        if memo.get("trade_idea") != old_name:
            continue
        new_memo = dict(memo)
        new_memo["trade_idea"] = new_name if new_name is not None else ""
        new_record = dict(record)
        new_record["memo"] = new_memo
        new_record["updated_at"] = now_iso()
        db[key] = new_record
        code_s = record.get("code_s") or key[len(KEY_RECORD_PREFIX):]
        affected.append(code_s)
        if new_name is None:
            _append_strategy_history(db, code_s, {
                "scope": "stock", "effective_date": datetime.now(JST).date().isoformat(),
                "recorded_at": now_iso(), "old": old_name, "new": "",
                "source": "master_delete", "reason": "戦略マスターから削除",
            })
    return affected


def _rename_trade_idea_in_history(db: ShelveDB, old_name: str, new_name: str) -> None:
    """戦略の変更履歴の中の旧名を新名に書き換える (改名時、呼び出し側で _flock 保持)。"""
    for key in [k for k in db.keys() if k.startswith(KEY_STRATEGY_HISTORY_PREFIX)]:
        history = db[key]
        if not any(old_name in (h.get("old"), h.get("new")) for h in history):
            continue
        db[key] = [
            {**h, **{f: new_name for f in ("old", "new") if h.get(f) == old_name}}
            for h in history
        ]


def _rewrite_trade_idea_in_episodes(
    db: ShelveDB,
    old_name: str,
    new_name: Optional[str],
) -> int:
    """全 episode_strategy:* を走査し、trade_idea が old_name のものを追従させる。

    - new_name を渡せば新名に書き換え (リネーム)
    - new_name=None ならキーごと削除 (戦略削除 → 未分類に戻す)

    削除で trade_idea="" を残さずキーごと消すのは、「未分類 = キーが存在しない」の
    不変条件を保つため。空文字が残ると銘柄単位の一括付与 (未設定のみ埋める) から
    漏れ、削除後の再分類フローが壊れる。

    record 側の _rewrite_trade_idea_in_records と対になる。呼び出し側で
    _flock + ShelveDB セッションを保持していること前提 (別トランザクションにすると
    record だけ書き換わってエピソードが取り残される)。

    戻り値: 変更したエピソード数
    """
    affected = 0
    keys = [k for k in db.keys() if k.startswith(KEY_EPISODE_STRATEGY_PREFIX)]
    for key in keys:
        record = db[key]
        if not isinstance(record, dict):
            continue
        if record.get("trade_idea") != old_name:
            continue
        if new_name is None:
            del db[key]
            episode_key = record.get("episode_key") or key[len(KEY_EPISODE_STRATEGY_PREFIX):]
            _append_strategy_history(db, episode_key.split("|")[0], {
                "scope": "episode", "episode_key": episode_key,
                "effective_date": datetime.now(JST).date().isoformat(), "recorded_at": now_iso(),
                "old": old_name, "new": "", "source": "master_delete",
                "reason": "戦略マスターから削除",
            })
        else:
            new_record = dict(record)
            new_record["trade_idea"] = new_name
            new_record["updated_at"] = now_iso()
            db[key] = new_record
        affected += 1
    return affected


def update_memo(
    code_s: str,
    fields: Dict[str, Any],
    *,
    effective_date: Optional[str] = None,
    source: str = "manual",
    reason: str = "",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """既存レコードの memo フィールドを部分更新する。

    trade_idea が変わるときは、同じトランザクションで戦略の変更履歴を1件追記する
    (issue #492)。effective_date はその戦略が有効になった日 (CSV 取込なら基準日、
    画面なら操作画面の日付)。省略時は今日。source / reason は履歴にだけ残る。

    部分更新セマンティクス:
    - fields に含まれるキーのみ更新する。fields に存在しないキーは現行値を保持
    - 値 "" を明示的に渡した場合は「メモ削除」として "" に上書き
    - 値 None は "" に正規化 (空文字送信と同じ扱い)

    バリデーション:
    - fields のキーは MEMO_FIELDS のサブセットでなければ ValueError
    - 値は str (または None) のみ許容、それ以外は TypeError
    - レコード未登録なら KeyError
    - 排他制御は transition_status と同じ _flock パターン

    差分判定:
    - fields の各 key について現行値と完全一致すれば no-op
      (action_log 追記なし、updated_at 据え置き)
    - 1 つでも変更があれば updated_at を更新 (action_log は記録しない)

    Returns: 更新後のレコード dict (no-op 時も現行 record を返す)
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    if not isinstance(fields, dict):
        raise TypeError(f"fields must be dict, got {type(fields).__name__}")

    unknown_keys = set(fields.keys()) - MEMO_FIELDS
    if unknown_keys:
        raise ValueError(
            f"portfolio_shelve: 未知の memo フィールド {sorted(unknown_keys)} "
            f"(許容値: {sorted(MEMO_FIELDS)})"
        )

    normalized_fields: Dict[str, Any] = {}
    for k, v in fields.items():
        if k in MEMO_LIST_FIELDS:
            # list[str] 専用フィールド (issue #187: gyoutai_themes)
            if not isinstance(v, list):
                raise TypeError(
                    f"portfolio_shelve: memo[{k!r}] must be list[str], "
                    f"got {type(v).__name__}"
                )
            if not all(isinstance(e, str) for e in v):
                raise TypeError(
                    f"portfolio_shelve: memo[{k!r}] must contain only str"
                )
            normalized_fields[k] = list(v)
        elif v is None:
            normalized_fields[k] = ""
        elif isinstance(v, str):
            normalized_fields[k] = v
        else:
            raise TypeError(
                f"portfolio_shelve: memo[{k!r}] must be str or None, "
                f"got {type(v).__name__}"
            )

    def _current_default(k: str) -> Any:
        return [] if k in MEMO_LIST_FIELDS else ""

    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            key = _record_key(normalized)
            if key not in db:
                raise KeyError(
                    f"portfolio_shelve: {normalized} はレコード未登録です"
                )
            record = db[key]
            current_memo = record.get("memo", {}) or {}

            # gyoutai_themes (list[str]) のマスター整合性チェック (issue #282)
            # - 空文字は除去 (スロットクリア)
            # - マスター登録済み name は採用
            # - 未登録 name で現行レコードに既に存在する場合は保持を許可 (移行漏れ救済)
            # - 純新規の未登録 name は ValueError
            if "gyoutai_themes" in normalized_fields:
                cleaned: List[str] = []
                current_themes = current_memo.get("gyoutai_themes") or []
                master_names = {
                    k[len(KEY_THEME_PREFIX):]
                    for k in db.keys()
                    if k.startswith(KEY_THEME_PREFIX)
                }
                for raw in normalized_fields["gyoutai_themes"]:
                    t = raw.strip()
                    if not t:
                        continue
                    if t in master_names or t in current_themes:
                        if t not in cleaned:
                            cleaned.append(t)
                        continue
                    raise ValueError(
                        f"portfolio_shelve: theme {t!r} はマスター未登録のため新規付与できません"
                    )
                normalized_fields["gyoutai_themes"] = cleaned

            # trade_idea の値チェック (issue #335: shelve マスター参照に移行)
            # - 空文字 (未分類) は常に許容
            # - 現行レコードに既に入っている値は保持を許可 (旧自由記述の救済)
            # - 純新規でマスター未登録の値は ValueError
            if "trade_idea" in normalized_fields:
                idea = normalized_fields["trade_idea"]
                current_idea = current_memo.get("trade_idea", "")
                if idea and idea != current_idea:
                    master_names = {
                        k[len(KEY_TRADE_IDEA_PREFIX):]
                        for k in db.keys()
                        if k.startswith(KEY_TRADE_IDEA_PREFIX)
                    }
                    if idea not in master_names:
                        raise ValueError(
                            f"portfolio_shelve: trade_idea {idea!r} はマスター未登録のため"
                            f"新規付与できません"
                        )

            changed = any(
                current_memo.get(k, _current_default(k)) != v
                for k, v in normalized_fields.items()
            )
            if not changed:
                log_print(
                    "portfolio_shelve: メモ更新スキップ (差分なし)",
                    normalized,
                )
                return record
            old_idea = current_memo.get("trade_idea", "") or ""
            new_idea = normalized_fields.get("trade_idea", old_idea)
            if new_idea != old_idea:
                # issue #492: 戦略の変更は出口ルールを変えるので、有効日つきで残す。
                # 基準値は変更を書き込む前に作る (変更前の値を基準値として残すため)
                _ensure_strategy_history_baseline(db)
                entry = {
                    "scope": "stock",
                    "effective_date": effective_date or datetime.now(JST).date().isoformat(),
                    "recorded_at": now_iso(),
                    "old": old_idea,
                    "new": new_idea,
                    "source": source,
                    "reason": reason,
                }
                # 保有中の付け替えは出口ルールを変える。変えた瞬間の状態を添える
                if record.get("status") == "1保" and old_idea:
                    entry["context"] = _strategy_change_context(
                        db, normalized, record, old_idea, new_idea)
                _append_strategy_history(db, normalized, entry)
            stage_entry = _stage_history_entry(current_memo, normalized_fields)
            if stage_entry:
                _append_list(db, f"{KEY_STAGE_HISTORY_PREFIX}{normalized}", stage_entry)
            record["memo"] = {**current_memo, **normalized_fields}
            record["updated_at"] = now_iso()
            db[key] = record
    log_print(
        "portfolio_shelve: メモ更新",
        normalized,
        f"keys={sorted(normalized_fields.keys())}",
    )
    return record


# ===========================================
# バックアップ層
# ===========================================

def backup_portfolio_db(
    *, db_path: Optional[str] = None, generations: int = 14
) -> List[str]:
    """portfolio_shelve の実体ファイルを日付付きで世代バックアップする。"""
    path = _resolve_db_path(db_path)
    if generations < 1:
        raise ValueError("generations は1以上を指定してください")

    created: List[str] = []
    log_print("portfolio_shelve: バックアップ開始", path)
    with _flock(path):
        for ext in _SHELVE_EXTENSIONS:
            target = path + ext
            if not os.path.exists(target):
                continue
            backup_fname = backup_file(target, 0, overwrite=True)
            if backup_fname:
                created.append(backup_fname)
            backups = sorted(
                glob.glob(f"{path}_[0-9][0-9][0-9][0-9][0-9][0-9]{ext}"),
                reverse=True,
            )
            for old_backup in backups[generations:]:
                os.remove(old_backup)
    log_print("portfolio_shelve: バックアップ完了", f"files={len(created)}")
    return created


# ===========================================
# my_watch_list.txt 一方向同期
# ===========================================

def _resolve_stock_names(code_list: List[str]) -> Dict[str, str]:
    """code_s ごとの銘柄名を解決する (stocks_shelve → research_shelve → "" の優先順)。

    portfolio_shelve は銘柄名を持たないため、表示や txt 同期で必要なら都度こちらを呼ぶ。
    両 shelve とも未登録なら空文字。
    """
    from db_shelve import STOCKS_SHELVE, RESEARCH_SHELVE  # 遅延 import (循環回避)

    result: Dict[str, str] = {c: "" for c in code_list}
    if not code_list:
        return result

    try:
        with ShelveDB(STOCKS_SHELVE, read_only=True) as db:
            for c in code_list:
                rec = db.get(c)
                if rec and rec.get("stock_name"):
                    result[c] = rec["stock_name"]
    except Exception:
        # stocks_shelve が無い等は無視 (research_shelve fallback に進む)
        pass

    missing = [c for c, n in result.items() if not n]
    if missing:
        try:
            with ShelveDB(RESEARCH_SHELVE) as db:
                for c in missing:
                    rec = db.get(c)
                    if rec and rec.get("stock_name"):
                        result[c] = rec["stock_name"]
        except Exception:
            pass

    return result


def sync_to_my_watch_list_txt(
    *,
    txt_path: Optional[str] = None,
    db_path: Optional[str] = None,
) -> str:
    """portfolio_shelve の現在状態を my_watch_list.txt に書き出す。

    一方向同期 (shelve → txt)。txt 廃止 issue (将来) で sync 自体を停止する想定。
    旧コードと既存運用との互換のため、Phase 3 完了後も同期は有効のまま残す。

    excluded=True のレコードは出力しない (`list_records` のデフォルトで除外される)。

    銘柄名は portfolio_shelve には保存されていないため stocks_shelve / research_shelve から
    都度引く (どちらにも無ければ code のみ書き出す)。

    フォーマット (現行 my_watch_list.txt 互換):
    - 1保 → "H<code_s><stock_name>" (H 接頭辞)
    - 2準 → "<code_s><stock_name>" (txt は 2 値しかないので 3監 扱い)
    - 3監 → "<code_s><stock_name>"

    出力順:
    - 1保 を先頭にまとめる (H 付きが先頭にある現行 txt の見た目を維持)
    - 各グループ内は code_s 昇順
    - 1保 と 3監/2準 の間に空行を 1 行入れる (現行 txt の見た目互換)

    Args:
        txt_path: 出力 txt パス。None なら ${DATA_DIR}/my_watch_list.txt
        db_path: portfolio_shelve のパス上書き (テスト用)

    Returns: 書き出した txt のパス
    """
    if txt_path is None:
        txt_path = os.path.join(DATA_DIR, "my_watch_list.txt")
    records = list_records(db_path=db_path)

    holds = sorted(
        (r for r in records if r.get("status") == "1保"),
        key=lambda r: r.get("code_s", ""),
    )
    others = sorted(
        (r for r in records if r.get("status") in ("2準", "3監")),
        key=lambda r: r.get("code_s", ""),
    )

    name_map = _resolve_stock_names([r.get("code_s", "") for r in holds + others])

    lines: List[str] = []
    for r in holds:
        code = r.get("code_s", "")
        lines.append(f"H{code}{name_map.get(code, '')}")
    if holds and others:
        lines.append("")
    for r in others:
        code = r.get("code_s", "")
        lines.append(f"{code}{name_map.get(code, '')}")

    txt_dir = os.path.dirname(txt_path)
    if txt_dir and not os.path.exists(txt_dir):
        os.makedirs(txt_dir, exist_ok=True)
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
        if lines:
            f.write("\n")

    log_print(
        f"portfolio_shelve: my_watch_list.txt 同期完了 holds={len(holds)} "
        f"others={len(others)} path={txt_path}"
    )
    return txt_path
