"""週足チャートを LLM に読ませ、ミネルヴィニのステージを一次判定 (デフォルト正本) として残す (issue #580)。

LLM の最新の読み取りを表示・色付け・ソートの基準にし、人は違和感があるときだけ上書き・
ベース番号を補足する (memo.stage 自体は自動書き換えしない)。
保有 (1保) と評価台帳の現役銘柄 (非 Archive) を、新しい週足が確定したら 1 回読む
(日次バッチから毎日呼び、読んだ週は飛ばす)。

- チャートは週足キャッシュから自前で描く。銘柄コード・銘柄名・人のラベル・前回判定は渡さない
- `claude -p` (Sonnet、Read のみ) を、チャートだけを置いた一時フォルダで起動する。
  リポジトリを cwd にしないのは、CLAUDE.md を読ませず、他のファイルを開かせないため

使い方:
    python stage_llm.py run              # 保有・台帳現役のうち、まだ読んでいない週の銘柄を読む
    python stage_llm.py run 6134 2681    # 指定銘柄を読む (同じ週でも読み直す)
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ks_util import log_debug, log_error, log_print, log_warning

import portfolio_shelve as ps

MODEL = "claude-sonnet-5-5"
# 1枚は実測で約6秒。混んでいるときの余裕を見る
CLAUDE_TIMEOUT_SEC = 120
PARALLEL = 4
# ma40 と、その4週前 (price.calc_trend_template と同じ) を描けるだけの週数
MIN_WEEKS = 44
CHART_FILE = "chart.png"

# 実測 (36件、計画書) で使った文面。境目の見方は本人から聞き取った傾向で、規則ではない。
# 「迷ったら遷移に逃げない」を足すと遷移を使わなくなり外れが増えたので入れない
PROMPT = """このフォルダの chart.png は、ある銘柄の週足チャート画像です。Read で開き、ミネルヴィニのステージ分析で、右端 (現在) のステージを判定してください。

チャートの見方: 上段は週足ローソク足 (赤=陽線、青=陰線) と 10・30・40週移動平均線。下段は出来高。終値は左端を100とした指数、縦軸は対数。

次の9つから1つだけ選んでください:
1S / 2S / 3S / 4S / 1Sor3S / 1S~2S / 2S~3S / 3S~4S / 4S~1S
(A~B は A から B へ移行中。1Sor3S は横ばいで、底固めか天井圏か決めきれない場合)

境目の見方の参考 (この投資家の傾向。絶対の規則ではない):
- 4S は、30・40週線が下を向くのを待たない。高値から戻りを挟まず一直線に落ちて移動平均線をまとめて割っていれば、線がまだ上向きでも 4S とする。
- ただし、下落しても直近の安値からの下げ幅がまだ小さいなら 4S にせず 3S とする。
- 上昇のあとの横ばいでも、もみ合いの期間が長ければ天井圏 (3S) ではなく新しいベース (1S) とみる。

根拠を2〜3行で述べ、最終行に `STAGE: <値>` の形で答えてください。他のファイルは開かないでください。"""

_STAGE_LINE_RE = re.compile(r"^\s*`?STAGE:\s*`?\s*([0-9A-Za-z~]+)`?\s*$", re.MULTILINE)
_STAGE_NUM_RE = re.compile(r"[1-4]S")


# ===========================================
# 判定・解決 (画面・アクション行・点検が使う)

# ステージ一覧のソート順 (強い順、空は末尾)
_STAGE_SORT_ORDER = {
    "2S": 0,
    "1S~2S": 1,
    "1S": 2,
    "2S~3S": 3,
    "1Sor3S": 4,
    "3S": 5,
    "3S~4S": 6,
    "4S~1S": 7,
    "4S": 8,
}
_STAGE_BASE_STRIP_RE = re.compile(r"\([^)]*\)")


def stage_numbers(stage: str) -> Set[str]:
    """ステージ文字列に含まれるステージ番号の集合。"1Sor3S" は {1S, 3S}、"2S(3B)~3S" は {2S, 3S}。"""
    return set(_STAGE_NUM_RE.findall(stage or ""))


def stage_sort_key(stage: str) -> Tuple[int, str]:
    """一覧ソート用のキー (2S を先頭、空を末尾)。ベース番号は外して比較する。"""
    raw = (stage or "").strip()
    if not raw:
        return (99, "")
    stripped = _STAGE_BASE_STRIP_RE.sub("", raw)
    return (_STAGE_SORT_ORDER.get(stripped, 50), raw)


def is_caution_for_buy(stage: str) -> bool:
    """買い前のブレーキ対象 (3S/4S 側で 2S を含まず、1Sor3S の横ばいでもない) か。"""
    raw = (stage or "").strip()
    if not raw or raw == "1Sor3S":
        return False
    nums = stage_numbers(raw)
    return bool(nums & {"3S", "4S"}) and "2S" not in nums


def override_anchor(llm: Optional[Dict[str, Any]]) -> str:
    """上書き保存時点の LLM 判定を '<stage>@<week>' 形式の基準値にする。"""
    st = ((llm or {}).get("stage") or "").strip()
    if not st:
        return ""
    wk = ((llm or {}).get("week") or "").strip()
    return f"{st}@{wk}" if wk else st


def resolve_stage(memo: Optional[Dict[str, Any]], llm: Optional[Dict[str, Any]],
                  entries: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """表示・色付け・ソートに使う有効ステージを決める (LLM 主軸＋人の例外上書き)。

    - LLM 未取得の銘柄 (週足44週未満・対象外) は memo.stage をフォールバック表示する。
    - 人が明示的にステージを保存したとき、その時点の LLM 判定を stage_override_llm
      ('<stage>@<week>') に残す。上書き時点の週以降の履歴で一度でも別ステージへ動いていれば
      失効とし、その後に元のステージへ戻っても復活させない。
    - ベース番号のみを付けた場合 (LLM とステージ番号集合が同じ) は source="llm" とし、
      異議上書きとは区別する。
    """
    memo = memo or {}
    human = (memo.get("stage") or "").strip()
    anchor = (memo.get("stage_override_llm") or "").strip()
    llm_stage = ((llm or {}).get("stage") or "").strip()
    llm_week = ((llm or {}).get("week") or "").strip()
    llm_rationale = ((llm or {}).get("rationale") or "").strip()

    base = {
        "llm_stage": llm_stage,
        "llm_week": llm_week,
        "llm_rationale": llm_rationale,
        "override_expired": False,
    }
    if not llm_stage:
        return {**base, "stage": human, "source": "human" if human else ""}

    if human and anchor:
        anchor_stage, anchor_week = (anchor.split("@", 1) if "@" in anchor else (anchor, ""))
        anchor_nums = stage_numbers(anchor_stage)
        if entries and anchor_week:
            since = [e for e in _dedup_weekly(entries) if e["week"] >= anchor_week]
            unchanged = bool(since) and all(stage_numbers(e["stage"]) == anchor_nums for e in since)
        else:
            unchanged = anchor_nums == stage_numbers(llm_stage)
        if unchanged:
            src = "llm" if stage_numbers(human) == stage_numbers(llm_stage) else "override"
            return {**base, "stage": human, "source": src}
        return {**base, "stage": llm_stage, "source": "llm", "override_expired": True}

    return {**base, "stage": llm_stage, "source": "llm"}


def _dedup_weekly(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """stage_llm の履歴を week 昇順に並べ、同じ週の再実行は最新の 1 件に畳む。"""
    by_week: Dict[str, Dict[str, Any]] = {}
    for e in entries or []:
        w = (e.get("week") or "").strip()
        if w and (e.get("stage") or "").strip():
            by_week[w] = e
    return [by_week[w] for w in sorted(by_week)]


def format_history(entries: List[Dict[str, Any]], limit: int = 4) -> str:
    """直近 limit 週のステージ推移を '11/9 2S → 11/16 2S~3S' 形式で返す。"""
    weekly = _dedup_weekly(entries)[-limit:]
    parts = []
    for e in weekly:
        w = e["week"]
        md = f"{int(w[5:7])}/{int(w[8:10])}" if len(w) == 10 else w
        parts.append(f"{md} {e['stage']}")
    return " → ".join(parts)


def build_stage_info(memo: Optional[Dict[str, Any]],
                     entries: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    """画面表示・買いダイアログ用のステージ情報を組み立てる (issue #580)。"""
    hist = list(entries or [])
    weekly = _dedup_weekly(hist)
    latest = weekly[-1] if weekly else (hist[-1] if hist else None)
    resolved = resolve_stage(memo, latest, entries=hist)
    week = resolved["llm_week"]
    week_md = f"{int(week[5:7])}/{int(week[8:10])}" if len(week) == 10 else ""
    run_date = ((latest or {}).get("run_date") or "").strip()
    run_date_md = f"{int(run_date[5:7])}/{int(run_date[8:10])}" if len(run_date) == 10 else ""
    manual_update_md = ((memo or {}).get("last_research_update") or "").strip()
    if resolved["source"] == "llm" and run_date_md:
        update_md = run_date_md
        update_source = "llm"
        update_tooltip = (f"LLM 判定日 ({week_md}週)" if week_md else "LLM 判定日")
        if manual_update_md:
            update_tooltip += f" / 人の最終更新: {manual_update_md}"
    else:
        update_md = manual_update_md
        update_source = "manual"
        update_tooltip = "クリックで編集 (M/D 形式)"
    history = format_history(hist, limit=4)
    caution = is_caution_for_buy(resolved["stage"])

    lines = []
    if resolved["source"] == "override":
        head = f"人上書き (LLM {resolved['llm_stage']}" + (f" / {week_md}週" if week_md else "") + ")"
        lines.append(head)
    elif resolved["source"] == "llm":
        head = f"LLM {resolved['llm_stage']}" + (f" ({week_md}週)" if week_md else "")
        if resolved["override_expired"]:
            head += " ※人の上書きは LLM 変化により解除"
        lines.append(head)
    elif resolved["source"] == "human":
        lines.append("手入力 (LLM 未取得)")
    if history:
        lines.append(f"推移: {history}")
    if resolved["llm_rationale"]:
        lines.append(resolved["llm_rationale"])

    return {
        **resolved,
        "week_md": week_md,
        "llm_run_date": run_date,
        "update_md": update_md,
        "update_source": update_source,
        "update_tooltip": update_tooltip,
        "history": history,
        "caution_for_buy": caution,
        "tooltip": "\n".join(lines),
    }


def detect_stage_shift(entries: List[Dict[str, Any]], status: str) -> Optional[Dict[str, Any]]:
    """単発の揺れを省き、2 週連続で確定したステージ変化だけを検知する。

    直近 3 週 (prev2, prev1, curr) を比べ、prev2 から (prev1, curr) の 2 週連続で
    新しい側へ移った週だけ返す (翌週には prev2 も新しい側になるため自動で二重通知を防ぐ)。

    - 保有 (1保) の悪化: prev2 に 2S を含み、prev1・curr が 2 週連続で 3S/4S 側 (is_caution_for_buy)
    - 非保有の好転: prev2 が 1S~2S/2S ではなく、prev1・curr が 2 週連続で 1S~2S または 2S
    """
    weekly = _dedup_weekly(entries)
    if len(weekly) < 3:
        return None
    prev2, prev1, curr = weekly[-3], weekly[-2], weekly[-1]
    # 欠測・対象外期間で複数週抜けた履歴は連続判定にしない (GW/年末年始の 1 週休場 = 14 日まで許容)
    try:
        d0 = date.fromisoformat(prev2["week"])
        d1 = date.fromisoformat(prev1["week"])
        d2 = date.fromisoformat(curr["week"])
    except ValueError:
        return None
    if (d1 - d0).days > 14 or (d2 - d1).days > 14:
        return None
    s0, s1, s2 = prev2["stage"], prev1["stage"], curr["stage"]

    if status == "1保":
        if "2S" in stage_numbers(s0) and is_caution_for_buy(s1) and is_caution_for_buy(s2):
            return {
                "kind": "deteriorated",
                "from_stage": s0,
                "to_stage": s2,
                "week": curr["week"],
                "run_date": curr.get("run_date") or "",
            }
    else:
        strong = ("1S~2S", "2S")
        if s0 not in strong and s1 in strong and s2 in strong:
            return {
                "kind": "improved",
                "from_stage": s0,
                "to_stage": s2,
                "week": curr["week"],
                "run_date": curr.get("run_date") or "",
            }
    return None


def parse_stage(result_text: str) -> Optional[Dict[str, str]]:
    """モデルの本文から、最後の `STAGE: <値>` と、それより前の根拠を取り出す。

    値が select の選択肢 (STAGE_OPTIONS) に無ければ None。
    """
    matches = list(_STAGE_LINE_RE.finditer(result_text or ""))
    if not matches:
        return None
    m = matches[-1]
    stage = m.group(1)
    if stage not in ps.STAGE_OPTIONS:
        return None
    return {"stage": stage, "rationale": result_text[:m.start()].strip()}


# ===========================================
# チャート

def _weekly_rows(code_s: str) -> List[tuple]:
    """週足キャッシュ (新しい週が先頭、確定週のみ)。無ければ空。"""
    import price  # WebApp は判定関数だけを使うので、yfinance を読み込ませない
    _, rows = price._load_yfinance_cache(price.YFINANCE_WEEKLY_CACHE_FNAME % code_s)
    return [tuple(r) for r in rows or []]


def _latest_week(rows: List[tuple]) -> Optional[str]:
    import price
    d = price._parse_weekly_cache_date(rows[0][0]) if rows else None
    return d.isoformat() if d else None


def render_chart(rows: List[tuple], path: str) -> None:
    """週足チャートを描く。実測と同じ描き方に固定する (変えると読み方も変わりうる)。"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    def num(x):
        return float(str(x).replace(",", ""))

    rows = rows[::-1]  # 古い順
    o, h, l, c, v = ([num(r[i]) for r in rows] for i in (1, 2, 3, 4, 7))
    k = 100 / c[0]
    o, h, l, c = ([a * k for a in s] for s in (o, h, l, c))
    n = len(c)

    def ma(w):
        return [sum(c[j - w + 1:j + 1]) / w if j >= w - 1 else None for j in range(n)]

    fig, (a1, a2) = plt.subplots(2, 1, figsize=(10, 6), dpi=90, sharex=True,
                                 gridspec_kw={"height_ratios": [3, 1], "hspace": 0.03})
    for j in range(n):
        col = "#d33" if c[j] >= o[j] else "#27c"
        a1.plot([j, j], [l[j], h[j]], color=col, lw=0.8)
        a1.add_patch(plt.Rectangle((j - 0.35, min(o[j], c[j])), 0.7, abs(c[j] - o[j]) or 0.01, color=col))
        a2.bar(j, v[j], color=col, width=0.7)
    for w, col in ((10, "#e90"), (30, "#090"), (40, "#909")):
        a1.plot(range(n), ma(w), color=col, lw=1.3, label="MA%d" % w)
    a1.set_yscale("log")
    a1.legend(loc="upper left", fontsize=8)
    a1.grid(alpha=0.3, which="both")
    a1.set_title("weekly, close indexed to 100 at left edge (log)", fontsize=10)
    a2.grid(alpha=0.3)
    a2.set_xlabel("weeks")
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


# ===========================================
# claude -p

def _run_claude(workdir: str) -> Optional[str]:
    """claude -p を workdir で起動し、モデルの本文 (result) を返す。失敗は None。"""
    cmd = ["claude", "-p", PROMPT, "--model", MODEL, "--allowed-tools", "Read",
           "--output-format", "json"]
    # claude CLI は ~/.local/bin にあるが、launchd の PATH には含めていないことがある
    env = {**os.environ, "PATH": f"{Path.home() / '.local/bin'}:{os.environ.get('PATH', '')}"}
    try:
        result = subprocess.run(cmd, cwd=workdir, env=env, timeout=CLAUDE_TIMEOUT_SEC,
                                check=False, capture_output=True, text=True)
    except subprocess.TimeoutExpired:
        log_warning(f"[stage-llm] claude -p タイムアウト ({CLAUDE_TIMEOUT_SEC}s)")
        return None
    except FileNotFoundError:
        log_warning("[stage-llm] claude CLI が見つかりません")
        return None
    if result.returncode != 0:
        log_warning(f"[stage-llm] claude -p 異常終了: rc={result.returncode} "
                    f"stderr={(result.stderr or '')[-300:]!r} stdout={(result.stdout or '')[-300:]!r}")
        return None
    try:
        return str(json.loads(result.stdout).get("result", ""))
    except (ValueError, TypeError, AttributeError):
        log_warning(f"[stage-llm] claude -p の出力が JSON として読めない: {(result.stdout or '')[-300:]!r}")
        return None


def read_stage(code_s: str, rows: List[tuple]) -> Optional[Dict[str, str]]:
    """1銘柄のチャートを描いて読ませる。失敗は None (1銘柄の失敗で残りを止めない)。"""
    with tempfile.TemporaryDirectory(prefix="stage_llm_") as workdir:
        try:
            render_chart(rows, os.path.join(workdir, CHART_FILE))
        except Exception as e:  # 週足の欠損値・終値0・描画の失敗など
            log_warning(f"[stage-llm] {code_s}: チャートを描けない: {e!r}")
            return None
        text = _run_claude(workdir)
    if text is None:
        return None
    parsed = parse_stage(text)
    if parsed is None:
        log_warning(f"[stage-llm] {code_s}: STAGE 行が読めない: {text[-200:]!r}")
    return parsed


# ===========================================
# 実行

def select_targets(records: List[Dict[str, Any]], latest: Dict[str, Dict[str, Any]],
                   force: bool = False) -> List[Dict[str, Any]]:
    """読む銘柄と、その週足を選ぶ。

    週足が MIN_WEEKS に満たない銘柄は読まない。force でなければ、保存済みの最新の
    week が週足の先頭と同じ銘柄も読まない (同じ日に2回走っても読み直さない)。
    """
    targets = []
    for r in records:
        code_s = r["code_s"]
        rows = _weekly_rows(code_s)
        if len(rows) < MIN_WEEKS:
            log_debug(f"[stage-llm] {code_s}: 週足 {len(rows)} 週で不足、読まない")
            continue
        week = _latest_week(rows)
        if week is None:
            continue
        if not force and (latest.get(code_s) or {}).get("week") == week:
            continue
        targets.append({"record": r, "rows": rows, "week": week})
    return targets


def collect_target_records() -> List[Dict[str, Any]]:
    """自動読み取りの対象 (1保 ∪ 評価台帳の現役銘柄) を集める (issue #580)。

    評価台帳は Archive 以外の全件 (現行は Active+Watch、#639 後は Active)。
    portfolio_shelve に未登録の台帳銘柄も週足があれば読めるよう最小レコードで補う。
    """
    import stock_ratings  # 遅延 import (WebApp 起動時の不要な読み込みを避ける)

    by_code: Dict[str, Dict[str, Any]] = {}
    for rec in ps.list_records("1保"):
        by_code[rec["code_s"]] = rec
    all_pf = {r["code_s"]: r for r in ps.list_records()}
    for rt in stock_ratings.list_ratings(None):
        code_s = rt.get("code_s")
        if code_s and code_s not in by_code:
            by_code[code_s] = all_pf.get(code_s) or {"code_s": code_s, "memo": {}}
    return [by_code[c] for c in sorted(by_code)]


def run(codes: Optional[List[str]] = None) -> Tuple[int, int]:
    """対象を読み、結果を追記する。(読めた件数, 対象件数) を返す。"""
    latest = ps.latest_stage_llm_map()
    if codes:
        records = [ps.get_record(c) or {"code_s": ps.normalize_code_s(c), "memo": {}} for c in codes]
    else:
        records = collect_target_records()
    targets = select_targets(records, latest, force=bool(codes))
    log_print(f"[stage-llm] 対象 {len(targets)} 件 (候補 {len(records)} 件)")
    if not targets:
        return 0, 0

    def work(t):
        return t, read_stage(t["record"]["code_s"], t["rows"])

    ok = 0
    run_date = datetime.now().date().isoformat()
    with ThreadPoolExecutor(max_workers=PARALLEL) as ex:
        for t, parsed in ex.map(work, targets):
            if parsed is None:
                continue
            code_s = t["record"]["code_s"]
            ps.append_stage_llm(code_s, {
                "week": t["week"],
                "run_date": run_date,
                "stage": parsed["stage"],
                "rationale": parsed["rationale"],
                "model": MODEL,
                "human_stage": (t["record"].get("memo") or {}).get("stage") or "",
            })
            ok += 1
            log_debug(f"[stage-llm] {code_s}: {parsed['stage']}")
    log_print(f"[stage-llm] 完了: 読めた {ok} 件 / 失敗 {len(targets) - ok} 件")
    return ok, len(targets)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run", help="週足チャートを LLM に読ませる")
    p_run.add_argument("codes", nargs="*", help="銘柄コード (省略時は保有・台帳現役のうち未読の週)")
    args = parser.parse_args()
    if args.cmd == "run":
        ok, total = run(args.codes or None)
        # 1銘柄の失敗は止めないが、全件失敗 (claude CLI が無い・ログイン切れなど) はバッチの失敗として出す
        if total and ok == 0:
            log_error(f"[stage-llm] 全 {total} 件が失敗した")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
