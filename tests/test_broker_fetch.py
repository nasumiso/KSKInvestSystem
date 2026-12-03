"""証券会社 CSV の自動取得 (issue #636) のうち、ブラウザを使わない部分のテスト。"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import broker_fetch  # noqa: E402


def test_同名のファイルがあれば番号を付けて上書きしない(tmp_path):
    (tmp_path / "stockorder(JP)_20261203.csv").write_text("a")
    (tmp_path / "stockorder(JP)_20261203 (1).csv").write_text("b")

    path = broker_fetch.unique_path(str(tmp_path), "stockorder(JP)_20261203.csv")

    assert os.path.basename(path) == "stockorder(JP)_20261203 (2).csv"
