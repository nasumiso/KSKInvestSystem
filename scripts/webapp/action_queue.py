"""トップページの「今日のアクション」(issue #372)。

相場起点の項目 (出口ライン「防」・防のあとの MA 回復・決算接近・ブレイク) と、データの手入れが要る項目
(ステージ・残高CSV・約定CSV・四季報・感情スコア・評価台帳・月次の振り返り) を出す。各項目は1行に集約し、期限が過ぎるか
手入れを済ませると消える。順位・RS の急落とセクターの悪化は、過去の値を残しておらず
新しく悪化したことを判定できないので扱わない。
"""

import os
from datetime import date, datetime, timedelta
from functools import cached_property
from typing import Any, Dict, List, Optional

import numpy as np

import portfolio_shelve as ps
import research_shelve
import stage_llm
from exit_line import is_valid_ma_recovery
from ks_util import get_price_day, log_warning
from webapp.helpers import (
    _bulk_get_stock_data,
    _parse_kessanbi,
    _parse_research_update_md,
)
from webapp.routes.portfolio import STATUS_VALUE_TO_LABEL, STATUS_VALUE_TO_QUERY

# 証券会社ごとの「これより古ければ催促する」日数。ここに無い証券会社は催促しない。
# SBI はめったに取引しないので長め。
BROKER_STALE_DAYS = {"楽天": 7, "SBI": 30}

# 四季報コメントを必須とするステータス (優先順)。
SHIKIHO_STATUSES = ("1保", "2準")

# 決算予定日の何日前から出すか (暦日、当日を含む)。
# 保有・準保有は事前見通しを書く時間を取るため長め。監視は直前に知らせるだけ。
KESSAN_NEAR_DAYS = 7
KESSAN_NEAR_DAYS_WATCH = 3
# 保有の行に銘柄名を並べる上限。超えた分は「他N銘柄」にまとめる。
KESSAN_NAME_LIMIT = 3
# 「N銘柄」「他N銘柄」に重ねるポップアップに並べる銘柄の上限。
POPUP_NAME_LIMIT = 5

# 「防」の初点灯とブレイクの発生を何営業日出すか (発生日を含む。土日だけ除き、祝日は考慮しない)。
# トップを開かない日があっても見逃さず、点きっぱなしの銘柄で毎日埋まらない長さ。
SIGNAL_SHOW_BUSDAYS = 3
# 出すブレイクの種類 (表示と内訳の順)。ブ・週ブは make_stock_db.extract_signals の kind、
# ブ+ はブのうち直前が締まっていて出来高が平均の2倍以上のもの (strong。issue #578)。
BREAKOUT_KINDS = ("ブ+", "ブ", "週ブ")
# 決算・「防」のあと、何日までステージの更新を促すか (暦日)。
# 過ぎたら出さない (更新しないまま古くなった銘柄で点きっぱなしにしないため)。
STAGE_AFTER_EVENT_DAYS = 14

# 評価台帳の制約 (#542、doc/spec/銘柄評価仕様.md の「Status」)。
# 1保なら台帳で Active が原則だが、ファンダの仮説で持たない戦略は除く。
# 戦略マスターで改名されたら例外が効かなくなり、行に出るので気づける
RATING_EXEMPT_STRATEGIES = ("大型高配当", "短期イベント", "短期底値リバ")
# 上限 (Active / Watch) は stock_ratings.STATUS_LIMITS。上限超過を知らせる月 (決算シーズン明け。5・8・11・2月の決算が出そろった翌月)
RATING_REVIEW_MONTHS = (3, 6, 9, 12)
# 決算発表日から何日過ぎても台帳が更新されていなければ、Active の更新待ちとして出す (暦日)。
# それまでの間 (決算の当日から) は「決算後の台帳更新」として銘柄名を出す
RATING_STALE_DAYS = 14
# Watch のまま何回決算をまたいだら出すか (売りの4分類の「時間切れ」)
RATING_WATCH_KESSAN = 2


class _Material:
    """防・決算・ブレイク・ステージの行が共有する材料。初めて使うときに1回だけ読む。"""

    @cached_property
    def records(self) -> List[Dict[str, Any]]:
        return ps.list_records()

    @cached_property
    def stocks(self) -> Dict[str, Dict[str, Any]]:
        return _bulk_get_stock_data([r["code_s"] for r in self.records])

    @cached_property
    def exits(self) -> Dict[str, Dict[str, Any]]:
        return _recorded_exits(self.records, self.stocks)

    @cached_property
    def stage_llm(self) -> Dict[str, Dict[str, Any]]:
        return ps.latest_stage_llm_map()

    def name(self, code_s: str) -> str:
        return (self.stocks.get(code_s) or {}).get("stock_name") or code_s


def _recorded_exits(records: List[Dict[str, Any]],
                    stock_map: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """1保の銘柄ごとに、記録済みの「防」から今のシグナルと初点灯日を返す。

    {code_s: {"signal": dict|None, "first_defense": "YYYY-MM-DD"}}。判定と記録は日次バッチ
    (webapp.helpers.record_hold_exit_alerts) が行い、ここでは読むだけにする (トップを速く保つため)。
    最後の記録が銘柄の最新の株価日と同じなら、今も「防」とみなす。
    戦略を変えたり出口ルールを外したりした銘柄の古い記録は読まない (バッチは出口ルールの無い銘柄の
    記録を消さないため)。記録の cycle_id の末尾が今の「戦略|出口ルール」と一致するものだけ使う。
    """
    rules = {i.get("name"): i.get("exit_rule") for i in ps.list_trade_ideas() if i.get("name")}
    suffixes = {}  # code_s -> 今の「|戦略|ルールID」
    for r in records:
        strategy = (r.get("memo") or {}).get("trade_idea")
        if r.get("status") == "1保" and isinstance(rules.get(strategy), dict):
            suffixes[r["code_s"]] = f"|{strategy}|{ps.exit_rule_id(rules[strategy])}"
    result = {}
    for code_s, state in ps.list_exit_alert_states().items():
        if (code_s not in suffixes or not isinstance(state, dict)
                or not str(state.get("cycle_id", "")).endswith(suffixes[code_s])):
            continue
        events = sorted((e for e in state.get("events") or [] if isinstance(e, dict) and e.get("date")),
                        key=lambda e: str(e["date"]))
        if not events:
            continue
        price_log = (stock_map.get(code_s) or {}).get("price_log") or []
        latest = str(price_log[0][0]) if price_log else None
        result[code_s] = {
            "signal": events[-1] if str(events[-1]["date"]) == latest else None,
            "first_defense": str(events[0]["date"]),
        }
    return result


def _real_today() -> date:
    """実際の今日 (テストで差し替えるため関数にしている)。"""
    return date.today()


def _busdays_since(start: date, today: date) -> int:
    """start から today までの営業日数 (start 当日は 0)。"""
    return int(np.busday_count(start, today))


def _item(text: str, url: str, link_label: str) -> Dict[str, str]:
    return {"text": text, "url": url, "link_label": link_label}


def _with_popup(item: Dict[str, Any], label: str, entries: List[str], unit: str = "銘柄") -> Dict[str, Any]:
    """text 中の label (「N銘柄」「他N銘柄」) に、まとめた銘柄の「コード 銘柄名」をポップアップで重ねる。"""
    if entries:
        lines = entries[:POPUP_NAME_LIMIT]
        if len(entries) > POPUP_NAME_LIMIT:
            lines.append(f"他{len(entries) - POPUP_NAME_LIMIT}{unit}")
        item["popup_label"], item["popup"] = label, "\n".join(lines)
    return item


def _stock_item(prefix: str, entries: List[tuple[str, str, str]], url: str,
                link_label: str, popup_entries: Optional[List[str]] = None, *,
                unit: str = "銘柄") -> Dict[str, Any]:
    """本文に出す銘柄名とコードを渡し、上限を超えた分はポップアップにまとめる。"""
    visible = entries[:KESSAN_NAME_LIMIT]
    text = prefix + "・".join(name + suffix for _, name, suffix in visible)
    hidden = (popup_entries or [f"{code_s} {name}" for code_s, name, _ in entries])[KESSAN_NAME_LIMIT:]
    label = f"他{len(hidden)}{unit}"
    if hidden:
        text += f" {label}"
    item = _item(text, url, link_label)
    item.update(stock_prefix=prefix, stock_entries=visible)
    return _with_popup(item, label, hidden, unit)


def _balance_csv_item(today: date) -> Optional[Dict[str, str]]:
    """残高CSVの基準日が古い証券会社を1行にまとめる。一度も取り込んでいない口座は催促しない。

    現物・信用の片方だけ取り込むと、もう片方は古い基準日のまま残る。
    古い側を見逃さないよう、証券会社ごとに最も古い基準日で判定する。
    """
    oldest: Dict[str, str] = {}
    for s in ps.list_position_sources():
        broker, as_of = s.get("broker"), s.get("as_of")
        if broker in BROKER_STALE_DAYS and as_of:
            oldest[broker] = min(oldest.get(broker, as_of), as_of)
    stale = []
    for broker, as_of in oldest.items():
        as_of_date = date.fromisoformat(as_of)
        days = (today - as_of_date).days
        if days > BROKER_STALE_DAYS[broker]:
            stale.append(f"{broker} ({as_of_date.month}/{as_of_date.day} 時点、{days}日前)")
    if not stale:
        return None
    return _item("残高CSVが古い: " + "・".join(stale), "/portfolio", "保有銘柄で取り込む")


def _fill_csv_item(today: date) -> Optional[Dict[str, str]]:
    """約定CSVの取込を実行してから日が経った証券会社を1行にまとめる。"""
    stamps = ps.get_fill_import_at()
    stale = []
    for broker, limit in BROKER_STALE_DAYS.items():
        stamp = stamps.get(broker)
        if not stamp:
            stale.append(f"{broker} (取込記録なし)")
            continue
        days = (today - datetime.fromisoformat(stamp).date()).days
        if days > limit:
            stale.append(f"{broker} ({days}日前)")
    if not stale:
        return None
    return _item("約定CSVが未取込: " + "・".join(stale), "/trade-history", "売買履歴で取り込む")


def _shikiho_item(today: date) -> Optional[Dict[str, str]]:
    """保有・準保有のうち、今号の四季報コメントが未入力の銘柄数を1行にまとめる。"""
    period = research_shelve.current_shikiho_period()
    research = {r["code_s"]: r for r in research_shelve.list_research_records()}
    missing = []  # [(status, 件数)]
    for status in SHIKIHO_STATUSES:
        n = sum(
            1 for r in ps.list_records(status)
            # research 未登録は入力ページの対象外なので数えない
            if r["code_s"] in research
            and not research_shelve.has_shikiho_comment(research[r["code_s"]], period)
        )
        if n:
            missing.append((status, n))
    if not missing:
        return None
    counts = "・".join(f"{STATUS_VALUE_TO_LABEL[s]} {n}銘柄" for s, n in missing)
    # 入力ページの絞り込みは単一選択なので、優先度の高いステータスへ飛ばす
    url = f"/portfolio/shikiho?status={STATUS_VALUE_TO_QUERY[missing[0][0]]}&todo=1"
    return _item(f"四季報 {period} が未入力: {counts}", url, "入力する")


def _emotion_item(today: date) -> Optional[Dict[str, str]]:
    """日曜に、その週 (月〜日) の感情スコアの記録が無ければ促す (issue #480 → #593)。

    #593 から感情は量の計算に使わず、日曜の見直しで記録するだけ。曜日は実際の今日で判定する
    (17時前でも日曜は日曜なので、get_price_day の today は使わない)。
    """
    real = _real_today()
    if real.weekday() != 6:
        return None
    rows = ps.list_emotion_scores()
    monday = (real - timedelta(days=6)).isoformat()
    if rows and rows[-1]["date"] >= monday:
        return None
    return _item("感情スコア: 今週の感情を記録 (日曜の見直し)", "/portfolio?status=hold", "保有銘柄で入れる")


def _fng_fear_item(today: date) -> Optional[Dict[str, str]]:
    """日本版 F&G が Extreme Fear の日に、買い向かいの準備を促す (issue #593)。

    信用評価損益率の買い向かい期間中は、合図待ちの案内を出さない。
    """
    import exposure_guide  # 遅延 import (webapp.helpers との循環回避)
    import margin_estimate

    fng, _ = exposure_guide.read_fng_jp(today=today)
    if fng is None or fng >= margin_estimate.FNG_EXTREME_FEAR:
        return None
    if margin_estimate.boost_until(exposure_guide.read_credit_history(), today.isoformat()):
        return None
    return _item(f"準備: 日本版 F&G が Extreme Fear ({fng:.0f})。拾う候補と余力を確かめる"
                 " (買い向かうのは信用の合図が出てから)", "/portfolio?status=hold", "保有銘柄を見る")


def _rating_items(today: date, mat: Optional[_Material] = None) -> List[Dict[str, Any]]:
    """評価台帳と保有ステータスのずれ・上限超過と、更新待ちを各1行にまとめる (#542)。

    Status はここでは変えない。変えるのは判断なので、人が台帳を更新する。
    """
    import gyoseki  # 遅延 import (起動時に読むと重い)
    import stock_ratings

    mat = mat or _Material()
    ratings = {r["code_s"]: r for status in (None, "Archive") for r in stock_ratings.list_ratings(status)}
    records = {r["code_s"]: r for r in mat.records}
    items = []

    gaps = []  # 「コード 銘柄名 (理由)」
    for code_s, r in records.items():
        status = (ratings.get(code_s) or {}).get("status", "未登録")
        idea = (r.get("memo") or {}).get("trade_idea")
        if r.get("status") == "1保" and status != "Active" and idea not in RATING_EXEMPT_STRATEGIES:
            name = (ratings.get(code_s) or {}).get("name") or (mat.stocks.get(code_s) or {}).get("stock_name", "")
            gaps.append(f"{code_s} {name} (1保なのに台帳は{status})")
    for code_s, rt in sorted(ratings.items()):
        held = (records.get(code_s) or {}).get("status")
        if rt["status"] == "Active" and held not in ("1保", "2準"):
            gaps.append(f"{code_s} {rt['name']} (Active なのに{held or 'ポートフォリオに無い'})")
        elif rt["status"] == "Watch" and held is None:
            gaps.append(f"{code_s} {rt['name']} (Watch なのにポートフォリオに無い)")
    if gaps:
        item = _item(f"台帳と保有のずれ: {len(gaps)}銘柄", "/stock-ratings", "台帳を見る")
        items.append(_with_popup(item, f"{len(gaps)}銘柄", gaps))
    # 銘柄数の整理は都度ではなく、決算シーズン明けの月にまとめて行う。上限内に収めれば消える
    limits = stock_ratings.STATUS_LIMITS
    if _real_today().month in RATING_REVIEW_MONTHS:
        counts = {s: sum(1 for rt in ratings.values() if rt["status"] == s) for s in limits}
        over = [f"{s} {counts[s]}/{n}" for s, n in limits.items() if counts[s] > n]
        if over:
            # 外す候補は整理の材料。ChatGPT の list_stock_ratings にも同じものが出る
            active = [rt for rt in ratings.values() if rt["status"] in limits]
            candidates = stock_ratings.archive_candidates(
                active, {c: r.get("status") for c, r in records.items()},
                {rt["code_s"]: gyoseki.load_kessan_dates(rt["code_s"])["kessan"] for rt in active},
                _real_today())
            label = f"外す候補 {len(candidates)}銘柄"
            item = _item("台帳の整理 (決算シーズン明け): 上限超過 " + "・".join(over)
                         + (f"、{label}" if candidates else ""), "/stock-ratings", "台帳を見る")
            items.append(_with_popup(item, label, [
                f"{c['code_s']} {c['name']} ({'、'.join(c['reasons'])})" for c in candidates]))

    recent = []  # 決算の当日〜RATING_STALE_DAYS 日の Active: (決算日, code_s, 銘柄名)
    recent_watch = []  # 同じ期間の Watch: 「コード 銘柄名 (決算日)」。過ぎても更新待ちには移さない
    stale = []
    # 決算の当日の朝から出すため実際の今日で判定する (17時前の get_price_day だと当日の決算が入らない)
    real_today = _real_today()
    for code_s, rt in sorted(ratings.items()):
        if rt["status"] not in limits:
            continue
        updated = rt.get("updated_at", "")
        past = [d for d in gyoseki.load_kessan_dates(code_s)["kessan"] if d <= real_today.isoformat()]
        if rt["status"] == "Active" and past:
            last = date.fromisoformat(past[-1])
            if updated >= past[-1]:
                continue
            if (today - last).days > RATING_STALE_DAYS:
                stale.append(f"{code_s} {rt['name']} (Active、{_md(last)} の決算が未反映)")
            else:
                recent.append((last, code_s, rt["name"]))
        elif rt["status"] == "Watch" and sum(1 for d in past if d > updated) >= RATING_WATCH_KESSAN:
            stale.append(f"{code_s} {rt['name']} (Watch のまま決算を{RATING_WATCH_KESSAN}回またいだ)")
        elif rt["status"] == "Watch" and past and updated < past[-1]:
            last = date.fromisoformat(past[-1])
            if (real_today - last).days <= RATING_STALE_DAYS:
                recent_watch.append(f"{code_s} {rt['name']} ({_md(last)})")
    if recent:
        # 決算直後は分析し忘れに気づけるよう銘柄名を本文に出す。過ぎたら下の「更新待ち」に移る
        recent.sort()
        items.append(_stock_item(
            "決算後の台帳更新: ", [(code_s, name, f" ({_md(day)})") for day, code_s, name in recent],
            "/stock-ratings", "台帳を見る",
        ))
    if recent_watch:
        # Watch は件数が多くなりうるので件数だけ出し、銘柄はポップアップにする
        label = f"Watch {len(recent_watch)}銘柄"
        items.append(_with_popup(_item(f"決算後の台帳更新: {label}", "/stock-ratings", "台帳を見る"),
                                 label, recent_watch))
    if stale:
        item = _item(f"台帳の更新待ち: {len(stale)}銘柄", "/stock-ratings", "台帳を見る")
        items.append(_with_popup(item, f"{len(stale)}銘柄", stale))
    return items


def _trade_review_item(today: date) -> Optional[Dict[str, str]]:
    """前月分の月次振り返り (trade_review/YYYY-MM.md) が無ければ促す (issue #540)。

    開発方針で、前月分の振り返りが済むまでその月の新機能に着手しないと決めているため。
    月の切り替わりは実際の今日で判定する (17時前の get_price_day だと月初めが前月扱いになる)。
    """
    import trade_review  # 遅延 import (webapp.helpers との循環回避)

    first = _real_today().replace(day=1)
    prev = date.fromordinal(first.toordinal() - 1)
    if os.path.exists(os.path.join(trade_review.REVIEW_DIR, f"{prev:%Y-%m}.md")):
        return None
    return _item(f"月次の振り返り: {prev.month}月分がまだ (済むまで新機能に着手しない)",
                 "/trade-history/reviews", "振り返りを見る")


def _portfolio_review_item(today: date, mat: _Material) -> Optional[Dict[str, Any]]:
    """前回の保有の点検より後に、点検のきっかけが起きていれば促す (issue #589)。

    平時は出さない (日を決めずに、防・幅超え・市場ステート・維持率の変化で点検する)。
    ロット単位の幅超えは「防」 (銘柄の戦略の線) では拾えないので、エピソードを組んで見る。
    """
    import exposure_guide  # 遅延 import (トップで使うときだけ読む)
    import portfolio_review
    from webapp import trade_episodes

    hold = {r["code_s"] for r in mat.records if r.get("status") == "1保"}
    lots = portfolio_review.open_lots(trade_episodes.build_fill_episodes(), ps.list_trade_ideas(),
                                      ps.list_fill_strategies(), _real_today().isoformat())
    over = [x["lot_key"] for x in lots if x["over_width"] and x["code_s"] in hold]
    lit = [c for c, e in mat.exits.items() if e.get("signal") and c in hold]
    trig = portfolio_review.triggers_since(portfolio_review.latest_review(), lit, over,
                                           exposure_guide._load_exposure_log()["history"])
    if not portfolio_review.has_trigger(trig):
        return None
    text = f"保有の点検: {portfolio_review.trigger_text(trig)} (/portfolio-review)"
    url, link_label = "/portfolio?status=hold", "保有銘柄を見る"
    new_over = set(trig["new_lot_over"])
    if not new_over:
        return _item(text, url, link_label)

    entries = []
    for lot in lots:
        if lot["lot_key"] not in new_over:
            continue
        code_s = lot["code_s"]
        opened = _md(date.fromisoformat(lot["open_date"]))
        suffix = f" ({opened}建・{lot['kind']}{lot['qty']:,}株)"
        entries.append((code_s, lot["stock_name"] or mat.name(code_s), suffix))
    return _stock_item(text + "　", entries, url, link_label,
                       [f"{code_s} {name}{suffix}" for code_s, name, suffix in entries], unit="ロット")


def _md(day: date) -> str:
    return f"{day.month}/{day.day}"


def _has_outlook(record: Optional[Dict], day: date) -> bool:
    """その決算日の事前見通し (期待度か見通し文) が書かれているか。空白だけは未記入。"""
    kessanbi = day.strftime("%Y/%m/%d")
    return any(
        e.get("kessanbi") == kessanbi
        and ((e.get("pre_expectation") or "").strip() or (e.get("pre_outlook") or "").strip())
        for e in (record or {}).get("kessan_comments") or []
    )


def _with_line_price(reason: str, signal: Dict[str, Any]) -> str:
    """「防」の理由に、割れた線 (損切りラインか移動平均) の価格を添える。記録に値が無ければ理由だけ。"""
    price = signal.get("stop_loss_line") if reason == "損切りライン割れ" else signal.get("ma_value")
    return f"{reason} {price:,.0f}円" if isinstance(price, (int, float)) else reason


def _exit_items(today: date, mat: Optional[_Material] = None) -> List[Dict[str, Any]]:
    """保有で出口ライン「防」が今の保有サイクルで初めて点いてから3営業日の銘柄を、1銘柄1行で出す。

    点きっぱなしの銘柄 (持ち続けると決めたもの) で毎日埋まらないよう、初点灯からの日数で切る。
    今日も「防」のままの銘柄だけを出す (割れから戻った銘柄は急ぎの判断が要らない)。
    割れた理由ごとに割れた線の価格 (最新の記録時点) を、末尾に戦略を添える。
    4営業日目以降も「防」のまま持っている銘柄は、件数の1行にまとめて出し続ける
    (損切りしないまま持っていることを毎日目に入れるため。中身はポップアップ)。
    """
    mat = mat or _Material()
    strategies = {r["code_s"]: (r.get("memo") or {}).get("trade_idea") for r in mat.records}
    rows, stale = [], []
    for code_s, ev in mat.exits.items():
        signal, first = ev["signal"], ev["first_defense"]
        if not (signal and signal["level"] == "防" and first):
            continue
        first_day = date.fromisoformat(first)
        busdays = _busdays_since(first_day, today)
        if busdays < 0:
            continue
        reasons = "・".join(_with_line_price(r, signal) for r in signal.get("reasons") or [])
        if busdays >= SIGNAL_SHOW_BUSDAYS:
            stale.append((first_day, code_s, f"{code_s} {mat.name(code_s)} {reasons} ({_md(first_day)}〜)"))
            continue
        suffix = f" {reasons} ({_md(first_day)}〜)"
        if strategies.get(code_s):
            suffix += f" 戦略 {strategies[code_s]}"
        rows.append((first_day, code_s, suffix))
    items = [
        _stock_item(f"出口ライン: {code_s} ", [(code_s, mat.name(code_s), suffix)],
                    "/portfolio?status=hold", "手仕舞い")
        for _, code_s, suffix in sorted(rows)
    ]
    if stale:
        stale.sort()  # 初点灯の古い順 (長く持ち続けている銘柄が先)
        items.append(_with_popup(_item(
            f"出口ライン ({SIGNAL_SHOW_BUSDAYS + 1}営業日以上): {len(stale)}銘柄",
            _charts_url("hold", [c for _, c, _ in stale]), "手仕舞い",
        ), f"{len(stale)}銘柄", [entry for _, _, entry in stale]))
    for item in items:
        item["scene"] = "防"  # issue #591: トップでこの場面の教訓を添える目印
    return items


def recent_ma_recovery(record: Dict[str, Any], rule: Any, state: Any,
                       today: date) -> Optional[Dict[str, Any]]:
    """今日のアクションとチャートに出す、現在の戦略の直近の回復記録。"""
    strategy = (record.get("memo") or {}).get("trade_idea")
    if (record.get("status") not in ("1保", "2準") or not isinstance(rule, dict)
            or not isinstance(state, dict)
            or not str(state.get("cycle_id", "")).endswith(f"|{strategy}|{ps.exit_rule_id(rule)}")):
        return None
    recoveries = [x for x in state.get("recoveries") or [] if is_valid_ma_recovery(x)]
    if not recoveries:
        return None
    last = max(recoveries, key=lambda x: str(x["date"]))
    if any(str(e.get("date") or "") > str(last["date"])
           for e in state.get("events") or [] if isinstance(e, dict)):
        return None
    day = date.fromisoformat(str(last["date"]))
    return last if 0 <= _busdays_since(day, today) < SIGNAL_SHOW_BUSDAYS else None


def _recovery_items(today: date, mat: Optional[_Material] = None) -> List[Dict[str, Any]]:
    """「防」のあと MA の上に戻った保有・準保有を、戻った日から3営業日、ステータスごとに1行で出す (issue #526)。

    判定と記録は日次バッチ (webapp.helpers.record_hold_exit_alerts) が行い、ここでは読むだけ。
    戻ったあとにまた「防」が記録された銘柄は出さない。戦略を変えた銘柄の古い記録は読まない。
    """
    mat = mat or _Material()
    rules = {i.get("name"): i.get("exit_rule") for i in ps.list_trade_ideas() if i.get("name")}
    states = ps.list_exit_alert_states()
    found: Dict[str, List] = {}  # status -> [(戻った日, code_s, 表示)]
    for r in mat.records:
        status, code_s = r.get("status"), r["code_s"]
        strategy = (r.get("memo") or {}).get("trade_idea")
        rule, state = rules.get(strategy), states.get(code_s)
        last = recent_ma_recovery(r, rule, state, today)
        if last is None:
            continue
        day = date.fromisoformat(str(last["date"]))
        # どの戦略の MA かが分かるよう戦略名を前に付ける (例: GARP日足50MA)
        line = strategy + (last.get("ma_label") or "MA")
        if isinstance(last.get("ma_value"), (int, float)):
            line += f" {last['ma_value']:,.0f}円"
        found.setdefault(status, []).append((day, code_s, f" ({line}・{_md(day)})"))
    items = []
    for status, label, action in (("1保", "防のあと回復", "チャート一覧で見る"),
                                  ("2準", "MA回復", "チャート一覧で入り直しを検討")):
        hits = sorted(found.get(status, []), key=lambda h: (-h[0].toordinal(), h[1]))
        if not hits:
            continue
        order = [c for _, c, _ in hits]
        items.append(_stock_item(
            f"{label}: {STATUS_VALUE_TO_LABEL[status]} ",
            [(c, mat.name(c), suffix) for _, c, suffix in hits],
            _charts_url(STATUS_VALUE_TO_QUERY[status], order), action,
        ))
    return items


def _breakout_items(today: date, mat: Optional[_Material] = None) -> List[Dict[str, Any]]:
    """ブ・週ブが出てから3営業日の銘柄を、保有・準保有は銘柄名で、監視は件数で各1行にまとめる。"""
    from make_stock_db import extract_signals  # 遅延 import (webapp 起動時に読まない)

    mat = mat or _Material()
    found: Dict[str, Dict[str, Dict[str, Any]]] = {}  # status -> code_s -> {kinds, day}
    for r in mat.records:
        status = r.get("status")
        if status not in ("1保", "2準", "3監"):
            continue
        for sig in extract_signals(mat.stocks.get(r["code_s"]) or {}):
            day = sig.get("sig_date")
            kind = "ブ+" if sig["kind"] == "ブ" and sig.get("strong") else sig["kind"]
            if kind not in BREAKOUT_KINDS or not isinstance(day, date):
                continue
            if not 0 <= _busdays_since(day, today) < SIGNAL_SHOW_BUSDAYS:
                continue
            hit = found.setdefault(status, {}).setdefault(r["code_s"], {"kinds": set(), "day": day})
            hit["kinds"].add(kind)
            hit["day"] = max(hit["day"], day)

    def kinds_label(kinds: set) -> str:
        return "・".join(k for k in BREAKOUT_KINDS if k in kinds)

    def ordered(hits: Dict[str, Dict[str, Any]]) -> List[str]:
        # ブ+ の銘柄を先に (本文の銘柄名・ポップアップとも)、その中で発生日の新しい順 (同日はコード順)
        return sorted(hits, key=lambda c: ("ブ+" not in hits[c]["kinds"], -hits[c]["day"].toordinal(), c))

    items = []
    for status, action in (("1保", "増し玉を検討"), ("2準", "入り直しを検討")):
        hits = found.get(status)
        if not hits:
            continue
        order = ordered(hits)
        entries = [(c, mat.name(c), f" ({kinds_label(hits[c]['kinds'])})") for c in order]
        items.append(_stock_item(
            f"ブレイク点灯: {STATUS_VALUE_TO_LABEL[status]} ", entries,
            _charts_url(STATUS_VALUE_TO_QUERY[status], order), f"チャート一覧で{action}",
            [f"{c} {name}{suffix}" for c, name, suffix in entries],
        ))
    watch = found.get("3監")
    if watch:
        counts = "・".join(
            f"{k}{n}" for k in BREAKOUT_KINDS
            if (n := sum(1 for h in watch.values() if k in h["kinds"]))
        )
        order = ordered(watch)
        items.append(_with_popup(_item(
            f"監視のブレイク: {len(watch)}銘柄 ({counts})", _charts_url("watch", order), "チャート一覧で見る"
        ), f"{len(watch)}銘柄", [f"{c} {mat.name(c)} ({kinds_label(watch[c]['kinds'])})" for c in order]))
    return items


def _charts_url(status_query: str, codes: List[str]) -> str:
    """行に出ている銘柄だけを、その順でチャート一覧に出すリンク。status はチャート一覧の戻り先"""
    return f"/portfolio/charts?status={status_query}&codes={','.join(codes)}"


def _stage_item(today: date, mat: Optional[_Material] = None) -> Optional[Dict[str, str]]:
    """決算・「防」のあと14日以内で、ステージをまだ更新していない保有・準保有の数を1行にまとめる。

    チャートが変わりやすい出来事の後だけ促す (更新日の古さだけで数えると、ほぼ全銘柄が常に該当する)。
    チャート一覧でステージを保存すると更新日が今日になり、消える。
    両方に当たる銘柄は「防の後」として1回だけ数える。
    出来事に当たらない保有でも、LLM の読み取りと重ならず、その後に見直していなければ
    「LLM と不一致」として数える (issue #580)。「据え置き」を押すと更新日が今日になり、消える。
    """
    mat = mat or _Material()
    counts: Dict[str, Dict[str, int]] = {"防の後": {}, "決算後": {}, "LLM と不一致": {}}
    hits: Dict[str, date] = {}  # code_s -> 出来事の日 (チャート一覧に新しい順で渡す)
    for r in mat.records:
        status = r.get("status")
        if status not in ("1保", "2準"):
            continue
        code_s = r["code_s"]
        # 更新日はブラウザが保存した実際の日付。株価の基準日 (17時前は前日) で年を補うと、
        # 当日の保存を去年と読んでしまう
        updated = _parse_research_update_md((r.get("memo") or {}).get("last_research_update"), _real_today())
        events = []
        first = (mat.exits.get(code_s) or {}).get("first_defense") if status == "1保" else None
        if first:
            events.append(("防の後", date.fromisoformat(first)))
        kessan_day = _parse_kessanbi((mat.stocks.get(code_s) or {}).get("kessan_jisseki_date", ""))
        if kessan_day:
            events.append(("決算後", kessan_day))
        for label, day in events:
            if 0 <= (today - day).days <= STAGE_AFTER_EVENT_DAYS and not (updated and updated >= day):
                counts[label][status] = counts[label].get(status, 0) + 1
                hits[code_s] = day
                break
        llm = mat.stage_llm.get(code_s)
        if (code_s not in hits and status == "1保"
                and stage_llm.is_mismatch((r.get("memo") or {}).get("stage") or "", llm, updated)):
            counts["LLM と不一致"][status] = counts["LLM と不一致"].get(status, 0) + 1
            hits[code_s] = date.fromisoformat(llm["run_date"])
    parts = [
        f"{label} " + "・".join(f"{STATUS_VALUE_TO_LABEL[st]} {n}" for st, n in sorted(c.items()))
        for label in ("決算後", "防の後", "LLM と不一致") if (c := counts[label])
    ]
    if not parts:
        return None
    has_hold = any("1保" in c for c in counts.values())
    order = sorted(hits, key=lambda c: (-hits[c].toordinal(), c))
    return _item(
        "ステージ未更新: " + "、".join(parts),
        _charts_url("hold" if has_hold else "semi", order), "チャート一覧で更新",
    )


def _kessan_items(today: date, mat: Optional[_Material] = None) -> List[Dict[str, Any]]:
    """決算が近い銘柄を、保有・準保有・監視の各1行にまとめる。

    保有・準保有は事前見通しが未記入の銘柄だけを数え、書くと消える。
    監視は記入を求めず、決算日を過ぎるまで件数だけ出す。

    予定日は銘柄DBから直接読む。決算カレンダーの元データ (pf_kessan_shelve) は
    日次バッチの終わりまで前日のままなので、そこを経由すると出し遅れる。
    予定日が無い・過去日の銘柄は、株探に次回予定日がまだ載っていないので出さない。
    """
    mat = mat or _Material()
    records, stocks = mat.records, mat.stocks
    near: Dict[str, List] = {}  # status -> [(予定日, code_s, 銘柄名)]
    for r in records:
        stock = stocks.get(r["code_s"]) or {}
        day = _parse_kessanbi(stock.get("kessanbi", ""))
        limit = KESSAN_NEAR_DAYS_WATCH if r.get("status") == "3監" else KESSAN_NEAR_DAYS
        if day and 0 <= (day - today).days <= limit:
            near.setdefault(r.get("status"), []).append((day, r["code_s"], stock.get("stock_name", "")))
    if not near:
        return []

    research = {r["code_s"]: r for r in research_shelve.list_research_records()}

    def pending(status: str) -> List:
        return sorted(n for n in near.get(status, []) if not _has_outlook(research.get(n[1]), n[0]))

    items = []
    hold = pending("1保")
    if hold:
        items.append(_stock_item(
            "決算が近い: 保有 ", [(c, name or c, f" ({_md(day)})") for day, c, name in hold],
            "/disclosure", "決算・開示で見通しを書く",
        ))
    semi = pending("2準")
    if semi:
        first, last = semi[0][0], semi[-1][0]
        span = _md(first) if first == last else f"{_md(first)}〜{_md(last)}"
        items.append(_with_popup(_item(
            f"決算が近い: 準保有 {len(semi)}銘柄 ({span})", "/disclosure", "決算・開示で見通しを書く"
        ), f"{len(semi)}銘柄", [f"{code_s} {name or code_s}" for _, code_s, name in semi]))
    watch = sorted(near.get("3監", []))
    if watch:
        items.append(_with_popup(_item(
            f"監視の決算: {KESSAN_NEAR_DAYS_WATCH}日以内に {len(watch)}銘柄", "/disclosure", "決算・開示で見る"
        ), f"{len(watch)}銘柄", [f"{code_s} {name or code_s}" for _, code_s, name in watch]))
    return items


# (項目名, 検知関数, 共有の材料を使うか)。表示順もこの順。
# 検知関数は1行 (dict) か複数行 (list) か None を返す。
_DETECTORS: List = [
    ("出口ライン", _exit_items, True),
    ("MA回復", _recovery_items, True),
    ("決算予定", _kessan_items, True),
    ("ブレイク", _breakout_items, True),
    ("ステージ", _stage_item, True),
    ("残高CSV", _balance_csv_item, False),
    ("約定CSV", _fill_csv_item, False),
    ("四季報", _shikiho_item, False),
    ("感情スコア", _emotion_item, False),
    ("F&G の準備", _fng_fear_item, False),
    ("評価台帳", _rating_items, True),
    ("保有の点検", _portfolio_review_item, True),
    ("月次の振り返り", _trade_review_item, False),
]


def build_action_queue(today: Optional[date] = None) -> List[Dict[str, Any]]:
    """トップページに出す項目を返す。各要素は {"text", "url", "link_label"}。

    1項目の検知が失敗しても他は出す。失敗した項目は「判定できませんでした」の行にする
    (黙って消すと「手入れ不要」と見分けがつかないため)。

    決算の行のリンク先 (決算・開示ページの get_market_kessan_data) が
    get_price_day (17時境界) で基準日を決めているため、ここも揃える。
    単純な date.today() だと17時前はカレンダー側と1日ずれる。
    """
    today = today or get_price_day(datetime.today())
    mat = _Material()
    items = []
    for name, detect, uses_material in _DETECTORS:
        try:
            found = detect(today, mat) if uses_material else detect(today)
        except Exception as e:  # noqa: BLE001 - トップページを 500 にしない
            log_warning("action_queue: 判定に失敗", name, repr(e))
            found = _item(f"{name}の状態を判定できませんでした", "", "")
        if found:
            items.extend(found if isinstance(found, list) else [found])
    return items
