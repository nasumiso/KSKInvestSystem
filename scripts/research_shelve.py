#!/usr/bin/env python3
"""
銘柄調査DB (research_shelve) の基盤モジュール。

銘柄ごとの総合評価・手動メモ・決算スナップショット時系列を
永続化するための shelve ベースのラッパー。

既存の stocks_shelve とは別DBとして分離運用する:
- stocks_shelve: 揮発性キャッシュ (常に最新値で上書き)
- research_shelve: 不可逆な蓄積資産 (時系列履歴 + 手動メモ)

依存は一方向: stocks_shelve (読み取り) -> research_shelve (書き込み)
stocks_shelve 側のコードは変更しない。

本モジュールの公開関数 (upsert_research_record, upsert_snapshot,
delete_research_record 等) を経由して更新を行い、他のモジュールが
直接 ShelveDB(RESEARCH_SHELVE) を開いて書き換えてはならない。
"""

import fcntl
import glob
import hashlib
import os
import re
import threading
import unicodedata
from contextlib import contextmanager
from datetime import date
from typing import Any, Dict, List, Optional

from db_shelve import RESEARCH_SHELVE, ShelveDB

try:
    from ks_util import backup_file, log_print, log_warning
except ImportError:
    # テスト時の依存解決フォールバック
    import shutil as _shutil

    def log_print(*args, **kwargs):
        print(*args, **kwargs)

    def log_warning(*args, **kwargs):
        print("WARNING:", *args, **kwargs)

    def backup_file(fname, day=0, overwrite=False):  # type: ignore[override]
        # フォールバック版: ks_util がない環境での簡易実装
        if not os.path.exists(fname):
            return None
        backup_fname = fname + ".bak_fallback"
        _shutil.copy2(fname, backup_fname)
        return backup_fname


# ===========================================
# スキーマ定数
# ===========================================

# 銘柄コードの正規表現 (CLAUDE.md 規約: "0001"〜"9999" または "215A" 形式)
# 厳密に4文字。"123" / "1234A" / "A215" は reject する。
CODE_S_PATTERN = re.compile(r"^(?:\d{4}|\d{3}[A-Z])$")

# 日付形式 (YY.M = 月精度, YY.M.D = 日精度)
DATE_YY_M_PATTERN = re.compile(r"^(\d{2})\.(\d{1,2})(?:\.(\d{1,2}))?$")

# 総合評価の許容値
VALID_RATINGS = frozenset({"", "S", "A", "B", "C", "D", "E"})

# 決算コメントの期待度許容値 (◎/○/▲/△/× または未設定)
# 順序: ◎ > ○ > ▲ > △ > × (期待度が高い順)
VALID_EXPECTATIONS = frozenset({"", "◎", "○", "▲", "△", "×"})

# スナップショットのデータソース区分
VALID_DATA_SOURCES = frozenset({"manual", "migration", "auto"})

# レコードの既知フィールド (未知フィールドは警告ログに出す)
RECORD_FIELDS = frozenset(
    {
        "code_s",
        "stock_name",
        "stock_name_prev",
        "overview",
        "overall_rating",
        "institutional_comment",
        "memo",
        "inago_origin",
        "openwork",
        "cramer",
        "shikiho_comments",
        "shikiho_gyoseki",
        "kessan_comments",
        "snapshots",
        "analysis_date_raw",
        "kessan_date_raw",
        "corporate_url_override",
        "chat_links",
        "ir_qa",
    }
)

# 決算コメントの反応率を計算する期間 (キー名, 営業日数) のタプル列
# 表示・保存・後方互換正規化すべての場面でこの定数を参照する
KESSAN_REACTION_PERIODS = (("1d", 1), ("5d", 5), ("20d", 20))

# 決算コメントエントリの既知フィールド
KESSAN_COMMENT_FIELDS = frozenset(
    {
        "kessanbi",             # YYYY/MM/DD
        "quarter",              # 1-4 (int)
        "pre_expectation",      # ◎/○/△/× or ""
        "pre_outlook",          # 事前見通し (フリーテキスト)
        "post_price_change",    # [旧形式・後方互換用] 決算反応の株価変動率 (%) スナップショット
                                #   新規書込みでは使わない。読出時は post_price_changes に正規化される
        "post_price_changes",   # 決算反応の株価変動率 (%) スナップショット (dict)
                                #   {"1d": "+3.2", "5d": "+5.1"} 形式。取れない期間は空文字
        "post_comment",         # 決算後コメント (フリーテキスト)
        "held_before_kessan",   # 決算前に保有中だったか (bool, 未来エントリで永続化)
        "held_after_kessan",    # 決算後に保有中だったか (bool, 過去エントリで永続化)
        "kessan_matagi",        # 決算日をまたいで保有していたか (bool)
                                # 自動判定: held_before AND held_after / ログ☆由来 / UI手動
    }
)

# IR問い合わせ回答 (ir_qa) エントリの既知フィールド (issue #436)
IR_QA_FIELDS = frozenset(
    {
        "id",           # 追加時に採番する不変ID (uuid4().hex[:8])
        "answered_at",  # 回答日 (YYYY/MM/DD)
        "body",         # 回答内容 (sanitize_html 済みHTML)
    }
)

# IR問い合わせ回答の保持件数上限。超過時は answered_at 降順で古い側を切り捨てる
IR_QA_MAX = 10


def normalize_kessan_post_price_changes(entry: Dict[str, Any]) -> Dict[str, str]:
    """決算コメントエントリの post_price_changes を正規化する。

    - 新形式 dict があれば各期間キーを str に正規化して返す
    - dict に "pts" キー (PTS ナイトセッション前日比) があれば保持する
    - 無ければ旧 post_price_change を {"1d": <値>, "5d": ""} に補完
    - どちらも無ければ全期間 "" を返す
    """
    raw = entry.get("post_price_changes")
    result: Dict[str, str] = {key: "" for key, _ in KESSAN_REACTION_PERIODS}
    if isinstance(raw, dict):
        for key, _ in KESSAN_REACTION_PERIODS:
            v = raw.get(key, "")
            result[key] = str(v) if v else ""
        # PTS は KESSAN_REACTION_PERIODS とは別系統 (時間軸が違う) なので個別に扱う
        pts_v = raw.get("pts", "")
        if pts_v:
            result["pts"] = str(pts_v)
        return result
    legacy = entry.get("post_price_change", "") or ""
    if legacy:
        result["1d"] = str(legacy)
    return result

# 決算コメントの最大件数 (四半期12回分 ≒ 3年)
MAX_KESSAN_COMMENTS = 12

# スナップショットの既知フィールド
SNAPSHOT_FIELDS = frozenset(
    {
        "date_yy_m",
        "acquired_date",
        "ir_quant",
        "ir_comment",
        "quality_indicators",
        "rironkabuka_kairi",
        "data_source",
    }
)


# ===========================================
# バリデーション・正規化
# ===========================================

def normalize_code_s(code_s: Any) -> str:
    """銘柄コード文字列を正規化する。

    - 文字列型でない場合は TypeError
    - 前後の空白を除去
    - 英字部分を大文字化 (実データに "135a" のような小文字混入例が存在)
    """
    if not isinstance(code_s, str):
        raise TypeError(f"code_s must be str, got {type(code_s).__name__}")
    return code_s.strip().upper()


def validate_code_s(code_s: Any) -> None:
    """銘柄コードを検証する。正規化後にパターンに合致しなければ ValueError。"""
    normalized = normalize_code_s(code_s)
    if not CODE_S_PATTERN.match(normalized):
        raise ValueError(
            f"invalid code_s: {code_s!r} (正規化後={normalized!r}、"
            "期待形式は4文字の数字または3桁数字+大文字1文字)"
        )


def validate_date_yy_m(date_yy_m: Any) -> None:
    """スナップショットの日付形式を検証する。

    形式: "YY.M" / "YY.MM"（月精度）または "YY.M.D" / "YY.MM.DD"（日精度）
    例: "26.1", "25.11", "26.4.15"
    """
    if not isinstance(date_yy_m, str):
        raise TypeError(f"date_yy_m must be str, got {type(date_yy_m).__name__}")
    m = DATE_YY_M_PATTERN.match(date_yy_m)
    if not m:
        raise ValueError(
            f"invalid date_yy_m: {date_yy_m!r} (期待形式は 'YY.M' or 'YY.M.D')"
        )
    month = int(m.group(2))
    if not 1 <= month <= 12:
        raise ValueError(
            f"invalid date_yy_m month: {date_yy_m!r} (月は1-12の範囲)"
        )
    if m.group(3) is not None:
        day = int(m.group(3))
        if not 1 <= day <= 31:
            raise ValueError(
                f"invalid date_yy_m day: {date_yy_m!r} (日は1-31の範囲)"
            )


def to_date_yy_m(d) -> str:
    """date/datetime を "YY.M.D" 形式の date_yy_m 文字列に変換する。

    例: date(2026, 4, 15) -> "26.4.15"。validate_date_yy_m が受理する形式。
    """
    return f"{d.year % 100}.{d.month}.{d.day}"


def validate_rating(rating: Any) -> None:
    """総合評価を検証する。"""
    if rating not in VALID_RATINGS:
        raise ValueError(
            f"invalid overall_rating: {rating!r} (許容値: {sorted(VALID_RATINGS)})"
        )


def validate_data_source(data_source: Any) -> None:
    """スナップショットのデータソース区分を検証する。"""
    if data_source not in VALID_DATA_SOURCES:
        raise ValueError(
            f"invalid data_source: {data_source!r} "
            f"(許容値: {sorted(VALID_DATA_SOURCES)})"
        )


def date_yy_m_sort_key(date_yy_m: str) -> tuple:
    """スナップショット並び替え用のソートキーを返す。

    "26.1" -> (26, 1, 0), "25.11" -> (25, 11, 0), "26.4.15" -> (26, 4, 15)
    日なしは day=0 として同月内で先に来る。
    降順ソート時は sort(..., reverse=True) で最新が先頭になる。
    """
    m = DATE_YY_M_PATTERN.match(date_yy_m)
    if not m:
        raise ValueError(f"invalid date_yy_m for sort: {date_yy_m!r}")
    day = int(m.group(3)) if m.group(3) else 0
    return (int(m.group(1)), int(m.group(2)), day)


# ===========================================
# レコード・スナップショットのファクトリ
# ===========================================

def create_research_record(
    code_s: str,
    stock_name: str,
    *,
    stock_name_prev: Optional[str] = None,
    overview: str = "",
    overall_rating: str = "",
    institutional_comment: str = "",
    memo: str = "",
    inago_origin: str = "",
    openwork: str = "",
    cramer: str = "",
    shikiho_comments: Optional[List[str]] = None,
    shikiho_gyoseki: Optional[Dict[str, Any]] = None,
    kessan_comments: Optional[List[Dict[str, Any]]] = None,
    snapshots: Optional[List[Dict[str, Any]]] = None,
    analysis_date_raw: str = "",
    kessan_date_raw: str = "",
    corporate_url_override: str = "",
    chat_links: Optional[List[Dict[str, Any]]] = None,
    ir_qa: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """銘柄調査レコードのひな型 dict を生成する。

    - code_s は normalize_code_s で大文字化される
    - overall_rating は空/S〜E のみ許容
    - shikiho_comments / kessan_comments / snapshots はリストでない場合に空リストで補完
    - shikiho_gyoseki は四季報業績予想 (issue #346)。未入力は None
    - analysis_date_raw / kessan_date_raw はスプシ原文保持用(例: "11/13",
      "22四季報春" などの異形も許容。形式バリデーションはしない。型チェックのみ)
    - 返却した dict は upsert_research_record にそのまま渡せる
    """
    validate_code_s(code_s)
    normalized_code = normalize_code_s(code_s)
    if not isinstance(stock_name, str):
        raise TypeError(f"stock_name must be str, got {type(stock_name).__name__}")
    if stock_name_prev is not None and not isinstance(stock_name_prev, str):
        raise TypeError(
            f"stock_name_prev must be str or None, got {type(stock_name_prev).__name__}"
        )
    validate_rating(overall_rating)
    if not isinstance(analysis_date_raw, str):
        raise TypeError(
            f"analysis_date_raw must be str, got {type(analysis_date_raw).__name__}"
        )
    if not isinstance(kessan_date_raw, str):
        raise TypeError(
            f"kessan_date_raw must be str, got {type(kessan_date_raw).__name__}"
        )

    shikiho = list(shikiho_comments) if shikiho_comments else []
    kessan = list(kessan_comments) if kessan_comments else []
    snaps = list(snapshots) if snapshots else []

    return {
        "code_s": normalized_code,
        "stock_name": stock_name,
        "stock_name_prev": stock_name_prev,
        "overview": overview,
        "overall_rating": overall_rating,
        "institutional_comment": institutional_comment,
        "memo": memo,
        "inago_origin": inago_origin,
        "openwork": openwork,
        "cramer": cramer,
        "shikiho_comments": shikiho,
        "shikiho_gyoseki": shikiho_gyoseki,
        "kessan_comments": kessan,
        "snapshots": snaps,
        "analysis_date_raw": analysis_date_raw,
        "kessan_date_raw": kessan_date_raw,
        "corporate_url_override": corporate_url_override,
        "chat_links": _normalize_chat_links(chat_links),
        "ir_qa": _normalize_ir_qa(ir_qa),
    }


def create_snapshot(
    date_yy_m: str,
    *,
    acquired_date: str = "",
    ir_quant: str = "",
    ir_comment: str = "",
    quality_indicators: str = "",
    rironkabuka_kairi: str = "",
    data_source: str = "manual",
) -> Dict[str, Any]:
    """決算スナップショット1件の dict を生成する。

    - date_yy_m は業績(ir_quant)の決算日/修正日。validate_date_yy_m で検証
    - acquired_date は指標/理論株価(株価依存)の取得日 ("YY.M.D")。空可
    - data_source は manual/migration/auto のみ許容 (デフォルト manual)
    - 他フィールドは空文字をデフォルト (原文保持用)
    """
    validate_date_yy_m(date_yy_m)
    if acquired_date:
        validate_date_yy_m(acquired_date)
    validate_data_source(data_source)

    return {
        "date_yy_m": date_yy_m,
        "acquired_date": acquired_date,
        "ir_quant": ir_quant,
        "ir_comment": ir_comment,
        "quality_indicators": quality_indicators,
        "rironkabuka_kairi": rironkabuka_kairi,
        "data_source": data_source,
    }


# ===========================================
# プロセス間排他制御
# ===========================================

def _lock_path_for(db_path: Optional[str] = None) -> str:
    """ロックファイルパスを返す。"""
    base = db_path if db_path is not None else RESEARCH_SHELVE
    return base + ".lock"


# リエントラント検出用: 同一スレッドが既にロックを保持しているか
_flock_holder = threading.local()


@contextmanager
def _flock(db_path: Optional[str] = None):
    """research_shelve 書き込み用の排他ロック (fcntl.flock)。

    Web側 (helpers.py) とバッチ側 (upsert_snapshot 等) の両方が
    同じロックファイルを取ることで、プロセス間の read-modify-write
    競合を防止する。

    リエントラント対応: helpers が外側で _flock() を取得した状態で
    upsert_research_record() を呼ぶと内部でも _flock() に入るが、
    同一スレッドの場合はロック取得をスキップしてデッドロックを防ぐ。
    """
    if getattr(_flock_holder, "depth", 0) > 0:
        # 同一スレッドで既にロック保持中 → そのまま通過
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


# ===========================================
# CRUD層
# ===========================================

def _resolve_db_path(db_path: Optional[str]) -> str:
    """テスト時の差し替え用に db_path を解決する。"""
    return db_path if db_path is not None else RESEARCH_SHELVE


def _validate_record_for_upsert(record: Dict[str, Any]) -> None:
    """upsert 対象のレコードを検証する。

    - dict であること
    - code_s が必須 (欠落は ValueError)
    - code_s / overall_rating の値を検証
    - 未知フィールドがあれば警告ログを出す (保存は許容)
    """
    if not isinstance(record, dict):
        raise TypeError(f"record must be dict, got {type(record).__name__}")
    if "code_s" not in record:
        raise ValueError("record に code_s が必須です")
    validate_code_s(record["code_s"])
    if "overall_rating" in record:
        validate_rating(record["overall_rating"])

    unknown = set(record.keys()) - RECORD_FIELDS
    if unknown:
        log_warning(
            "research_shelve: 未知のレコードフィールドを保存します:",
            sorted(unknown),
        )


def _normalize_shikiho_comments(comments):
    """四季報コメントを List[dict] に正規化する（後方互換）。

    各要素を個別に判定し、str なら {"period": "", "comment": str} に変換。
    dict はそのまま保持。混在データにも対応。
    """
    if not comments:
        return []
    result = []
    for item in comments:
        if isinstance(item, str):
            result.append({"period": "", "comment": item})
        elif isinstance(item, dict):
            result.append(item)
    return result


def _normalize_chat_links(links):
    """外部チャットリンクを List[{"label", "url"}] に正規化する（後方互換, issue #265）。

    - list でなければ空リスト
    - 各要素は dict かつ url が http://・https:// 始まりの str のもののみ採用
    - label は str 化して strip。壊れたエントリ・不正 URL は捨てる
    """
    if not isinstance(links, list):
        return []
    result = []
    for item in links:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str):
            continue
        url = url.strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            continue
        label = item.get("label")
        label = label.strip() if isinstance(label, str) else ""
        result.append({"label": label, "url": url})
    return result


def _normalize_ir_qa(entries):
    """IR問い合わせ回答を List[{"id","answered_at","body"}] に正規化する (issue #436)。

    - list でなければ空リスト
    - 各要素は dict かつ body が str のもののみ採用。壊れたエントリは捨てる
    - id 欠落エントリは「配列位置 + answered_at + body」の決定的ハッシュで補う。
      読出しのたびに正規化が走るため、ここでランダム採番 (uuid4 等) をすると
      リクエストごとに id が変わり、UI が表示した entry_id での更新・削除が
      404 になる。id の採番は add_ir_qa でのみ行う
    - 位置 i を混ぜることで、answered_at と body が同一のエントリが2件あっても
      id が衝突しない
    """
    if not isinstance(entries, list):
        return []
    result = []
    for i, item in enumerate(entries):
        if not isinstance(item, dict):
            continue
        body = item.get("body")
        if not isinstance(body, str):
            continue
        answered_at = item.get("answered_at")
        answered_at = answered_at.strip() if isinstance(answered_at, str) else ""
        entry_id = item.get("id")
        entry_id = entry_id.strip() if isinstance(entry_id, str) else ""
        if not entry_id:
            seed = f"{i}\n{answered_at}\n{body}".encode("utf-8")
            entry_id = hashlib.sha1(seed).hexdigest()[:8]
        result.append({"id": entry_id, "answered_at": answered_at, "body": body})
    return result


def sort_ir_qa_desc(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """IR問い合わせ回答を answered_at 降順（新しい順）に並べ替える (issue #436)。

    answered_at が空・形式不正のエントリは最古扱いで末尾に寄せる。
    Python の sorted は安定ソートなので、同じ日付のエントリは元順序を保つ。
    """
    def _key(item: Dict[str, Any]) -> tuple:
        raw = (item.get("answered_at") or "").strip()
        parts = raw.split("/")
        if len(parts) != 3 or not all(p.isdigit() for p in parts):
            return (-1, 0, 0)
        return (int(parts[0]), int(parts[1]), int(parts[2]))

    return sorted(entries, key=_key, reverse=True)


def sort_shikiho_comments_desc(
    comments: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """四季報コメントを period 降順（新しい順）に並べ替える。

    period が空 または "-" のエントリは最古扱いで末尾に寄せる。
    空同士の相対順序は元リストの順序を維持する（過去インポート時の
    新しい順が保たれているため）。Python の sorted は安定ソートなので
    同キーのエントリは元順序を保つ。
    """
    def _key(item: Dict[str, Any]) -> tuple:
        period = (item.get("period") or "").strip()
        if not period or period == "-":
            return (-1, 0, 0)
        try:
            return date_yy_m_sort_key(period)
        except ValueError:
            return (-1, 0, 0)

    return sorted(comments, key=_key, reverse=True)


def has_shikiho_comment(record: Optional[Dict[str, Any]], period: str) -> bool:
    """record に period 号の四季報コメント (空でない) があるか。

    list_research_records() は正規化を通さないため、旧形式 (str要素) 混在に備えて正規化する。
    """
    comments = _normalize_shikiho_comments((record or {}).get("shikiho_comments") or [])
    return any(
        (c.get("period") or "").strip() == period and (c.get("comment") or "").strip()
        for c in comments
    )


# 公表済みの発売日。出典: https://str.toyokeizai.net/magazine/shikiho/20261216/
_SHIKIHO_RELEASE_DAYS = {(2026, 12): 16}
_SHIKIHO_DEFAULT_RELEASE_DAY = 21


def current_shikiho_period(today: Optional[date] = None) -> str:
    """暦日で発売済みの最新号を返す。公表日未登録の号は発売月の21日に切り替える。"""
    today = today or date.today()
    year = today.year
    month = today.month // 3 * 3
    release_day = _SHIKIHO_RELEASE_DAYS.get((year, month), _SHIKIHO_DEFAULT_RELEASE_DAY)
    if today.month == month and today.day < release_day:
        month -= 3
    if month <= 0:
        year -= 1
        month = 12
    return f"{year % 100:02d}.{month}"


def _normalize_research_record_on_read(record: Dict[str, Any]) -> Dict[str, Any]:
    """読出時の後方互換フィールドを補完する。"""
    record["shikiho_comments"] = _normalize_shikiho_comments(
        record.get("shikiho_comments", [])
    )
    # 四季報業績予想 (issue #346) は後付けフィールド。旧レコードは未入力扱い。
    record.setdefault("shikiho_gyoseki", None)
    if not isinstance(record.get("kessan_comments"), list):
        record["kessan_comments"] = []
    for entry in record["kessan_comments"]:
        if not isinstance(entry, dict):
            continue
        for key in (
            "kessan_matagi", "held_before_kessan", "held_after_kessan",
        ):
            if key not in entry:
                entry[key] = False
        entry["post_price_changes"] = normalize_kessan_post_price_changes(entry)
    if "corporate_url_override" not in record:
        record["corporate_url_override"] = ""
    if "stock_name_prev" not in record:
        record["stock_name_prev"] = None
    record["chat_links"] = _normalize_chat_links(record.get("chat_links"))
    record["ir_qa"] = _normalize_ir_qa(record.get("ir_qa"))
    return record


def _get_research_record(
    code_s: str,
    *,
    db_path: Optional[str] = None,
    locked: bool = False,
) -> Optional[Dict[str, Any]]:
    """1銘柄の調査レコードを取得する内部実装。"""
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    path = _resolve_db_path(db_path)
    if locked:
        with _flock(db_path):
            with ShelveDB(path) as db:
                record = db.get(normalized)
    else:
        with ShelveDB(path) as db:
            record = db.get(normalized)
    if record is not None:
        return _normalize_research_record_on_read(record)
    return None


def get_research_record(
    code_s: str,
    *,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """1銘柄の調査レコードを取得する。

    存在しなければ None。code_s は内部で正規化される。
    shikiho_comments は List[dict] に自動正規化される（後方互換）。
    kessan_comments は未設定の旧レコードに対し空リストで補完する（後方互換）。
    kessan_comments の各エントリに kessan_matagi / held_before_kessan /
    held_after_kessan が無ければ False で補完する（後方互換）。
    post_price_changes が無く旧 post_price_change のみがある場合、
    {"1d": <旧値>, "5d": ""} に正規化する（後方互換）。
    chat_links は未設定/壊れたエントリを除去して List[{"label","url"}] に正規化する。
    ir_qa は未設定/壊れたエントリを除去して List[{"id","answered_at","body"}] に
    正規化する（id 欠落時は決定的ハッシュで補完。読出しをまたいで安定する）。
    """
    return _get_research_record(code_s, db_path=db_path)


def get_research_record_locked(
    code_s: str,
    *,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """排他ロック取得中に1銘柄の調査レコードを取得する。

    別プロセスから運用中の research_shelve を読む用途向け。
    WebApp・バッチの書込みと同じ flock を使用し、dbm.dumb の読書競合を防ぐ。
    """
    return _get_research_record(code_s, db_path=db_path, locked=True)


def upsert_research_record(
    record: Dict[str, Any],
    *,
    db_path: Optional[str] = None,
) -> None:
    """銘柄調査レコードを追加または上書きする。

    - record["code_s"] は必須
    - 既存レコードがあれば完全上書き (部分マージは行わない)
    - 未知フィールドは警告ログ付きで保存 (後方互換のため)
    - fcntl.flock でプロセス間排他を保証
    """
    _validate_record_for_upsert(record)
    normalized = normalize_code_s(record["code_s"])
    stored = dict(record)
    stored["code_s"] = normalized
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            existed = normalized in db
            db[normalized] = stored
    if existed:
        log_print("research_shelve: レコード更新", normalized)
    else:
        log_print("research_shelve: レコード追加", normalized)


def sync_stock_name(
    code_s: str,
    new_name: str,
    *,
    db_path: Optional[str] = None,
) -> Optional[str]:
    """stock_name と stock_name_prev のみを排他的に書き換える。

    flock 取得中に最新レコードを読み、stock_name が new_name と異なる場合のみ
    更新し、旧名を stock_name_prev に保存する。他フィールド (memo/rating/snapshots 等)
    は書き戻し直前の最新値を使うため、flock 区間中に他プロセスが介入しなければ
    lost update は起きない。flock は UI 側 upsert_research_record と共通なので
    その間はシリアライズされる。

    Args:
        code_s: 銘柄コード (正規化される)
        new_name: 新しい銘柄名 (前後空白は strip)
        db_path: テスト用パス上書き

    Returns:
        str | None: 同期した旧名 (実際に更新が走ったとき)、未更新時は None。
        record が未登録の場合も None。
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    new_name_s = (new_name or "").strip()
    if not new_name_s:
        return None
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            if normalized not in db:
                return None
            record = db[normalized]
            current = (record.get("stock_name") or "").strip()
            if current == new_name_s:
                return None
            old_name = current
            # issue #236: stock_name_prev は手動エイリアス (俗称/旧表記での検索) として
            # 使えるため、既に値が入っている場合は自動上書きしない。空に戻したい場合は
            # UI から明示的に空文字保存してもらう。
            if not record.get("stock_name_prev"):
                record["stock_name_prev"] = current or None
            record["stock_name"] = new_name_s
            db[normalized] = record
    log_print(
        "research_shelve: stock_name 同期", normalized, old_name, "→", new_name_s
    )
    return old_name


def clear_stock_name_prev_field(
    code_s: str,
    *,
    db_path: Optional[str] = None,
) -> bool:
    """指定銘柄の stock_name_prev を None にリセットする (issue #236)。

    one-shot クリーンアップスクリプトから呼ぶ想定。
    _flock 区間内で read-modify-write を完結させ、Web UI / 他バッチが
    同レコードの他フィールド (memo 等) を同時更新していても lost update を起こさない。

    Returns:
        bool: 実際にクリアした場合 True、レコード未登録 or 既に None なら False
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            if normalized not in db:
                return False
            record = db[normalized]
            if not isinstance(record, dict) or not record.get("stock_name_prev"):
                return False
            record["stock_name_prev"] = None
            db[normalized] = record
    log_print("research_shelve: stock_name_prev クリア", normalized)
    return True


def delete_research_record(
    code_s: str,
    *,
    db_path: Optional[str] = None,
) -> bool:
    """銘柄調査レコードを削除する。

    成功時は True、非存在時は False (KeyError ではなく bool を返す)。
    fcntl.flock でプロセス間排他を保証。
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            if normalized not in db:
                return False
            del db[normalized]
    log_print("research_shelve: レコード削除", normalized)
    return True


# ===========================================
# スナップショット層
# ===========================================

def _validate_snapshot_for_upsert(snapshot: Dict[str, Any]) -> None:
    """upsert 対象のスナップショットを検証する。"""
    if not isinstance(snapshot, dict):
        raise TypeError(f"snapshot must be dict, got {type(snapshot).__name__}")
    if "date_yy_m" not in snapshot:
        raise ValueError("snapshot に date_yy_m が必須です")
    validate_date_yy_m(snapshot["date_yy_m"])
    if "data_source" in snapshot:
        validate_data_source(snapshot["data_source"])

    unknown = set(snapshot.keys()) - SNAPSHOT_FIELDS
    if unknown:
        log_warning(
            "research_shelve: 未知のスナップショットフィールドを保存します:",
            sorted(unknown),
        )


def _merge_snapshot(existing: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
    """同日の既存スナップショットと新規 snapshot をマージする。

    ユーザーが手で書いたフィールド (ir_comment) や、明示的にラベリング
    された data_source (manual/migration 等) を保持しつつ、自動生成
    フィールド (ir_quant, quality_indicators, rironkabuka_kairi) は
    新値で上書きする。

    マージポリシー:
    - ir_comment: 既存が空でなければ既存を保持。空なら新値を採用
    - data_source: 既存が "auto" 以外なら既存を保持
    - 他フィールド: 新値で上書き
    """
    merged = dict(incoming)
    existing_comment = existing.get("ir_comment", "")
    if existing_comment:
        merged["ir_comment"] = existing_comment
    existing_source = existing.get("data_source", "")
    if existing_source and existing_source != "auto":
        merged["data_source"] = existing_source
    return merged


def upsert_snapshot(
    code_s: str,
    snapshot: Dict[str, Any],
    *,
    overwrite_same_date: bool = True,
    db_path: Optional[str] = None,
) -> None:
    """指定銘柄のスナップショット配列に1件追加または上書きする。

    - overwrite_same_date=True (デフォルト): 同一 date_yy_m のエントリが既に
      存在する場合は **マージ** (ir_comment と非auto data_source は保持、
      自動生成フィールドは新値で更新)
    - overwrite_same_date=False: 同一 date_yy_m でも2件目として許容する
      (移行時の複数スナップショット同日発生への安全弁)
    - レコード自体が存在しなければ KeyError (自動作成はしない)
    - 追記後は date_yy_m 降順にソート (最新が先頭)

    ShelveDB は writeback=False なので、record["snapshots"] を直接
    append しても永続化されない。ここでは再代入パターンで書き戻す。
    """
    validate_code_s(code_s)
    normalized = normalize_code_s(code_s)
    _validate_snapshot_for_upsert(snapshot)
    new_date = snapshot["date_yy_m"]
    path = _resolve_db_path(db_path)

    with _flock(db_path):
        with ShelveDB(path) as db:
            if normalized not in db:
                raise KeyError(
                    f"research_shelve: レコード未登録の銘柄にスナップショットを"
                    f"追加できません: {normalized} "
                    f"(先に upsert_research_record を呼んでください)"
                )
            record = db[normalized]
            snapshots = list(record.get("snapshots") or [])

            if overwrite_same_date:
                same_date = [s for s in snapshots if s.get("date_yy_m") == new_date]
                snapshots = [s for s in snapshots if s.get("date_yy_m") != new_date]
                if same_date:
                    # 既存があればマージ。複数件あれば最新 (リスト末尾) を採用
                    merged = _merge_snapshot(same_date[-1], snapshot)
                    snapshots.append(merged)
                else:
                    snapshots.append(dict(snapshot))
            else:
                snapshots.append(dict(snapshot))
            snapshots.sort(
                key=lambda s: date_yy_m_sort_key(s["date_yy_m"]),
                reverse=True,
            )

            record["snapshots"] = snapshots
            db[normalized] = record  # 再代入で永続化

    log_print(
        "research_shelve: スナップショット追記",
        normalized,
        new_date,
        f"total={len(snapshots)}",
    )


# ===========================================
# フィルタ層
# ===========================================

# keyword 部分一致の対象フィールド
# issue #236: stock_name_prev も検索エイリアス (俗称/旧表記) として活用する
KEYWORD_SEARCH_FIELDS = (
    "stock_name",
    "stock_name_prev",
    "overview",
    "memo",
    "openwork",
    "cramer",
    "institutional_comment",
)


def _parse_rating_filter(rating: Optional[str]) -> Optional[set]:
    """rating フィルタ文字列を set に変換する。

    - None なら None (フィルタなし)
    - "S" なら {"S"}
    - "S,A" なら {"S", "A"} (カンマ区切り)
    - 空白や空要素は除外
    - VALID_RATINGS にない値があれば ValueError
    """
    if rating is None:
        return None
    tokens = [t.strip() for t in rating.split(",")]
    tokens = [t for t in tokens if t]
    if not tokens:
        return None
    invalid = [t for t in tokens if t not in VALID_RATINGS]
    if invalid:
        raise ValueError(
            f"invalid rating filter: {invalid} "
            f"(許容値: {sorted(VALID_RATINGS)})"
        )
    return set(tokens)


def normalize_for_search(text: str) -> str:
    """検索照合用に文字列を正規化する。

    NFKC で全角英数字記号を半角へ畳み込み (例: 'ＫＯＡ' → 'KOA')、
    さらに小文字化する。これにより半角キーワードで全角データに
    マッチできる (逆も同様)。比較する keyword 側・フィールド値側の
    双方に同じ正規化をかけて使う。
    """
    return unicodedata.normalize("NFKC", text).lower()


def _matches_keyword(record: Dict[str, Any], keyword_norm: str) -> bool:
    """レコードが keyword (正規化済み) を含むかを判定する。

    HTML タグが含まれるフィールドではタグを除去してから検索する。
    """
    from html_sanitizer import strip_html_tags

    for field in KEYWORD_SEARCH_FIELDS:
        value = record.get(field, "")
        if not isinstance(value, str):
            continue
        plain = strip_html_tags(value)
        if keyword_norm in normalize_for_search(plain):
            return True
    for snap in record.get("snapshots", []) or []:
        val = snap.get("ir_comment", "") or ""
        if keyword_norm in normalize_for_search(strip_html_tags(val)):
            return True
    for shikiho in record.get("shikiho_comments", []) or []:
        # 古いデータは str のまま残っている場合がある（後方互換）
        val = shikiho if isinstance(shikiho, str) else shikiho.get("comment", "") or ""
        if keyword_norm in normalize_for_search(strip_html_tags(val)):
            return True
    for entry in record.get("ir_qa", []) or []:
        val = entry.get("body", "") or ""
        if keyword_norm in normalize_for_search(strip_html_tags(val)):
            return True
    return False


def list_research_records(
    *,
    rating: Optional[str] = None,
    keyword: Optional[str] = None,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """銘柄調査レコードを一覧取得する。

    - rating: None でフィルタなし。"S" / "S,A" のようにカンマ区切り複数指定可
    - keyword: None でフィルタなし。部分一致 (大文字小文字無視)。対象は
      stock_name / overview / memo / openwork / cramer / institutional_comment
    - 結果は code_s 昇順
    """
    rating_set = _parse_rating_filter(rating)
    keyword_norm = normalize_for_search(keyword) if keyword else None
    path = _resolve_db_path(db_path)

    results: List[Dict[str, Any]] = []
    with ShelveDB(path) as db:
        for _, record in db.items():
            if not isinstance(record, dict):
                continue
            if rating_set is not None:
                if record.get("overall_rating", "") not in rating_set:
                    continue
            if keyword_norm is not None:
                if not _matches_keyword(record, keyword_norm):
                    continue
            results.append(record)

    results.sort(key=lambda r: r.get("code_s", ""))
    return results


def list_research_records_locked(
    *,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """排他ロック取得中に全調査レコードを取得する。

    MCP のような別プロセスの読み取り専用利用で使う。検索・整形は呼出側で
    行い、ロック区間を DB 読み込みだけに限定する。
    """
    path = _resolve_db_path(db_path)
    with _flock(db_path):
        with ShelveDB(path) as db:
            records = [record for _, record in db.items() if isinstance(record, dict)]
    return [_normalize_research_record_on_read(record) for record in records]


# ===========================================
# バックアップ層
# ===========================================

# shelve は .dat/.dir/.bak の3点セットで構成される (dbm.dumb)
_SHELVE_EXTENSIONS = (".dat", ".dir", ".bak")


def backup_research_db(
    *, db_path: Optional[str] = None, generations: int = 14
) -> List[str]:
    """research_shelve の実体ファイルを3点セットでバックアップする。

    - .dat / .dir / .bak の各ファイルを ks_util.backup_file() に渡す
    - 存在しないファイルはスキップ (例外にしない)
    - 戻り値: backup_file() が生成/特定した backup_fname のリスト
      (既存のバックアップ名と同じ場合も含む)
    """
    path = _resolve_db_path(db_path)
    if generations < 1:
        raise ValueError("generations は1以上を指定してください")
    created: List[str] = []
    log_print("research_shelve: バックアップ開始", path)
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
    log_print("research_shelve: バックアップ完了", f"files={len(created)}")
    return created


# ===========================================
# 表示整形層 (CLI用)
# ===========================================

_EMPTY_MARK = "-"
_SEPARATOR_LEN = 64


def _value_or_dash(value: Any) -> str:
    """空値を '-' に置換して表示する。"""
    if value is None:
        return _EMPTY_MARK
    text = str(value)
    return text if text else _EMPTY_MARK


def _indent_multiline(text: str, indent: str) -> str:
    """複数行文字列を1行目以降インデントして返す。空文字は '-'。"""
    if not text:
        return _EMPTY_MARK
    lines = text.split("\n")
    if len(lines) == 1:
        return lines[0]
    head = lines[0]
    tail = "\n".join(indent + ln for ln in lines[1:])
    return head + "\n" + tail


def format_record_full(record: Dict[str, Any]) -> str:
    """1銘柄の全フィールドとスナップショット時系列をASCII整形する。"""
    if not isinstance(record, dict):
        raise TypeError(f"record must be dict, got {type(record).__name__}")

    code_s = record.get("code_s", "????")
    stock_name = record.get("stock_name", "")
    rating = record.get("overall_rating", "") or "未評価"
    overview = record.get("overview", "")
    inst = record.get("institutional_comment", "")
    memo = record.get("memo", "")
    inago_origin = record.get("inago_origin", "")
    openwork = record.get("openwork", "")
    cramer = record.get("cramer", "")
    shikiho = record.get("shikiho_comments") or []
    kessan_comments = record.get("kessan_comments") or []
    snapshots = record.get("snapshots") or []
    analysis_date_raw = record.get("analysis_date_raw", "")
    kessan_date_raw = record.get("kessan_date_raw", "")

    sep = "=" * _SEPARATOR_LEN
    lines: List[str] = []
    lines.append(sep)
    lines.append(f"[{code_s}] {stock_name} (レーティング: {rating})")
    lines.append(sep)

    # --- 基本情報ブロック ---
    lines.append(f"概要         : {_indent_multiline(overview, ' ' * 15)}")
    lines.append(f"機関投資家   : {_indent_multiline(inst, ' ' * 15)}")
    lines.append(f"分析日       : {_value_or_dash(analysis_date_raw)}")
    lines.append(f"決算日       : {_value_or_dash(kessan_date_raw)}")
    lines.append("")

    # --- 手動メモ群ブロック ---
    lines.append("-- 手動メモ --")
    lines.append(f"メモ・総括     : {_indent_multiline(memo, ' ' * 17)}")
    lines.append(f"イナゴ元       : {_value_or_dash(inago_origin)}")
    lines.append(f"OpenWork      : {_indent_multiline(openwork, ' ' * 16)}")
    lines.append(f"ジムクレイマー : {_indent_multiline(cramer, ' ' * 17)}")
    if shikiho:
        lines.append(f"四季報コメント ({len(shikiho)}件):")
        for item in shikiho:
            if isinstance(item, dict):
                period = item.get("period", "") or "-"
                comment = item.get("comment", "")
            else:
                period = "-"
                comment = str(item)
            lines.append(f"  [{period}] {_indent_multiline(comment, ' ' * 8)}")
    else:
        lines.append(f"四季報コメント : {_EMPTY_MARK}")
    if kessan_comments:
        lines.append(f"決算コメント ({len(kessan_comments)}件):")
        for entry in kessan_comments:
            if not isinstance(entry, dict):
                continue
            kessanbi = entry.get("kessanbi", "-") or "-"
            quarter = entry.get("quarter", "-")
            pre_exp = entry.get("pre_expectation", "") or "-"
            pre = entry.get("pre_outlook", "")
            changes = normalize_kessan_post_price_changes(entry)
            reactions_parts = []
            for key, _ in KESSAN_REACTION_PERIODS:
                v = changes.get(key, "")
                reactions_parts.append(f"{key}={v}%" if v else f"{key}=-")
            reactions_str = " ".join(reactions_parts)
            post = entry.get("post_comment", "")
            matagi_mark = "◆" if entry.get("kessan_matagi") else ""
            lines.append(
                f"  [{kessanbi} {quarter}Q 期待度:{pre_exp} 反応:{reactions_str} {matagi_mark}]"
            )
            lines.append(f"    事前    : {_indent_multiline(pre, ' ' * 14)}")
            lines.append(f"    事後    : {_indent_multiline(post, ' ' * 14)}")
    else:
        lines.append(f"決算コメント   : {_EMPTY_MARK}")
    lines.append("")

    # --- スナップショットブロック ---
    if snapshots:
        lines.append(
            f"-- スナップショット (最新順、{len(snapshots)}件) --"
        )
        for snap in snapshots:
            date = snap.get("date_yy_m", "??.?")
            data_source = snap.get("data_source", "")
            lines.append(f"[{date}] ({data_source})")
            lines.append(
                f"  IR分析定量    : {_value_or_dash(snap.get('ir_quant'))}"
            )
            lines.append(
                f"  IR分析コメント : "
                f"{_indent_multiline(snap.get('ir_comment', ''), ' ' * 17)}"
            )
            lines.append(
                f"  クォリティ    : "
                f"{_indent_multiline(snap.get('quality_indicators', ''), ' ' * 16)}"
            )
            lines.append(
                f"  理論株価乖離  : "
                f"{_value_or_dash(snap.get('rironkabuka_kairi'))}"
            )
    else:
        lines.append("-- スナップショット (0件) --")

    lines.append(sep)
    return "\n".join(lines)


def format_record_summary(record: Dict[str, Any]) -> str:
    """一覧表示用の1行サマリを返す。

    タブ区切りで code_s / rating / stock_name / スナップショット数 / overview先頭。
    """
    if not isinstance(record, dict):
        raise TypeError(f"record must be dict, got {type(record).__name__}")
    code_s = record.get("code_s", "")
    rating = record.get("overall_rating", "") or "-"
    stock_name = record.get("stock_name", "") or "-"
    snap_count = len(record.get("snapshots") or [])
    overview = (record.get("overview", "") or "").replace("\n", " ")
    if len(overview) > 30:
        overview = overview[:30] + "..."
    if not overview:
        overview = _EMPTY_MARK
    return f"{code_s}\t{rating}\t{stock_name}\t{snap_count}\t{overview}"


# ===========================================
# CLI サブコマンド実装
# ===========================================

def _cmd_show(code_s: str, *, db_path: Optional[str] = None) -> int:
    """show サブコマンド本体。戻り値はプロセス終了コード。"""
    try:
        validate_code_s(code_s)
    except (ValueError, TypeError) as exc:
        log_warning("research_shelve show: 不正な code_s:", exc)
        return 2
    record = get_research_record(code_s, db_path=db_path)
    if record is None:
        log_print(
            f"research_shelve: {normalize_code_s(code_s)} "
            "に該当するレコードはありません"
        )
        return 1
    # 出力本体は標準出力へ直接書く (CLI表示の主目的)
    print(format_record_full(record))
    return 0


def _cmd_list(
    *,
    rating: Optional[str] = None,
    keyword: Optional[str] = None,
    db_path: Optional[str] = None,
) -> int:
    """list サブコマンド本体。"""
    try:
        records = list_research_records(
            rating=rating, keyword=keyword, db_path=db_path
        )
    except ValueError as exc:
        log_warning("research_shelve list: 不正なフィルタ:", exc)
        return 2

    header = "code_s\trating\tstock_name\tsnapshots\toverview"
    print(header)
    print("-" * len(header))
    for rec in records:
        print(format_record_summary(rec))
    print("-" * len(header))

    conditions: List[str] = []
    if rating:
        conditions.append(f"rating={rating}")
    if keyword:
        conditions.append(f"keyword={keyword}")
    cond_str = " ".join(conditions) if conditions else "no filter"
    print(f"{len(records)} records ({cond_str})")
    return 0


def _describe_field_value(value: Any) -> str:
    """fields --field の値を一覧向けに要約する。

    長文・入れ子構造は中身を出さず型と件数だけを示す。詳細は show で見る。
    """
    if isinstance(value, (list, tuple)):
        return f"{type(value).__name__}({len(value)})"
    if isinstance(value, dict):
        return f"dict({len(value)})"
    text = str(value).replace("\n", " ")
    if len(text) > 40:
        return text[:40] + "..."
    return text


def _cmd_fields(
    *,
    field: Optional[str] = None,
    db_path: Optional[str] = None,
) -> int:
    """fields サブコマンド本体。

    field 未指定ならフィールド別の非空件数、指定時はそのフィールドが
    非空のレコードを列挙する。
    """
    records = list_research_records(db_path=db_path)

    if field is None:
        counts: Dict[str, int] = {}
        for rec in records:
            for key, value in rec.items():
                if value not in (None, "", [], {}):
                    counts[key] = counts.get(key, 0) + 1
        print("count\tfield")
        for key, num in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"{num}\t{key}")
        print(f"-- {len(records)} records --")
        return 0

    header = "code_s\tstock_name\tvalue"
    print(header)
    print("-" * len(header))
    hit = 0
    for rec in records:
        value = rec.get(field)
        if value in (None, "", [], {}):
            continue
        hit += 1
        stock_name = rec.get("stock_name", "") or _EMPTY_MARK
        print(
            f"{rec.get('code_s', '')}\t{stock_name}\t"
            f"{_describe_field_value(value)}"
        )
    print("-" * len(header))
    print(f"{hit} / {len(records)} records (field={field})")
    return 0


def _cmd_backup(*, db_path: Optional[str] = None) -> int:
    """backup サブコマンド本体。"""
    created = backup_research_db(db_path=db_path)
    if not created:
        log_print(
            "research_shelve backup: 対象ファイルがありませんでした"
        )
    return 0


def _build_arg_parser():
    """CLI の argparse パーサーを構築する。"""
    import argparse

    parser = argparse.ArgumentParser(
        description="銘柄調査DB (research_shelve) の表示・バックアップCLI",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # show
    show_p = subparsers.add_parser(
        "show", help="特定銘柄の調査データを表示する"
    )
    show_p.add_argument(
        "code_s",
        type=str,
        help="証券コード (例: 3496, 215A)",
    )

    # list
    list_p = subparsers.add_parser(
        "list", help="レコードをフィルタ表示する"
    )
    list_p.add_argument(
        "--rating",
        type=str,
        default=None,
        help="総合評価フィルタ (例: S / S,A)",
    )
    list_p.add_argument(
        "--keyword",
        type=str,
        default=None,
        help="銘柄名・概要・メモへの部分一致 (大文字小文字無視)",
    )

    # fields
    fields_p = subparsers.add_parser(
        "fields", help="フィールド別の非空件数を表示する"
    )
    fields_p.add_argument(
        "--field",
        type=str,
        default=None,
        help="指定フィールドが非空のレコードを列挙する (例: ir_qa)",
    )

    # backup
    subparsers.add_parser("backup", help="DB本体のバックアップを作成する")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """CLI エントリポイント。"""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.command == "show":
        return _cmd_show(args.code_s)
    if args.command == "list":
        return _cmd_list(rating=args.rating, keyword=args.keyword)
    if args.command == "fields":
        return _cmd_fields(field=args.field)
    if args.command == "backup":
        return _cmd_backup()
    parser.error(f"unknown command: {args.command}")
    return 2  # pragma: no cover


if __name__ == "__main__":
    import sys

    sys.exit(main())
