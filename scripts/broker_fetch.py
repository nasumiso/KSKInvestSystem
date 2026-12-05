#!/usr/bin/env python3
"""楽天 (指定時は SBI も) の保有・建玉・取引履歴・注文照会の CSV を Playwright で落とす (issue #636)。

MBA で動く。運用機の WebApp の「楽天CSV取込」が SSH 越しに起動し、終わったら
クイック一括取込 (#635) に進む。手順は /broker-csv スキル (Claude in Chrome) と同じで、
画面が変わって壊れた日はそちらを手で回してしのぐ。

線引き:
- ログイン (パスキーの Touch ID、または ID・パスワード・2段階認証) は人が MBA の画面で行う。認証情報は扱わない。
  ブラウザ (MBA の Google Chrome) は毎回まっさらなプロファイルで開き、cookie も残さない
- 押すのは下の手順に書いた一覧・タブ・表示・CSV 保存だけ。注文・訂正・取消・振替・設定の画面には入らない

結果は標準出力に JSON の1行で出す:
    {"ok": bool, "files": [保存したファイル名], "failed_step": str|null, "error": str|null}
全部落とせたときは、その行を出した後も楽天のタブを信用建玉一覧に戻して開いたままにし、人が閉じるまで
(上限 HOLD_SEC) 待つ。人はそこの「返済」から逆指値を入れる (/broker-csv スキルの最後と同じ、issue #640)。

    python broker_fetch.py [--sbi]          # MBA で直接
    fetch_on_mba(sbi)                       # WebApp から (KS_QUICK_IMPORT_REMOTE の機械で起動)
"""

import argparse
import json
import os
import subprocess
import sys
import threading
from typing import Any, Callable, Dict, List, Optional

DOWNLOADS_DIR = os.path.expanduser("~/Downloads")
# ログインを待つ時間 (秒)。2段階認証を含めて人が入れる時間
LOGIN_TIMEOUT_SEC = 180
# 画面遷移・ダウンロードを待つ時間 (ミリ秒)
STEP_TIMEOUT_MS = 30_000
# MBA 上で起動する場所 (ホームからの相対)。開発用の ~/dev/shintakane はブランチが変わるので、
# main 専用の worktree を使う。Python は開発用チェックアウトの .venv を借りる (worktree には .venv が無い)
REMOTE_REPO = "dev/shintakane-fetch"
REMOTE_PYTHON = "~/dev/shintakane/.venv/bin/python"

RAKUTEN_TOP = "https://www.rakuten-sec.co.jp/"
RAKUTEN_HOME_URL = "**member.rakuten-sec.co.jp/app/home.do**"
SBI_TOP = "https://site3.sbisec.co.jp/ETGate/"


class BrokerFetchError(Exception):
    """MBA で取得スクリプトを起動できなかった・結果を読めなかった。"""


def unique_path(directory: str, filename: str) -> str:
    """directory に filename を置くパス。同名があれば " (1)" などを付けて上書きしない。"""
    base, ext = os.path.splitext(filename)
    path, n = os.path.join(directory, filename), 1
    while os.path.exists(path):
        path = os.path.join(directory, f"{base} ({n}){ext}")
        n += 1
    return path


class _Fetcher:
    def __init__(self, page, downloads_dir: str):
        self.page = page
        self.downloads_dir = downloads_dir
        self.files: List[str] = []
        self.step = ""
        self.margin_url: Optional[str] = None

    def save(self, click) -> None:
        """click() で始まるダウンロードを受けて Downloads に保存する。"""
        with self.page.expect_download(timeout=STEP_TIMEOUT_MS) as info:
            click()
        download = info.value
        path = unique_path(self.downloads_dir, download.suggested_filename)
        download.save_as(path)
        self.files.append(os.path.basename(path))

    def link(self, name: str):
        return self.page.get_by_role("link", name=name, exact=True).first

    def rakuten(self) -> None:
        """楽天: 保有商品一覧 (すべて)・信用建玉一覧・取引履歴 (1ヶ月)・注文照会 (注文種類すべて)。

        楽天はセッションを URL (BV_SessionID) で持つので、URL を直打ちせず画面のリンクで進む。
        """
        page = self.page
        self.step = "楽天: ログイン待ち"
        page.goto(RAKUTEN_TOP)
        page.wait_for_url(RAKUTEN_HOME_URL, timeout=LOGIN_TIMEOUT_SEC * 1000)

        # CSV・表示のボタンはどれも文字の無い画像なので、押したときに呼ぶ関数 (onclick) で探す (2026-12-04 に実画面で確認)
        self.step = "楽天: 保有商品一覧"
        self.link("保有商品一覧").click()
        self.link("すべて").click()
        # 評価額などを表示のあとに裏で読み込む。終わる前に押すと警告が出てダウンロードが始まらない
        page.wait_for_function(
            "() => typeof asyncExecFlg1 !== 'undefined' && !(asyncExecFlg1 || asyncExecFlg2 || asyncExecFlg3"
            " || asyncExecFlg4 || asyncFailFlg1 || asyncFailFlg2 || asyncFailFlg3 || asyncBeforeInitFlg)")
        self.save(lambda: page.locator("a[onclick*='csvOutput']").first.click())

        self.step = "楽天: 信用建玉一覧"
        self.link("信用建玉一覧").click()
        # 最後にここへ戻るため控える。注文照会の画面には「口座管理」のメニューが無いので、
        # 同じログインの間だけ有効な URL (BV_SessionID 入り) で戻る
        self.margin_url = page.url
        self.save(lambda: page.get_by_text("CSV保存", exact=True).first.click())

        # 建玉の画面から取引履歴へ直接進む (注文照会の画面には「口座管理」のリンクが無いので、この順にする)
        self.step = "楽天: 取引履歴"
        self.link("取引履歴").click()
        page.select_option("select[name=termCd]", "1M")
        page.locator("input[type=image][src*='btn_display']").first.click()
        page.wait_for_load_state()
        self.save(lambda: page.locator("input[onclick*='linkCsvDownload']").first.click())

        self.step = "楽天: 注文照会"
        self.link("国内株式").click()
        self.link("現物‐注文照会").click()
        # 注文種類の初期値は「現物のみ」。信用の逆指値も出すため「すべて」にして表示し直す
        page.select_option("select[name=orderClass]", "A")
        page.locator("input[onclick*='clickSearch']").first.click()
        page.wait_for_load_state()
        self.save(lambda: page.locator("a[onclick*='csvDownLoad']").first.click())

    def sbi(self) -> None:
        """SBI: 保有証券・信用建玉・取引履歴 (期間は初期値)。

        口座管理のタブは1枚の画像に重ねたクリック領域 (area) なので、その行き先を開く。
        CSV のリンクはどの画面も行き先に _ActionID=csv を含む (2026-12-04 に実画面で確認)。
        注文照会・注文履歴には CSV が無い。
        """
        page = self.page
        csv_link = "a[href*='_ActionID=csv']"
        self.step = "SBI: ログイン待ち"
        page.goto(SBI_TOP)
        logout = page.locator("a:has-text('ログアウト'), img[alt='ログアウト']").first
        logout.wait_for(timeout=LOGIN_TIMEOUT_SEC * 1000)

        self.step = "SBI: 保有証券"
        # ホームの「口座管理」は名前の無いアイコンのリンクなので、行き先で探す
        page.locator("a[href*='WPLETacR001Control']:visible").first.click()
        page.wait_for_load_state()
        page.goto(page.locator("area[alt='保有証券']").first.evaluate("a => a.href"))
        self.save(lambda: page.locator(csv_link).first.click())

        self.step = "SBI: 信用建玉"
        page.goto(page.locator("area[alt='信用建玉']").first.evaluate("a => a.href"))
        self.save(lambda: page.locator(csv_link).first.click())

        self.step = "SBI: 取引履歴"
        self.link("取引履歴").click()
        page.get_by_role("button", name="照会").first.click()
        page.wait_for_load_state()
        self.save(lambda: page.locator(csv_link).first.click())


# 取得のあと、楽天の信用建玉一覧を開いたまま待つ上限 (秒)。その間に人が「返済」から逆指値を入れる (issue #640)
HOLD_SEC = 30 * 60

# --debug のとき、止まった後にブラウザを開いたまま待つ時間 (秒) と、外からつなぐポート (MBA の中だけ)
DEBUG_HOLD_SEC = 15 * 60
DEBUG_PORT = 9222


def _hold_on_margin_list(page, margin_url: Optional[str]) -> None:
    """楽天のタブを信用建玉一覧に戻し、人がタブかブラウザを閉じるまで (上限 HOLD_SEC) 開いておく。

    /broker-csv スキルの最後と同じ導線 (issue #640)。戻れなくても取得の結果は変わらないので、例外は握る。
    """
    try:
        page.bring_to_front()
        if margin_url:
            page.goto(margin_url)
        page.wait_for_event("close", timeout=HOLD_SEC * 1000)
    except Exception:  # noqa: BLE001 - 閉じられた・時間切れ・戻れなかった、のどれでもブラウザを閉じて終える
        pass


def fetch(sbi: bool, downloads_dir: str = DOWNLOADS_DIR, debug: bool = False,
          report: Optional[Callable[[Dict[str, Any]], None]] = None) -> Dict[str, Any]:
    """画面ありのブラウザを開き、ログインを待って CSV を落とす。途中で失敗しても落とせた分は残す。

    report を渡すと、全部落とせたときに結果を report に渡してから、楽天の信用建玉一覧を開いたまま待つ
    (WebApp はこの結果で取り込みに進み、人はその間に逆指値を入れる)。

    debug: セレクタを直すとき用。Chrome のデバッグ用ポートを開け、止まったらブラウザを閉じずに
    DEBUG_HOLD_SEC 待つ (その間に connect_over_cdp でつないでページの作りを調べる。ログインし直さずに済む)。
    """
    import time

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        # 付属の Chromium ではなく MBA の Google Chrome を使う。付属のものは Mac のパスキー (Touch ID) を
        # 使えず、楽天のパスキーでのログインが通らないため。プロファイルはまっさらのまま (cookie も残さない)
        args = [f"--remote-debugging-port={DEBUG_PORT}"] if debug else []
        browser = p.chromium.launch(channel="chrome", headless=False, args=args)
        context = browser.new_context(accept_downloads=True)
        context.set_default_timeout(STEP_TIMEOUT_MS)
        rakuten_page = context.new_page()
        fetcher = _Fetcher(rakuten_page, downloads_dir)
        try:
            fetcher.rakuten()
            if sbi:
                fetcher.page = context.new_page()
                fetcher.sbi()
            result = {"ok": True, "files": fetcher.files, "failed_step": None, "error": None}
            if report:
                report(result)
                _hold_on_margin_list(rakuten_page, fetcher.margin_url)
            return result
        except Exception as e:  # noqa: BLE001 - どの段で止まったかを返し、落とせた分は取り込ませる
            result = {"ok": False, "files": fetcher.files, "failed_step": fetcher.step,
                      "error": str(e).splitlines()[0][:200] if str(e) else type(e).__name__}
            if debug:
                sys.stderr.write(json.dumps(result, ensure_ascii=False) + "\n")
                sys.stderr.write(f"--debug: ブラウザを {DEBUG_HOLD_SEC // 60} 分開いたままにします "
                                 f"(http://127.0.0.1:{DEBUG_PORT} でつなげます)\n")
                sys.stderr.flush()
                time.sleep(DEBUG_HOLD_SEC)
            return result
        finally:
            try:
                browser.close()
            except Exception:  # noqa: BLE001 - 人がブラウザごと閉じた後
                pass


def fetch_on_mba(sbi: bool) -> Dict[str, Any]:
    """WebApp から呼ぶ。KS_QUICK_IMPORT_REMOTE の機械 (MBA) で fetch を起動し、結果を返す。

    未設定なら WebApp が動く機械で起動する (開発機)。ログインを待つので、返るまで数分かかる。
    結果の JSON 行が来た時点で返し、ブラウザを開いたまま待つ取得スクリプトの終了は待たない。
    """
    script_args = ["broker_fetch.py"] + (["--sbi"] if sbi else [])
    timeout = (LOGIN_TIMEOUT_SEC + 120) * (2 if sbi else 1)
    remote = os.environ.get("KS_QUICK_IMPORT_REMOTE")
    if remote:
        host = remote.split(":", 1)[0]
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host,
               f"cd {REMOTE_REPO}/scripts && {REMOTE_PYTHON} " + " ".join(script_args)]
    else:
        cmd = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), script_args[0])] \
            + script_args[1:]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    timed_out = threading.Event()

    def kill():
        timed_out.set()
        proc.kill()

    timer = threading.Timer(timeout, kill)
    timer.start()
    seen: List[str] = []
    try:
        # 結果の JSON 行が来たら返す。取得が済んだ後もブラウザは信用建玉一覧を開いたまま残る (人が閉じるまで)
        for line in proc.stdout:
            if line.startswith("{"):
                threading.Thread(target=_drain, args=(proc,), daemon=True).start()
                return json.loads(line)
            seen.append(line)
        proc.wait()
    finally:
        timer.cancel()
    if timed_out.is_set():
        raise BrokerFetchError(f"{timeout} 秒で終わりませんでした")
    raise BrokerFetchError(("".join(seen) or f"終了コード {proc.returncode}").strip()[-200:])


def _drain(proc: subprocess.Popen) -> None:
    """結果を返した後の残りの出力を読み捨て、終了を待って回収する (ゾンビを残さない)。"""
    for _ in proc.stdout:
        pass
    proc.wait()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="証券会社の CSV を Playwright で落とす (issue #636)")
    parser.add_argument("--sbi", action="store_true", help="SBI も取る (楽天の後)")
    parser.add_argument("--debug", action="store_true",
                        help="セレクタを直すとき用。止まったらブラウザを開いたまま待ち、外からつなげるようにする")
    args = parser.parse_args(argv)
    reported = []

    def report(result: Dict[str, Any]) -> None:
        # WebApp が { で始まる行を JSON として読む。ログ (ks_util) は使わず、この1行だけを出す
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        reported.append(True)

    result = fetch(args.sbi, debug=args.debug, report=report)
    if not reported:
        report(result)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
