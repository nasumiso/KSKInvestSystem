"""市場状態 State Machine (issue #117 Part A)

O'Neil/IBD原典に準拠した3状態モデル + 原典準拠DD/FTD判定 + ラリーアテンプト追跡を実装する。

3状態:
- confirmed_uptrend: 上昇トレンド確定
- uptrend_under_pressure: 上昇トレンドだが圧力下 (DD増加)
- market_in_correction: 調整相場

I/O は持たない純関数の集まり。market_db への永続化は make_market_db.py 側で行う。
詳細仕様は doc/spec/市場ステート仕様.md を参照。
"""

# ==================================================
# 状態定数
# ==================================================
CONFIRMED_UPTREND = "confirmed_uptrend"
UPTREND_UNDER_PRESSURE = "uptrend_under_pressure"
MARKET_IN_CORRECTION = "market_in_correction"

ALL_STATES = (CONFIRMED_UPTREND, UPTREND_UNDER_PRESSURE, MARKET_IN_CORRECTION)

# ==================================================
# 判定パラメータ (将来差し替え可能にするためモジュール定数化)
# ==================================================

# DD 失効
DD_EXPIRY_DAYS = 25  # 25取引日経過で失効
DD_RECOVERY_RATIO = 1.05  # DD発生日終値の1.05倍以上に達したら失効

# 状態遷移しきい値
DD_THRESHOLD_TO_PRESSURE = 4  # confirmed → pressure: 直近25日内 DD ≥ 4
DD_THRESHOLD_TO_CORRECTION = 6  # confirmed/pressure → correction: DD ≥ 6
DD_THRESHOLD_TO_CONFIRMED_FROM_PRESSURE = 4  # pressure → confirmed: DD < 4 復帰

# FTD 判定 (固定閾値、IBD中央値)
FTD_GAIN_THRESHOLD = 1.0  # %、ラリー Day 4 以降の最低上昇率
FTD_MIN_DAYS_FROM_RALLY_START = 3  # Day 1 から3取引日後 = Day 4

# 週足10MA = 日足50MA とほぼ同義 (10週 ≈ 50営業日)。指数価格の中期トレンド維持を補助判定する。
# 単純な < 0 ではノイズに反応するため、明確に下回る水準として -1% を採用。
WEEKLY_10MA_BREAK_THRESHOLD = -1.0  # %、price_kairi_wma10 がこれ以下なら明確割れ

# state_history 保持件数
STATE_HISTORY_MAX = 30


# ==================================================
# DD 失効
# ==================================================
def expire_distribution_days(dd_list, today_close, daily_history):
    """有効な DD のみを返す (純関数)。

    失効ルール:
    - 25取引日経過: daily_history で DD 日と当日のインデックス差 >= 25
    - 5%上昇: 当日終値 >= DD発生日終値 * 1.05
    - 境界: DD 日が daily_history に含まれない (窓外) → 失効扱い

    Args:
        dd_list: [(date_str, close_float), ...] DD のリスト
        today_close: float 当日終値
        daily_history: [date_str, ...] 直近の取引日リスト (新しい日が先頭)

    Returns:
        list: 失効していない DD のリスト (順序は元のまま)
    """
    if not dd_list or not daily_history:
        return []

    # daily_history の date → index の dict (新しい日 = index 0)
    history_index = {date: i for i, date in enumerate(daily_history)}
    today_idx = history_index.get(daily_history[0])  # 0 のはず

    valid = []
    for dd_date, dd_close in dd_list:
        # 5%上昇で失効
        if dd_close > 0 and today_close >= dd_close * DD_RECOVERY_RATIO:
            continue
        # daily_history に含まれない (窓外) → 失効扱い
        if dd_date not in history_index:
            continue
        # 25取引日経過で失効
        days_passed = history_index[dd_date] - today_idx
        if days_passed >= DD_EXPIRY_DAYS:
            continue
        valid.append((dd_date, dd_close))
    return valid


def drop_dd_before_ftd(dd_list, last_ftd_date):
    """直近の FTD 以前の DD を除く (純関数)。

    原典では、FTD で上昇確定に戻ったら DD は0から数え直す。
    毎日、直近20日の価格データから DD 候補を作り直すので、リストを空にするのではなく日付で除く。

    Args:
        dd_list: [(date_str, close_float), ...]
        last_ftd_date: 直近の FTD 成立日 ("YY/MM/DD")。None なら除かない
    """
    if not last_ftd_date:
        return list(dd_list)
    return [(d, c) for d, c in dd_list if d > last_ftd_date]


# ==================================================
# ラリーアテンプト追跡
# ==================================================
def update_rally_attempt(rally_meta, today, prev):
    """ラリーアテンプトの開始/リセット/維持を判定する (純関数)。

    Correction 状態のときに呼ばれることを想定。
    Confirmed/Pressure 状態では rally_meta はクリアする (呼び出し側で処理)。

    Args:
        rally_meta: dict {rally_attempt_start_date: str|None, rally_attempt_start_low: float|None}
        today: dict {date, close, low}
        prev: dict {date, close, low}

    Returns:
        dict: 更新後の rally_meta
    """
    start_date = rally_meta.get("rally_attempt_start_date")
    start_low = rally_meta.get("rally_attempt_start_low")

    # まだラリー開始していない: 当日 close > 前日 close で Day 1 確定
    if start_date is None:
        if today["close"] > prev["close"]:
            return {
                "rally_attempt_start_date": today["date"],
                "rally_attempt_start_low": today["low"],
            }
        return rally_meta

    # ラリー追跡中: 当日安値が start_low を下回ったらリセット
    if today["low"] < start_low:
        # リセット後、同日に新たな Day 1 を判定するかは仕様外 (次の取引日に再判定)
        return {
            "rally_attempt_start_date": None,
            "rally_attempt_start_low": None,
        }

    # 継続
    return rally_meta


# ==================================================
# FTD 判定
# ==================================================
def check_follow_through_day(today, prev, rally_meta, daily_history):
    """FTD (Follow-Through Day) 成立判定 (純関数)。

    成立条件:
    - rally_attempt_start_date is not None (ラリー追跡中)
    - Day 4 以降 (start から3取引日経過)
    - 当日安値 >= rally_attempt_start_low (リセット未発動)
    - 前日比 >= FTD_GAIN_THRESHOLD (固定 1.0%)
    - 当日出来高 > 前日出来高

    Args:
        today: dict {date, close, low, volume}
        prev: dict {close, volume}
        rally_meta: dict
        daily_history: [date_str, ...] 新しい日が先頭

    Returns:
        bool: FTD成立か
    """
    start_date = rally_meta.get("rally_attempt_start_date")
    start_low = rally_meta.get("rally_attempt_start_low")
    if not start_date or start_low is None:
        return False

    # 安値割れチェック
    if today["low"] < start_low:
        return False

    # Day 4 以降か
    history_index = {date: i for i, date in enumerate(daily_history)}
    if today["date"] not in history_index:
        return False
    if start_date in history_index:
        days_since_start = history_index[start_date] - history_index[today["date"]]
        if days_since_start < FTD_MIN_DAYS_FROM_RALLY_START:
            return False
    elif start_date > daily_history[-1]:
        return False
    # start_date が daily_history (直近 21 日) より古いときは Day 4 を過ぎている。
    # ここで落とすと、安値を割らずに長引いたラリーが FTD にならず調整に張り付く

    # 上昇率チェック
    if prev["close"] <= 0:
        return False
    pct_change = (today["close"] / prev["close"] - 1) * 100
    if pct_change < FTD_GAIN_THRESHOLD:
        return False

    # 出来高増チェック
    if today["volume"] <= prev["volume"]:
        return False

    return True


# ==================================================
# 状態遷移
# ==================================================
def is_below_10ma_clearly(kairi):
    """price_kairi_wma10 から「10週MA明確割れ」を判定する純関数。

    Args:
        kairi: price_kairi_wma10 (10週MAとの乖離率%)。None や数値以外の場合は False

    Returns:
        bool: kairi <= WEEKLY_10MA_BREAK_THRESHOLD (= -1.0%) なら True
    """
    if kairi is None:
        return False
    try:
        return float(kairi) <= WEEKLY_10MA_BREAK_THRESHOLD
    except (TypeError, ValueError):
        return False


def derive_state(prev_state, valid_dd_count, ftd_today, below_10ma=False):
    """前日 state と当日の DD 数 / FTD成立 / 10MA割れから、新 state を計算する (純関数)。

    遷移ルール (DD/FTD ベース):
    - market_in_correction → confirmed_uptrend: FTD成立
    - confirmed_uptrend → uptrend_under_pressure: 有効DD ≥ 4 (かつ < 6)
    - confirmed_uptrend → market_in_correction: 有効DD ≥ 6
    - uptrend_under_pressure → market_in_correction: 有効DD ≥ 6
    - uptrend_under_pressure → confirmed_uptrend: 有効DD < 4
    - それ以外: 状態維持

    補助ルール (週足10MA明確割れ = price_kairi_wma10 <= -1%):
    - confirmed_uptrend → market_in_correction: DD ≥ 4 かつ 10MA明確割れ (correction優先)
    - confirmed_uptrend → uptrend_under_pressure: DD < 4 でも 10MA明確割れ
    - uptrend_under_pressure → confirmed_uptrend: DD < 4 かつ NOT 10MA明確割れ

    Args:
        prev_state: 前日の state (None の場合は初期判定)
        valid_dd_count: 有効DD数
        ftd_today: bool 当日 FTD 成立か
        below_10ma: bool 週足10MA明確割れ (is_below_10ma_clearly の結果を渡す)

    Returns:
        tuple: (new_state, trigger_reason)
            trigger_reason は "ftd" / "dd>=4" / "dd>=6" / "dd>=4_and_below_10ma" /
            "below_10ma" / "dd<4_recover" / "init" / "stay"
    """
    # 初回 (prev_state なし) は遷移ルールと同じ閾値で判定
    # 補助ルールは初回判定では使わない (履歴がないため安全側)
    if prev_state is None or prev_state not in ALL_STATES:
        if valid_dd_count >= DD_THRESHOLD_TO_CORRECTION:
            return MARKET_IN_CORRECTION, "init"
        if valid_dd_count >= DD_THRESHOLD_TO_PRESSURE:
            return UPTREND_UNDER_PRESSURE, "init"
        return CONFIRMED_UPTREND, "init"

    if prev_state == MARKET_IN_CORRECTION:
        if ftd_today:
            return CONFIRMED_UPTREND, "ftd"
        return MARKET_IN_CORRECTION, "stay"

    if prev_state == CONFIRMED_UPTREND:
        # correction を優先評価 (より厳しい状態を優先)
        if valid_dd_count >= DD_THRESHOLD_TO_CORRECTION:
            return MARKET_IN_CORRECTION, "dd>=6"
        if valid_dd_count >= DD_THRESHOLD_TO_PRESSURE and below_10ma:
            return MARKET_IN_CORRECTION, "dd>=4_and_below_10ma"
        if valid_dd_count >= DD_THRESHOLD_TO_PRESSURE:
            return UPTREND_UNDER_PRESSURE, "dd>=4"
        if below_10ma:
            return UPTREND_UNDER_PRESSURE, "below_10ma"
        return CONFIRMED_UPTREND, "stay"

    if prev_state == UPTREND_UNDER_PRESSURE:
        if valid_dd_count >= DD_THRESHOLD_TO_CORRECTION:
            return MARKET_IN_CORRECTION, "dd>=6"
        if valid_dd_count < DD_THRESHOLD_TO_CONFIRMED_FROM_PRESSURE and not below_10ma:
            return CONFIRMED_UPTREND, "dd<4_recover"
        return UPTREND_UNDER_PRESSURE, "stay"

    # 想定外
    return prev_state, "stay"


# ==================================================
# 状態履歴
# ==================================================
def append_state_history(history, today_date, new_state, trigger):
    """state_history に1件追加。直近 STATE_HISTORY_MAX 件のみ保持。

    1日に複数回呼ばれる場合 (cron + 手動再実行など) の保護:
      - 既存と new_state が同じで、既存 trigger が遷移系 (= "stay"/"init" 以外) なら、
        既存エントリの trigger を保持して上書きしない。新規 trigger が "stay" でも
        元の遷移情報 (例: "dd>=4") が失われないようにする
      - state が異なる場合は新規 entry で置換 (= 同日内の遷移を反映)

    Args:
        history: 既存の履歴 [(date, state, trigger), ...] (新しいが先頭)
        today_date: str
        new_state: str
        trigger: str

    Returns:
        list: 更新後の履歴
    """
    if not isinstance(history, list):
        history = []
    # 同日エントリを探す
    existing = next((h for h in history if h[0] == today_date), None)
    if existing is not None:
        existing_state, existing_trigger = existing[1], existing[2]
        # 同日かつ state 同じで、既存が遷移系 trigger なら trigger を保持
        if existing_state == new_state and existing_trigger not in ("stay", "init"):
            trigger = existing_trigger
    # 既存エントリを除外して先頭に追加
    history = [h for h in history if h[0] != today_date]
    history.insert(0, (today_date, new_state, trigger))
    return history[:STATE_HISTORY_MAX]


# ==================================================
# direction_signal 互換変換
# ==================================================
def to_direction_signal(state, today_date):
    """state と日付から direction_signal 文字列を生成する。
    既存形式 "<value>,YYMMDD" を継続、value のみ変更。
    """
    return "%s,%s" % (state, today_date)


# ==================================================
# 表示用ヘルパー
# ==================================================
STATE_LABEL = {
    CONFIRMED_UPTREND: "上昇トレンド",
    UPTREND_UNDER_PRESSURE: "圧力下",
    MARKET_IN_CORRECTION: "調整相場",
}

STATE_CSS_CLASS = {
    CONFIRMED_UPTREND: "state-confirmed",
    UPTREND_UNDER_PRESSURE: "state-pressure",
    MARKET_IN_CORRECTION: "state-correction",
}

_DD_RECOVERY_PCT = round((DD_RECOVERY_RATIO - 1.0) * 100)
_FTD_MIN_DAY = FTD_MIN_DAYS_FROM_RALLY_START + 1

# /market テーブル列ヘッダー用の短いツールチップ (定数と同期)
MARKET_HEADER_TOOLTIPS = {
    "dd": (
        f"ディストリビューションデー (機関の売り抜け日: 前日比-0.2%以下かつ出来高増、ストーリング含む)。\n"
        f"直近{DD_EXPIRY_DAYS}営業日内の有効数。"
        f"{DD_THRESHOLD_TO_PRESSURE}で圧力下、{DD_THRESHOLD_TO_CORRECTION}で調整相場。"
    ),
    "ftd": (
        f"調整相場中はラリー経過日数 (Day N)、それ以外は直近FTD成立日。\n"
        f"FTD: Day {_FTD_MIN_DAY}以降に前日比+{FTD_GAIN_THRESHOLD:.1f}%以上かつ出来高増で上昇トレンド復帰。"
    ),
    "state": (
        f"市場の3状態 (DDと週足10MA乖離で自動判定)。\n"
        f"上昇トレンド: 通常 / "
        f"圧力下: DD {DD_THRESHOLD_TO_PRESSURE}〜{DD_THRESHOLD_TO_CORRECTION - 1}または10週MA明確割れ / "
        f"調整相場: DD {DD_THRESHOLD_TO_CORRECTION}+またはDD {DD_THRESHOLD_TO_PRESSURE}+＆10週MA明確割れ。"
    ),
}


def get_market_state_legend():
    """折りたたみ凡例用の説明データ (定数から動的に組み立てる)。"""
    return [
        {
            "title": "市場状態（3状態と遷移）",
            "items": [
                (
                    STATE_LABEL[CONFIRMED_UPTREND],
                    f"通常運転 (有効DD < {DD_THRESHOLD_TO_CONFIRMED_FROM_PRESSURE} かつ 10週MA明確割れなし)",
                ),
                (
                    STATE_LABEL[UPTREND_UNDER_PRESSURE],
                    f"警戒 (有効DD {DD_THRESHOLD_TO_PRESSURE}〜{DD_THRESHOLD_TO_CORRECTION - 1}、"
                    f"または 10週MA乖離 {WEEKLY_10MA_BREAK_THRESHOLD:.1f}%以下)",
                ),
                (
                    STATE_LABEL[MARKET_IN_CORRECTION],
                    f"防御優先 (有効DD {DD_THRESHOLD_TO_CORRECTION}以上、"
                    f"または 有効DD {DD_THRESHOLD_TO_PRESSURE}以上＋10週MA乖離 {WEEKLY_10MA_BREAK_THRESHOLD:.1f}%以下)。"
                    "復帰は FTD 成立のみ",
                ),
            ],
        },
        {
            "title": "DD（ディストリビューションデー）",
            "items": [
                ("発生", "前日比 -0.2%以下 かつ 出来高増 (高値圏のストーリング含む)"),
                (
                    "失効",
                    f"{DD_EXPIRY_DAYS}取引日経過 / 発生日終値から +{_DD_RECOVERY_PCT}%上昇 / FTD成立でリセット",
                ),
                (
                    "見方",
                    f"「有効数 / {DD_THRESHOLD_TO_CORRECTION}」。"
                    f"黄＝圧力下水準 ({DD_THRESHOLD_TO_PRESSURE}〜{DD_THRESHOLD_TO_CORRECTION - 1})、"
                    f"赤＝調整水準 ({DD_THRESHOLD_TO_CORRECTION}+)",
                ),
            ],
        },
        {
            "title": "FTD / ラリー",
            "items": [
                ("ラリー", "調整相場中の反発試行。前日比プラスで Day 1、開始日安値を割るとリセット"),
                (
                    "FTD",
                    f"ラリー Day {_FTD_MIN_DAY} 以降に前日比 +{FTD_GAIN_THRESHOLD:.1f}%以上 かつ 出来高増"
                    " (安値割れなし) → 上昇トレンドへ復帰",
                ),
                ("見方", "調整中は「ラリー Day N」、それ以外は直近 FTD 成立日を表示"),
            ],
        },
    ]


def format_state_label(state):
    """state 値を日本語ラベルに変換する。未知の値は元値を返す。"""
    if state is None:
        return ""
    return STATE_LABEL.get(state, state)


def find_state_transition_date(state_history, current_state):
    """state_history (新しい順) から current_state が続いている最初の日付を返す。

    遷移日 = 過去にさかのぼって current_state が連続する最も古い日。

    Args:
        state_history: [(date, state, trigger), ...] (新しい日が先頭)
        current_state: 現在の state

    Returns:
        str | None: 遷移日。current_state エントリが無い・空履歴は None
    """
    if not state_history or current_state is None:
        return None
    transition_date = None
    for entry in state_history:
        if not entry or len(entry) < 2:
            break
        date_str, state = entry[0], entry[1]
        if state == current_state:
            transition_date = date_str
        else:
            break
    return transition_date


def extract_ftd_history(state_history, max_count=3):
    """state_history から trigger=='ftd' のエントリ日付を新しい順に返す。

    Args:
        state_history: [(date, state, trigger), ...] (新しい日が先頭)
        max_count: 最大件数

    Returns:
        list[str]: FTD成立日の日付リスト
    """
    if not state_history:
        return []
    result = []
    for entry in state_history:
        if not entry or len(entry) < 3:
            continue
        if entry[2] == "ftd":
            result.append(entry[0])
            if len(result) >= max_count:
                break
    return result


def calc_rally_day(rally_start_date, daily_history):
    """ラリーアテンプト開始日から当日までの取引日数 (Day N) を返す。

    correction 状態でラリーアテンプトが追跡されているとき、
    Day 1 = ラリー開始日、Day 4 以降が FTD 判定対象になる。

    Args:
        rally_start_date: state_meta.rally_attempt_start_date (str | None)
        daily_history: [date_str, ...] 新しい日が先頭

    Returns:
        int | None: Day N (1始まり)。ラリー未開始または日付不一致なら None
    """
    if not rally_start_date or not daily_history:
        return None
    try:
        start_idx = daily_history.index(rally_start_date)
    except ValueError:
        return None
    # daily_history は新しい日が先頭、当日は index 0
    # start_idx は当日から見て start_idx 日前 → Day = start_idx + 1
    return start_idx + 1
