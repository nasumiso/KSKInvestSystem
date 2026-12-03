#!/usr/bin/env python3
"""楽天 (指定時は SBI も) の保有・建玉・取引履歴・注文照会の CSV を Playwright で落とす (issue #636)。

MBA で動く。運用機の WebApp の「楽天CSV取込」が SSH 越しに起動し、終わったら
クイック一括取込 (#635) に進む。手順は /broker-csv スキル (Claude in Chrome) と同じで、
画面が変わって壊れた日はそちらを手で回してしのぐ。

線引き:
- ログイン (ID・パスワード・2段階認証) は人が MBA の画面で行う。認証情報は扱わない。
  ブラウザは毎回まっさらなプロファイルで開き、cookie も残さない
- 押すのは下の手順に書いた一覧・タブ・表示・CSV 保存だけ。注文・訂正・取消・振替・設定の画面には入らない

結果は標準出力の最後の行に JSON で出す:
    {"ok": bool, "files": [保存したファイル名], "failed_step": str|null, "error": str|null}

    python broker_fetch.py [--sbi]          # MBA で直接
    fetch_on_mba(sbi)                       # WebApp から (KS_QUICK_IMPORT_REMOTE の機械で起動)
"""

import argparse
import json
import os
import subprocess
import sys
from typing import Any, Dict, List

DOWNLOADS_DIR = os.path.expanduser("~/Downloads")
# ログインを待つ時間 (秒)。2段階認証を含めて人が入れる時間
LOGIN_TIMEOUT_SEC = 180
# 画面遷移・ダウンロードを待つ時間 (ミリ秒)
STEP_TIMEOUT_MS = 30_000
# MBA 上のリポジトリの場所 (ホームからの相対)。Downloads と同じく運用前提で固定する
REMOTE_REPO = "dev/shintakane"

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

        self.step = "楽天: 保有商品一覧"
        self.link("保有商品一覧").click()
        self.link("すべて").click()
        self.save(lambda: page.get_by_text("CSVで保存", exact=True).first.click())

        self.step = "楽天: 信用建玉一覧"
        self.link("信用建玉一覧").click()
        self.save(lambda: page.get_by_text("CSV保存", exact=True).first.click())

        self.step = "楽天: 取引履歴"
        self.link("口座管理").click()
        self.link("取引履歴").click()
        page.select_option("select[name=termCd]", "1M")
        self.save(lambda: page.get_by_text("CSV形式で保存", exact=True).first.click())

        self.step = "楽天: 注文照会"
        self.link("国内株式").click()
        self.link("現物‐注文照会").click()
        # 注文種類の初期値は「現物のみ」。信用の逆指値も出すため「すべて」にして表示し直す
        page.select_option("select[name=orderClass]", "A")
        page.get_by_role("button", name="表示する").first.click()
        page.wait_for_load_state()
        self.save(lambda: page.get_by_text("CSVで保存", exact=True).first.click())

    def sbi(self) -> None:
        """SBI: 保有証券・信用建玉・取引履歴 (期間は初期値の1ヶ月)。口座管理のタブは画像なので alt で探す。"""
        page = self.page
        self.step = "SBI: ログイン待ち"
        page.goto(SBI_TOP)
        logout = page.locator("a:has-text('ログアウト'), img[alt='ログアウト']").first
        logout.wait_for(timeout=LOGIN_TIMEOUT_SEC * 1000)

        self.step = "SBI: 保有証券"
        page.locator("a:has-text('口座管理'), img[alt='口座管理']").first.click()
        page.locator("img[alt='保有証券']").first.click()
        self.save(lambda: page.get_by_text("CSVダウンロード").first.click())

        self.step = "SBI: 信用建玉"
        page.locator("img[alt='信用建玉']").first.click()
        self.save(lambda: page.get_by_text("CSVダウンロード").first.click())

        self.step = "SBI: 取引履歴"
        self.link("取引履歴").click()
        page.get_by_role("button", name="照会").first.click()
        page.wait_for_load_state()
        self.save(lambda: page.get_by_text("CSVダウンロード").first.click())


def fetch(sbi: bool, downloads_dir: str = DOWNLOADS_DIR) -> Dict[str, Any]:
    """画面ありのブラウザを開き、ログインを待って CSV を落とす。途中で失敗しても落とせた分は残す。"""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(accept_downloads=True)
        context.set_default_timeout(STEP_TIMEOUT_MS)
        fetcher = _Fetcher(context.new_page(), downloads_dir)
        try:
            fetcher.rakuten()
            if sbi:
                fetcher.page = context.new_page()
                fetcher.sbi()
            return {"ok": True, "files": fetcher.files, "failed_step": None, "error": None}
        except Exception as e:  # noqa: BLE001 - どの段で止まったかを返し、落とせた分は取り込ませる
            return {"ok": False, "files": fetcher.files, "failed_step": fetcher.step,
                    "error": str(e).splitlines()[0][:200] if str(e) else type(e).__name__}
        finally:
            browser.close()


def fetch_on_mba(sbi: bool) -> Dict[str, Any]:
    """WebApp から呼ぶ。KS_QUICK_IMPORT_REMOTE の機械 (MBA) で fetch を起動し、結果を返す。

    未設定なら WebApp が動く機械で起動する (開発機)。ログインを待つので、終わるまで数分かかる。
    """
    script_args = ["broker_fetch.py"] + (["--sbi"] if sbi else [])
    timeout = (LOGIN_TIMEOUT_SEC + 120) * (2 if sbi else 1)
    remote = os.environ.get("KS_QUICK_IMPORT_REMOTE")
    if remote:
        host = remote.split(":", 1)[0]
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host,
               f"cd {REMOTE_REPO}/scripts && ../.venv/bin/python " + " ".join(script_args)]
    else:
        cmd = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), script_args[0])] \
            + script_args[1:]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise BrokerFetchError(f"{timeout} 秒で終わりませんでした") from e
    lines = [ln for ln in (proc.stdout or "").splitlines() if ln.startswith("{")]
    if not lines:
        raise BrokerFetchError((proc.stderr or proc.stdout or f"終了コード {proc.returncode}").strip()[-200:])
    return json.loads(lines[-1])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="証券会社の CSV を Playwright で落とす (issue #636)")
    parser.add_argument("--sbi", action="store_true", help="SBI も取る (楽天の後)")
    args = parser.parse_args(argv)
    result = fetch(args.sbi)
    # WebApp が最後の行を JSON として読む。ログ (ks_util) は使わず、この1行だけを出す
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
