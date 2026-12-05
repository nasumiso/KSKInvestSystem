"""証券会社 CSV の自動取得 (issue #636) のうち、ブラウザを使わない部分のテスト。"""

import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import broker_fetch  # noqa: E402


def test_同名のファイルがあれば番号を付けて上書きしない(tmp_path):
    (tmp_path / "stockorder(JP)_20261203.csv").write_text("a")
    (tmp_path / "stockorder(JP)_20261203 (1).csv").write_text("b")

    path = broker_fetch.unique_path(str(tmp_path), "stockorder(JP)_20261203.csv")

    assert os.path.basename(path) == "stockorder(JP)_20261203 (2).csv"


def test_結果の行が来たら返し_ブラウザを開いたまま待つ取得の終了は待たない(monkeypatch):
    # 結果を出した後、人が信用建玉一覧を閉じるまで待ち続ける取得スクリプトの代わり
    line = json.dumps({"ok": True, "files": ["a.csv"]})
    child = [sys.executable, "-c", f"import time; print({line!r}, flush=True); time.sleep(30)"]
    real_popen = subprocess.Popen
    monkeypatch.delenv("KS_QUICK_IMPORT_REMOTE", raising=False)
    monkeypatch.setattr(broker_fetch.subprocess, "Popen", lambda cmd, **kw: real_popen(child, **kw))

    started = time.monotonic()
    result = broker_fetch.fetch_on_mba(sbi=False)

    assert result == {"ok": True, "files": ["a.csv"]}
    assert time.monotonic() - started < 10
