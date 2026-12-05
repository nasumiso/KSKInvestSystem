"""webapp ルートの統合テスト (Flaskテストクライアント使用)"""

import io
import json
import os
import subprocess

import pytest

import research_shelve as rs
from webapp import create_app


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "test_research_shelve")


@pytest.fixture
def app(db_path, tmp_path, monkeypatch):
    """テスト用Flaskアプリ (DBパス差し替え済み)"""
    monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
    monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
    # トップページの Spreadsheet ポータルは CSV の mtime を表示に使う。
    # CI には実データが無いため、テスト用 DATA_DIR にダミー CSV を置く。
    portal_data_dir = tmp_path / "data"
    for rel in (
        "shintakane_result_data/shintakane_result.csv",
        "code_rank_data/code_rank.csv",
    ):
        path = portal_data_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("dummy\n")
    monkeypatch.setattr("webapp.routes.search.DATA_DIR", str(portal_data_dir))
    # トップページの「今日のアクション」は portfolio_shelve を読む。この fixture は
    # portfolio 側を差し替えていないので、実データを読まないよう既定で空にする。
    monkeypatch.setattr("webapp.routes.search.build_action_queue", lambda: [])

    # テストデータ投入
    rec = rs.create_research_record(
        "3496", "アズーム",
        overall_rating="A",
        memo="テストメモ",
        overview="駐車場サブリース",
        shikiho_comments=["最高益"],
        kessan_comments=[
            # 昇順で保存 (本番 _sort_kessan_comments は ASC)
            {
                "kessanbi": "2024/02/14", "quarter": 2, "pre_expectation": "△",
                "pre_outlook": "", "post_price_change": "",
                "post_comment": "[S] S高 期待上振れ",  # post_price_change 空パターン
            },
            {
                "kessanbi": "2024/05/14", "quarter": 4, "pre_expectation": "◎",
                "pre_outlook": "通期上振れ期待",
                "post_price_change": "-3.1",
                "post_comment": "[E] -3.1% ガイダンス弱気で売られる",
            },
            {
                "kessanbi": "2024/08/14", "quarter": 1, "pre_expectation": "○",
                "pre_outlook": "順調に推移見込み",
                "post_price_change": "+5.2",
                "post_comment": "[B] +5.2% 好決算で反応良好",
            },
        ],
    )
    rs.upsert_research_record(rec, db_path=db_path)
    snap = rs.create_snapshot("26.4", ir_quant="[A]28%", ir_comment="好調", data_source="auto")
    rs.upsert_snapshot("3496", snap, db_path=db_path)

    # kessan_comments 空の銘柄 (空状態テスト用)
    rec_empty = rs.create_research_record(
        "1234", "空テスト",
        overall_rating="B",
    )
    rs.upsert_research_record(rec_empty, db_path=db_path)

    app = create_app()
    app.config["TESTING"] = True
    return app


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.mark.parametrize("dir_name, expect_banner", [
    ("shintakane_data_dev", True),
    ("shintakane_data", False),
])
def test_dev_banner(client, tmp_path, monkeypatch, dir_name, expect_banner):
    """開発用コピーのときだけ全画面に DEV 帯を出す (issue #453)"""
    import ks_util
    monkeypatch.setattr(ks_util, "DATA_DIR", str(tmp_path / dir_name))
    html = client.get("/").get_data(as_text=True)
    assert ('class="dev-banner"' in html) is expect_banner


class TestSearchRoute:
    """GET / のテスト"""

    def test_index_returns_200(self, client):
        resp = client.get("/")
        assert resp.status_code == 200

    def test_index_no_query_hides_records_and_shows_portal(self, client, monkeypatch):
        """issue #98: クエリなしトップでは銘柄一覧を出さず Spreadsheet ポータルを表示"""
        # 「最終更新」はローカル CSV の mtime 依存 (search._portal_spreadsheets) のため
        # CI 環境 (CSV 無し) では updated_at が "—" になり表示されない。ポータル表示
        # 自体の検証が目的なので updated_at を固定値にモックして環境非依存にする。
        import webapp.routes.search as search_route
        monkeypatch.setattr(
            search_route,
            "_portal_spreadsheets",
            lambda: [
                {"title": "Shintakane Result", "url": "https://example.com/r", "updated_at": "2026-05-29 12:00"},
                {"title": "Code Rank", "url": "https://example.com/c", "updated_at": "2026-05-29 12:00"},
            ],
        )
        resp = client.get("/")
        html = resp.data.decode()
        # 銘柄一覧テーブルは描画されない
        assert "アズーム" not in html
        assert '<table' not in html
        # Spreadsheet ポータルカードが存在する
        assert 'id="portal-spreadsheets"' in html
        assert "Shintakane Result" in html
        assert "Code Rank" in html
        assert "最終更新" in html

    @pytest.mark.parametrize("url, items, expected, not_expected", [
        ("/", [{"text": "残高CSVが古い: 楽天 (10/1 時点、11日前)", "url": "/portfolio", "link_label": "保有銘柄で取り込む"}],
         ['残高CSVが古い: 楽天 (10/1 時点、11日前) → <a href="/portfolio">保有銘柄で取り込む</a>'],
         ["今日の検討事項はありません"]),
        ("/", [], ["今日のアクション", "今日の検討事項はありません"], []),
        ("/?q=3496x", [{"text": "残高CSVが古い", "url": "/portfolio", "link_label": "取り込む"}],
         [], ["今日のアクション", "残高CSVが古い"]),
    ])
    def test_index_action_queue(self, client, monkeypatch, url, items, expected, not_expected):
        """issue #372: クエリなしトップにだけ手入れ項目を出し、0件なら不要と明示する"""
        monkeypatch.setattr("webapp.routes.search.build_action_queue", lambda: items)
        html = client.get(url).data.decode()
        for text in expected:
            assert text in html
        for text in not_expected:
            assert text not in html

    def test_index_action_queue_stock_links(self, client, monkeypatch):
        from webapp.action_queue import _stock_item

        item = _stock_item(
            "ブレイク点灯: 保有 ",
            [("3496", "アズーム", " (ブ+)"), ("215A", "同名&銘柄", " (週ブ)"),
             ("216A", "同名&銘柄", " (ブ)"), ("217A", "集約銘柄", " (ブ)")],
            "/portfolio/charts", "チャート一覧で見る",
        )
        monkeypatch.setattr("webapp.routes.search.build_action_queue", lambda: [item])

        html = client.get("/").data.decode()
        assert '保有 <a href="/stock/3496">アズーム</a> (ブ+)・' in html
        assert '<a href="/stock/215A">同名&amp;銘柄</a> (週ブ)・' in html
        assert '<a href="/stock/216A">同名&amp;銘柄</a> (ブ) <span' in html
        assert 'title="217A 集約銘柄"' in html
        assert '他1銘柄</span> → <a href="/portfolio/charts">チャート一覧で見る</a>' in html

    @pytest.mark.parametrize("md, url, expected, not_expected", [
        ("## 更新ルール\n\n## 1. 損切りはセット\n本文\n## 7. 弱いものから切れ *(2026-10 新設)*\n## 卒業・移管した教訓\n",
         "/", ['<li value="1"', "損切りはセット", "弱いものから切れ</li>", "全文 (実例・状態)"],
         ["新設", "更新ルール", "卒業・移管"]),
        (None, "/", [], ['id="lessons"']),
        ("## 1. 損切りはセット\n", "/?q=3496x", [], ['id="lessons"']),
    ])
    def test_index_lessons(self, client, tmp_path, monkeypatch, md, url, expected, not_expected):
        """issue #590: クエリなしトップに教訓Top10 の見出しだけを出し、md が無ければ節ごと出さない"""
        path = tmp_path / "教訓Top10.md"
        if md is not None:
            path.write_text(md, encoding="utf-8")
        monkeypatch.setattr("webapp.lessons.LESSONS_PATH", path)
        html = client.get(url).data.decode()
        for text in expected:
            assert text in html
        for text in not_expected:
            assert text not in html

    @pytest.mark.parametrize("items, expected_shown", [
        ([{"text": "出口ライン: 1234 テスト", "url": "/portfolio", "link_label": "手仕舞い", "scene": "防"}], True),
        ([{"text": "残高CSVが古い", "url": "/portfolio", "link_label": "取り込む"}], False),
    ])
    def test_index_exit_lessons(self, client, tmp_path, monkeypatch, items, expected_shown):
        """issue #591: 「防」の行があるときだけ、出す場面=防 の教訓を今日のアクションに添える"""
        path = tmp_path / "教訓Top10.md"
        path.write_text("## 1. 損切りはセット\n- **出す場面**: 買い\n## 6. 前提が変わったら即撤退\n- **出す場面**: 売り・防\n",
                        encoding="utf-8")
        monkeypatch.setattr("webapp.lessons.LESSONS_PATH", path)
        monkeypatch.setattr("webapp.routes.search.build_action_queue", lambda: items)
        html = client.get("/").data.decode()
        assert ('教訓 #6 前提が変わったら即撤退</p>' in html) is expected_shown
        assert "教訓 #1" not in html

    def test_index_with_keyword_shows_records(self, client):
        """issue #244: 検索クエリ付き (keyword) では従来通り一覧を表示"""
        resp = client.get("/?keyword=アズーム")
        html = resp.data.decode()
        assert resp.status_code == 200
        assert "3496" in html
        assert "アズーム" in html

    def test_index_filter_by_rating(self, client):
        resp = client.get("/?rating=A")
        html = resp.data.decode()
        assert "アズーム" in html

        resp = client.get("/?rating=S")
        html = resp.data.decode()
        assert "アズーム" not in html
        assert "0 件" in html

    def test_index_filter_by_code(self, client):
        # 1件のみヒットする場合は詳細ページへリダイレクト
        resp = client.get("/?code_s=3496")
        assert resp.status_code == 302
        assert "/stock/3496" in resp.headers["Location"]

        resp = client.get("/?code_s=9999")
        assert "アズーム" not in resp.data.decode()

    def test_index_single_hit_redirects_to_detail(self, client):
        """汎用検索 q で1件のみヒットしたら詳細ページへ直接ジャンプ"""
        resp = client.get("/?q=3496")
        assert resp.status_code == 302
        assert "/stock/3496" in resp.headers["Location"]

        resp = client.get("/?q=アズーム")
        assert resp.status_code == 302
        assert "/stock/3496" in resp.headers["Location"]

    def test_index_multiple_hits_shows_list(self, client):
        """複数ヒットする検索は一覧ページのまま"""
        resp = client.get("/?q=テスト")  # "アズーム" の "テストメモ" と "空テスト" 両方にヒット
        assert resp.status_code == 200

    @pytest.mark.parametrize("query, location, count", [
        ("q=テスト&code_s=1234", "/stock/1234", None),          # コード欄で1件に絞れる
        ("q=テスト&code_s=0000", None, "0 件"),                  # 以前は q だけが効いて2件のままだった
        ("q=テスト&keyword=アズーム", "/stock/3496", None),      # キーワード欄で絞れる
        ("q=テスト&keyword=存在しない語", None, "0 件"),
        ("q=9999&code_s=3496", None, "0 件"),                    # 絞った結果の0件に追加フォームは出さない
        ("q=テスト アズーム", "/stock/3496", None),              # 空白区切りは AND
        ("q=テスト\u3000空", "/stock/1234", None),               # 全角空白でも区切れる
        ("q=349 テスト", "/stock/3496", None),                   # コードの一部と語の組み合わせ
        ("q=テスト 存在しない語", None, "0 件"),
    ])
    def test_index_q_combines_with_other_filters(self, client, query, location, count):
        """検索語は空白区切りで AND。旧 URL の code_s / keyword も AND で効く (issue #439 U1)"""
        resp = client.get("/?" + query)
        if location:
            assert resp.status_code == 302
            assert location in resp.headers["Location"]
            return
        html = resp.data.decode()
        assert count in html
        assert 'name="add_code_s"' not in html
        assert 'name="q"' in html and 'type="hidden" name="q"' not in html

    def test_index_no_hit_with_code_q_shows_add_button(self, client):
        """issue #216: ?q=未登録コード 0件時は追加フォームを表示"""
        resp = client.get("/?q=9999")
        assert resp.status_code == 200
        html = resp.data.decode()
        assert "該当する銘柄がありません" in html
        assert 'name="add_code_s"' in html
        assert 'value="9999"' in html

    def test_index_no_hit_with_keyword_q_hides_add_button(self, client):
        """issue #216: 銘柄名検索でヒット0件でも追加フォームは出さない"""
        resp = client.get("/?q=存在しない銘柄名")
        assert resp.status_code == 200
        html = resp.data.decode()
        assert "該当する銘柄がありません" in html
        assert 'name="add_code_s"' not in html

    def test_index_no_hit_with_invalid_code_hides_add_button(self, client):
        """issue #216: 5桁などコード形式でない場合は追加フォーム非表示"""
        resp = client.get("/?q=99999")
        assert resp.status_code == 200
        html = resp.data.decode()
        assert "該当する銘柄がありません" in html
        assert 'name="add_code_s"' not in html

    def test_index_no_hit_with_3digit_plus_letter_shows_add_button(self, client):
        """issue #216: 215A 形式 (3桁+大文字) も追加対象"""
        resp = client.get("/?q=215A")
        assert resp.status_code == 200
        html = resp.data.decode()
        assert 'value="215A"' in html


class TestStockAddRoute:
    """POST /stock/add のテスト"""

    def test_add_valid_code_redirects_to_detail(self, client, monkeypatch):
        """issue #216: 検索0件ページからの追加 → 詳細ページへリダイレクト"""
        # add_stock は stocks_shelve 参照するためスタブ化
        monkeypatch.setattr(
            "webapp.routes.search.add_stock",
            lambda code: code.upper(),
        )
        resp = client.post("/stock/add", data={"add_code_s": "9999"})
        assert resp.status_code == 302
        assert "/stock/9999" in resp.headers["Location"]

    def test_add_invalid_code_redirects_to_index(self, client, monkeypatch):
        """不正コードは flash + index へ"""
        def _raise(code):
            raise ValueError("invalid code")
        monkeypatch.setattr("webapp.routes.search.add_stock", _raise)
        resp = client.post("/stock/add", data={"add_code_s": "bad"})
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/")


class TestDetailRoute:
    """GET /stock/<code_s> のテスト"""

    @pytest.mark.parametrize("failure", ["oserror", "slow"])
    def test_detail_survives_unreadable_ir_docs(self, client, monkeypatch, failure):
        """Drive 上の ir_docs が読めない・読むのに時間がかかっても、詳細画面は返す。"""
        import threading
        from webapp.routes import detail

        release = threading.Event()

        def fake_read(code_s):
            if failure == "oserror":
                raise OSError(11, "Resource deadlock avoided")
            release.wait(5)  # dataless ファイルのダウンロード待ちを模す

        monkeypatch.setattr(detail, "_read_ir_docs", fake_read)
        monkeypatch.setattr(detail, "_IR_DOCS_TIMEOUT_SEC", 0.2)
        try:
            resp = client.get("/stock/3496")
        finally:
            release.set()
        assert resp.status_code == 200
        assert "IR資料 (読込不可)" in resp.get_data(as_text=True)

    def test_detail_returns_200(self, client):
        resp = client.get("/stock/3496")
        assert resp.status_code == 200

    def test_detail_weekly_chart_section(self, client):
        """評価台帳の後に週足の節を置き、共通の JS で週足を読み込む (issue #624)"""
        html = client.get("/stock/3496").data.decode()
        assert html.index('id="rating-section"') < html.index('id="weekly-chart-section"')
        assert "weekly_chart.js" in html and 'WeeklyChart.load(' in html

    def test_detail_shows_record_info(self, client):
        resp = client.get("/stock/3496")
        html = resp.data.decode()
        assert "アズーム" in html
        assert "3496" in html
        assert "テストメモ" in html

    @pytest.mark.parametrize("case", ["registered", "unregistered", "unreadable"])
    def test_detail_rating_section(self, client, monkeypatch, case):
        """台帳の節: 登録済みは点数・適正株価・欠・履歴の前→後・決算後の未更新、未登録は1行、読めなくても 200 (#572)。"""
        import gyoseki
        import stock_ratings

        if case != "unregistered":
            fields = {
                "name": "アズーム", "fund": 35, "mispricing": 11, "fair_price": 6450,
                "confidence": "A", "status": "Active", "thesis": "駐車場の転貸が伸びる",
                "risks": "採用", "checkpoints": "4Q 受注",
            }
            stock_ratings.update_rating("3496", fields, "初期登録", "test")
            stock_ratings.update_rating("3496", {"fund": 33, "fair_price": 6000}, "決算反映", "chatgpt")
        if case == "unreadable":
            monkeypatch.setattr(stock_ratings, "get_rating", lambda code_s: 1 / 0)
        # 最新の決算発表日が台帳の更新日 (今日) より前なので「未更新」は出ない。未来の日は数えない
        monkeypatch.setattr(gyoseki, "load_kessan_dates",
                            lambda code_s: {"kessan": ["2000-01-01", "2999-01-01"], "shusei": []})

        resp = client.get("/stock/3496")
        html = resp.get_data(as_text=True)
        assert resp.status_code == 200
        assert 'id="rating-section"' in html
        if case == "registered":
            assert "評価台帳 (AI の評価)" in html
            assert "駐車場の転貸が伸びる" in html
            assert "6,000円" in html
            assert "ファンダ 35→33 / 適正株価 6,450円→6,000円" in html
            assert "欠" in html  # テスト用 DB には基準日のテーマ順位が無いので、システムの2軸が欠ける
            assert "の後は未更新" not in html
        else:
            assert {"unregistered": "未登録", "unreadable": "読めませんでした"}[case] in html

    def test_detail_embeds_lesson_scenes(self, client, tmp_path, monkeypatch):
        """issue #591: 保有ステータスのダイアログ用に、場面ごとの教訓を JSON で埋め込む"""
        path = tmp_path / "教訓Top10.md"
        path.write_text("## 3. 自分で調べろ *(2026-10 新設)*\n- **状態**: 意志頼み\n- **出す場面**: 買い・売り\n",
                        encoding="utf-8")
        monkeypatch.setattr("webapp.lessons.LESSONS_PATH", path)
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(client.get("/stock/3496").get_data(as_text=True), "html.parser")
        assert json.loads(soup.select_one("#lesson-scenes").string) == {
            "買い": [["3", "自分で調べろ"]], "売り": [["3", "自分で調べろ"]]}

    def test_detail_reading_order(self, client):
        """読む順: 台帳 → 調査材料 → 手動メモ → 業績の履歴。履歴は初回は閉 (#572 / U7)。"""
        from bs4 import BeautifulSoup

        html = client.get("/stock/3496").get_data(as_text=True)
        soup = BeautifulSoup(html, "html.parser")
        for link in soup.select_one(".detail-toc").select("a"):
            assert soup.select_one(link["href"]) is not None
        order = [html.index(f'id="{s}"') for s in (
            "rating-section", "memo-section", "performance-history-section", "shikiho-section")]
        assert order == sorted(order)
        assert not soup.find(id="performance-history-section").has_attr("open")
        # 移動しても保存フォームの所属は変わらない
        assert soup.find(id="rating-badge-select")["form"] == "memo-form"
        assert soup.select_one('textarea[name="memo"]').find_parent("form")["id"] == "memo-form"

    def test_detail_shows_shikiho_gyoseki_editor(self, client):
        html = client.get("/stock/3496").data.decode()
        assert 'id="gyoseki-raw"' in html
        assert 'id="btn-save-gyoseki"' in html
        assert "/stock/3496/shikiho_gyoseki" in html

    def test_detail_collapses_shikiho_comments_after_four(self, client, db_path):
        record = rs.get_research_record("3496", db_path=db_path)
        record["shikiho_comments"] = [
            {"period": f"26.{9 - i * 3}", "comment": f"コメント{i + 1}"}
            for i in range(5)
        ]
        rs.upsert_research_record(record, db_path=db_path)

        html = client.get("/stock/3496").data.decode()
        assert html.count('class="shikiho-entry"') == 5
        assert 'class="shikiho-more"' in html
        assert "過去の四季報コメント (1件)" in html
        assert html.index('id="btn-add-shikiho"') < html.index('id="shikiho-edit-area"')

    def test_detail_404_for_unknown(self, client):
        resp = client.get("/stock/9999")
        assert resp.status_code == 404


class TestDetailSentiment:
    """issue #501: stock ページの掲示板の感情分析 (表示・起動・実行状況)"""

    @pytest.fixture
    def result_dir(self, tmp_path, monkeypatch):
        import run_sentiment
        monkeypatch.setattr(run_sentiment, "RESULT_DIR", tmp_path)
        return tmp_path

    def test_保存済みの結果と見出しを表示する(self, client, result_dir):
        html = client.get("/stock/3496").data.decode()
        assert "(未実行)" in html and "分析する" in html

        (result_dir / "3496.md").write_text(
            "## 掲示板の感情分析: アズーム (3496)  投稿 42件 (10/1 〜 10/9)\n\n"
            "### 掲示板の温度\n+1 (やや強気) 相当\n\n### 要約\n- 引用<script>alert(1)</script>\n",
            encoding="utf-8",
        )
        html = client.get("/stock/3496").data.decode()
        assert "+1 (やや強気)" in html and "投稿42件" in html and "再分析" in html
        assert "<script>alert(1)</script>" not in html  # 引用した投稿の本文は無害化される

    def test_起動は1つだけで状況を返す(self, client, result_dir, monkeypatch):
        from webapp.routes import detail
        spawned = []
        monkeypatch.setattr(detail.subprocess, "Popen", lambda cmd, **k: spawned.append(cmd))
        monkeypatch.setattr(detail, "_PROJECT_ROOT", result_dir)  # logs/ を実ディレクトリに作らない

        assert client.post("/stock/bad!/sentiment/run").status_code == 404
        assert client.post("/stock/9999/sentiment/run").status_code == 404  # 未登録の銘柄
        assert spawned == []
        assert client.post("/stock/3496/sentiment/run").status_code == 202
        assert client.post("/stock/3496/sentiment/run").status_code == 409  # 実行中は起動しない
        assert len(spawned) == 1 and spawned[0][-2:] == ["3496", "--web-trigger"]
        assert client.get("/stock/3496/sentiment/status").get_json() == {"running": True, "executed_at": None}
        assert "実行中..." in client.get("/stock/3496").data.decode()


class TestDetailStockNamePrev:
    """issue #183: stock_name_prev の併記表示"""

    def test_detail_displays_stock_name_prev(self, client, db_path):
        """stock_name_prev が入っていれば「銘柄名 (エイリアス)」併記される"""
        # 既存テストデータの 3496 にエイリアスを入れる
        rs.sync_stock_name("3496", "アズームニューネーム", db_path=db_path)
        resp = client.get("/stock/3496")
        html = resp.data.decode()
        assert "アズームニューネーム" in html
        assert "(アズーム)" in html

    def test_detail_no_paren_when_stock_name_prev_none(self, client, db_path):
        """stock_name_prev が None ならエイリアス併記なし (デフォルト状態)"""
        resp = client.get("/stock/3496")
        html = resp.data.decode()
        assert "アズーム" in html
        # stock_name_prev 由来の編集 span (class 属性に stock-name-prev-edit) は出ない
        # (CSS 定義の `.stock-name-prev-edit { ... }` には引っかからないよう class 属性形で見る)
        assert 'class="stock-name-prev-edit"' not in html
        assert 'class="stock-name-prev-add"' in html


class TestStockNamePrevRoute:
    """issue #236: stock_name_prev の手動編集 + エイリアス検索"""

    def test_save_and_search_alias(self, client, db_path):
        """POST で旧名/エイリアスを保存 → 検索でヒット → 単一ヒット時は detail へリダイレクト"""
        resp = client.post(
            "/stock/3496/stock_name_prev",
            data={"stock_name_prev": "テストエイリアス"},
        )
        assert resp.status_code == 204
        # research_shelve に反映確認
        rec = rs.get_research_record("3496", db_path=db_path)
        assert rec["stock_name_prev"] == "テストエイリアス"
        # 検索でヒット → 単一ヒットなので /stock/3496 へリダイレクト
        resp_search = client.get("/?q=テストエイリアス")
        assert resp_search.status_code == 302
        assert "/stock/3496" in resp_search.headers["Location"]

    def test_clear_prev_with_empty_string(self, client, db_path):
        """空文字保存で stock_name_prev を None にリセット"""
        client.post("/stock/3496/stock_name_prev", data={"stock_name_prev": "tmp"})
        rec = rs.get_research_record("3496", db_path=db_path)
        assert rec["stock_name_prev"] == "tmp"
        # 空文字で再保存 → None
        resp = client.post("/stock/3496/stock_name_prev", data={"stock_name_prev": ""})
        assert resp.status_code == 204
        rec = rs.get_research_record("3496", db_path=db_path)
        assert rec["stock_name_prev"] is None


class TestDetailPortfolioModal:
    """issue #195: 詳細ページにポートフォリオステータス変更モーダルを描画する。

    portfolio_shelve を tmp_path に差し替えた fixture で、登録済/未登録両ケースを検証。
    本テストは module 内の app fixture を共有しつつ、必要な portfolio_shelve も差し替える。
    """

    @pytest.fixture
    def portfolio_app(self, db_path, tmp_path, monkeypatch):
        import portfolio_shelve as ps
        portfolio_db = str(tmp_path / "test_portfolio_shelve")
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)

        # research_shelve: 3496 (登録済 1保 用) と 1234 (未登録 = portfolio に入れない) を登録
        rec_3496 = rs.create_research_record("3496", "アズーム", overall_rating="A")
        rs.upsert_research_record(rec_3496, db_path=db_path)
        rec_1234 = rs.create_research_record("1234", "テスト未登録", overall_rating="B")
        rs.upsert_research_record(rec_1234, db_path=db_path)

        # portfolio_shelve: 3496 を 1保 として登録
        ps.add_to_watch("3496", reason="テスト用", db_path=portfolio_db)
        ps.transition_status("3496", "1保", reason="テスト用 1保 へ", db_path=portfolio_db)

        app = create_app()
        app.config["TESTING"] = True
        return app

    @pytest.fixture
    def portfolio_client(self, portfolio_app):
        return portfolio_app.test_client()

    def test_registered_stock_renders_modal_form(self, portfolio_client):
        """登録済銘柄: モーダル DOM (transition POST フォーム + return_to=detail hidden) が出る"""
        resp = portfolio_client.get("/stock/3496")
        html = resp.data.decode()
        assert 'id="portfolio-modal"' in html
        assert 'action="/portfolio/3496/transition"' in html
        assert 'name="return_to" value="detail"' in html

    def test_registered_stock_has_transition_options(self, portfolio_client):
        """登録済銘柄 (1保): _allowed_transitions_from('1保') の遷移先 (2準) が select に含まれる"""
        resp = portfolio_client.get("/stock/3496")
        html = resp.data.decode()
        # 1保 からは 2準 (売却) への遷移が許可されている
        assert 'value="2準"' in html

    def test_registered_badge_is_clickable_button(self, portfolio_client):
        """登録済バッジは button 要素になっている (onclick=openPortfolioModal)"""
        resp = portfolio_client.get("/stock/3496")
        html = resp.data.decode()
        assert "portfolio-badge-button" in html
        assert "openPortfolioModal()" in html

    def test_hold_status_no_exclude_button(self, portfolio_client):
        """issue #221: 1保 銘柄の詳細では「ユニバース除外」ボタンが出ない"""
        resp = portfolio_client.get("/stock/3496")  # 1保
        html = resp.data.decode()
        # JS 関数定義 / CSS クラス定義 / confirm() メッセージは常に含まれるので、
        # ボタンの onclick="excludeFromUniverse(...)" 呼び出しが無いことで判定
        assert 'onclick="excludeFromUniverse' not in html

    def test_semi_status_shows_exclude_button(self, db_path, tmp_path, monkeypatch):
        """issue #221: 2準 銘柄の詳細では「ユニバース除外」ボタンが出る"""
        import portfolio_shelve as ps
        portfolio_db = str(tmp_path / "test_portfolio_shelve")
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)

        rec = rs.create_research_record("3496", "アズーム", overall_rating="A")
        rs.upsert_research_record(rec, db_path=db_path)
        # 3監 → 2準 に遷移させる
        ps.add_to_watch("3496", reason="テスト", db_path=portfolio_db)
        ps.transition_status("3496", "2準", db_path=portfolio_db)

        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        resp = client.get("/stock/3496")
        html = resp.data.decode()
        assert "excludeFromUniverse('3496')" in html
        assert "ユニバースから除外" in html

    def test_watch_status_shows_exclude_button(self, db_path, tmp_path, monkeypatch):
        """issue #221: 3監 銘柄の詳細では「ユニバース除外」ボタンが出る"""
        import portfolio_shelve as ps
        portfolio_db = str(tmp_path / "test_portfolio_shelve")
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)

        rec = rs.create_research_record("3496", "アズーム", overall_rating="A")
        rs.upsert_research_record(rec, db_path=db_path)
        ps.add_to_watch("3496", reason="テスト", db_path=portfolio_db)  # 3監 のまま

        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        resp = client.get("/stock/3496")
        html = resp.data.decode()
        assert "excludeFromUniverse('3496')" in html

    def test_excluded_record_treated_as_unregistered(self, db_path, tmp_path, monkeypatch):
        """除外済み (excluded=True) は未登録扱い: バッジ/transition モーダルは出さず、
        「+ 監視に追加」ボタン + /portfolio/add モーダルを出す (codex P2)。

        理由: transition_status() は excluded フラグを下げないため、
        除外済み銘柄に対して遷移を実行しても portfolio 一覧 / txt 同期から
        除外されたまま = ユーザーは「変更したつもり」になる事故を防ぐ。
        復活は /portfolio/add の add_to_watch() 復活パスに任せる。
        """
        import portfolio_shelve as ps
        portfolio_db = str(tmp_path / "test_portfolio_shelve")
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)

        rec = rs.create_research_record("9999", "除外テスト", overall_rating="C")
        rs.upsert_research_record(rec, db_path=db_path)

        # 9999 を 3監 として追加 → ユニバース除外する
        ps.add_to_watch("9999", reason="テスト用", db_path=portfolio_db)
        ps.exclude_from_universe("9999", reason="テスト用 除外", db_path=portfolio_db)

        app = create_app()
        app.config["TESTING"] = True
        client = app.test_client()
        resp = client.get("/stock/9999")
        html = resp.data.decode()

        # 除外済み = 未登録扱い: transition モーダルは出ず、add (復活) モーダルが出る。
        # 既登録/未登録のバッジ button 自体は両方とも <button class="portfolio-badge..."> で
        # 描画されるため、画面表示の差分は portfolio-badge-add (「+」アイコン) の有無 と
        # transition vs add フォームの action URL で判定する。
        assert 'action="/portfolio/9999/transition"' not in html
        assert "portfolio-badge-add" in html
        assert 'action="/portfolio/add"' in html


class TestDetailKessanHistory:
    """GET /stock/<code_s> の決算コメント履歴セクションのテスト (issue #131)"""

    def test_section_rendered(self, client):
        """セクション見出し・件数・テーブルクラスが HTML に出現"""
        html = client.get("/stock/3496").data.decode()
        assert "決算コメント履歴" in html
        assert "(3件)" in html
        assert "kessan-history-table" in html

    def test_descending_order(self, client):
        """kessanbi 降順 (新しい順) で表示される"""
        html = client.get("/stock/3496").data.decode()
        idx_latest = html.index("2024/08/14")
        idx_middle = html.index("2024/05/14")
        idx_oldest = html.index("2024/02/14")
        assert idx_latest < idx_middle < idx_oldest

    def test_expectation_badges(self, client):
        """各 pre_expectation に対応する CSS クラスが出力される"""
        html = client.get("/stock/3496").data.decode()
        assert "exp-◎" in html
        assert "exp-○" in html
        assert "exp-△" in html

    def test_price_change_rate_class_positive(self, client):
        """+5.2% 行に rate-pos クラスが付く"""
        html = client.get("/stock/3496").data.decode()
        assert "rate-pos" in html
        assert "+5.2%" in html

    def test_price_change_rate_class_negative(self, client):
        """-3.1% 行に rate-neg クラスが付く"""
        html = client.get("/stock/3496").data.decode()
        assert "rate-neg" in html
        assert "-3.1%" in html

    def test_empty_post_price_change_shows_dash(self, client):
        """post_price_change 空のエントリでも post_comment 先頭の [S] S高 文字列は残る"""
        html = client.get("/stock/3496").data.decode()
        assert "S高" in html  # post_comment に保持されている

    def test_outlook_ellipsis_with_title_attr(self, client):
        """見通し列に title 属性 (ホバー全文) が付与される"""
        html = client.get("/stock/3496").data.decode()
        # pre_outlook が title 属性として含まれる
        assert 'title="通期上振れ期待"' in html
        assert 'title="順調に推移見込み"' in html

    def test_empty_state_message(self, client):
        """kessan_comments=[] の銘柄では「決算コメントなし」メッセージ"""
        html = client.get("/stock/1234").data.decode()
        assert "決算コメント履歴" in html  # セクションは表示
        assert "(0件)" in html
        assert "決算コメントなし" in html


class TestMemoPostRoutes:
    """POST /stock/<code_s>/memo のテスト"""

    def test_memo_post_redirects(self, client):
        resp = client.post("/stock/3496/memo", data={
            "overall_rating": "S",
            "institutional_comment": "",
            "memo": "新メモ",
            "openwork": "",
            "cramer": "",
        })
        assert resp.status_code == 302
        assert "/stock/3496" in resp.headers["Location"]

    def test_memo_post_persists(self, client):
        client.post("/stock/3496/memo", data={
            "overall_rating": "B",
            "institutional_comment": "更新",
            "memo": "更新メモ",
            "openwork": "4.0",
            "cramer": "Sell",
        })
        resp = client.get("/stock/3496")
        html = resp.data.decode()
        assert "更新メモ" in html


class TestShikihoPostRoutes:
    """POST /stock/<code_s>/shikiho のテスト"""

    def test_shikiho_post_redirects(self, client):
        resp = client.post("/stock/3496/shikiho", data={
            "overview": "新概要",
            "shikiho_comments_0": "コメント1",
            "shikiho_periods_0": "26.3",
        })
        assert resp.status_code == 302

    def test_shikiho_post_persists(self, client):
        client.post("/stock/3496/shikiho", data={
            "overview": "更新概要",
            "shikiho_comments_0": "更新コメント",
            "shikiho_periods_0": "26.3",
        })
        resp = client.get("/stock/3496")
        html = resp.data.decode()
        assert "更新概要" in html


class TestIrCommentPostRoutes:
    """POST /stock/<code_s>/ir_comment のテスト"""

    def test_ir_comment_post_redirects(self, client):
        resp = client.post("/stock/3496/ir_comment", data={
            "ir_comment_26.4": "更新IR",
        })
        assert resp.status_code == 302

    def test_ir_comment_post_persists(self, client):
        client.post("/stock/3496/ir_comment", data={
            "ir_comment_26.4": "IR更新済み",
        })
        resp = client.get("/stock/3496")
        html = resp.data.decode()
        assert "IR更新済み" in html


class TestRefreshPostRoutes:
    """POST /stock/<code_s>/refresh のテスト (issue #203)

    本体は `from make_stock_db import refresh_stock` を関数内で行うため、
    sys.modules に make_stock_db スタブを差し込んで実体呼び出しを避ける。
    """

    @pytest.mark.parametrize("snapshot_targets,note", [
        ({"3496"}, False),
        # ウォッチ・保有に無い銘柄はスナップショットが更新されないので、その旨を添える
        (set(), True),
    ])
    def test_refresh_post_redirects_with_info_flash(self, client, monkeypatch, snapshot_targets, note):
        import sys
        import types

        calls = []
        stub = types.ModuleType("make_stock_db")
        stub.refresh_stock = lambda codes: calls.append(list(codes)) or snapshot_targets
        monkeypatch.setitem(sys.modules, "make_stock_db", stub)

        resp = client.post("/stock/3496/refresh")
        assert resp.status_code == 302
        assert "/stock/3496" in resp.headers["Location"]
        assert calls == [["3496"]]

        # follow redirect で flash 文言を検証 (info: 緑系背景)
        follow = client.get("/stock/3496")
        html = follow.data.decode()
        assert "再取得しました (3496)" in html
        assert ("スナップショットは更新していません" in html) == note
        assert "background:#eaffea" in html

    def test_refresh_post_handles_exception_with_error_flash(self, client, monkeypatch):
        import sys
        import types

        def raise_boom(_codes):
            raise RuntimeError("boom")

        stub = types.ModuleType("make_stock_db")
        stub.refresh_stock = raise_boom
        monkeypatch.setitem(sys.modules, "make_stock_db", stub)

        resp = client.post("/stock/3496/refresh")
        # 500 にならず 302 でリダイレクトされること
        assert resp.status_code == 302
        assert "/stock/3496" in resp.headers["Location"]

        follow = client.get("/stock/3496")
        html = follow.data.decode()
        assert "再取得に失敗しました (3496)" in html
        assert "boom" in html
        assert "background:#ffeaea" in html


class TestIrPageDocsPostRoutes:
    """POST /stock/<code_s>/ir_page_docs のテスト (issue #457)"""

    def test_fetches_picked_and_manual_urls_with_flash(self, client, monkeypatch):
        import sys
        import types

        calls = []

        def fake_fetch(code_s, url, doc_type, heading, source_page, session, limiter):
            calls.append((code_s, url, doc_type, heading, source_page, limiter))
            if "broken" in url:
                raise ValueError("PDF以外の応答です")
            return {"heading": heading or "manual.pdf"}, "dup" not in url

        stub = types.ModuleType("ir_docs")
        stub.fetch_ir_page_doc = fake_fetch
        stub._RateLimiter = object
        stub.tdnet_setsumei_missing = lambda code_s: None
        stub.group_ir_docs = lambda code_s: {
            "chuki": [], "periods": [], "unknown": [], "last_collected_at": None, "count": 0,
        }
        monkeypatch.setitem(sys.modules, "ir_docs", stub)

        resp = client.post("/stock/3496/ir_page_docs", data={
            "pick": ["0", "2"],
            "url_0": "https://a.example/plan.pdf", "doc_type_0": "chuki_plan",
            "heading_0": "中期経営計画", "source_page_0": "https://a.example/ir/",
            "url_1": "https://a.example/skip.pdf", "doc_type_1": "setsumei",
            "url_2": "https://a.example/broken.pdf", "doc_type_2": "setsumei",
            "manual_url": "https://b.example/dup.pdf", "manual_doc_type": "setsumei",
        })
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/stock/3496#ir-docs")
        assert [call[1] for call in calls] == [
            "https://a.example/plan.pdf", "https://a.example/broken.pdf", "https://b.example/dup.pdf",
        ]
        assert calls[0][4] == "https://a.example/ir/"
        # 1回の送信で取得するPDF間は同じ待機を共有する (1秒1リクエスト)
        assert len({id(call[5]) for call in calls}) == 1

        html = client.get("/stock/3496").data.decode()
        assert "IR資料を保存しました (3496): 中期経営計画" in html
        assert "IR資料の取得に失敗しました (3496)" in html
        assert "同じIR資料が保存済みです (3496)" in html


class TestIrDocsModalRoutes:
    """IR資料モーダルの PDF 配信と株探収集 (issue #473)"""

    @pytest.fixture
    def ir_dir(self, tmp_path, monkeypatch):
        import ir_docs
        (tmp_path / "3496").mkdir()
        (tmp_path / "3496" / "a.pdf").write_bytes(b"%PDF-1.4 dummy")
        (tmp_path / "3496" / "index.json").write_text(json.dumps({"documents": [
            {"doc_id": "d1", "doc_type": "tanshin", "date": "20260814", "pdf_path": "a.pdf"},
        ]}), encoding="utf-8")
        monkeypatch.setattr(ir_docs, "IR_DOCS_DIR", tmp_path)
        return tmp_path

    @pytest.mark.parametrize("path, status", [
        ("/ir_docs/3496/d1", 200),
        ("/ir_docs/3496/unknown", 404),
        ("/ir_docs/..%2F3496/d1", 404),
    ])
    def test_pdf_is_served_only_by_doc_id(self, client, ir_dir, path, status):
        resp = client.get(path)
        assert resp.status_code == status
        if status == 200:
            assert resp.mimetype == "application/pdf"

    @pytest.mark.parametrize("errors, expected", [
        ({}, "株探からIR資料を収集しました (3496): 1件追加"),
        # 通信障害は例外にならず collection_errors に残るので、成功扱いにしない
        ({"1y": [{"stage": "page_scan", "reason": "RemoteDisconnected"}]},
         "取りこぼしがあります (3496): 1件追加 / 失敗1件 (page_scan: RemoteDisconnected)"),
    ])
    def test_tdnet_refresh_collects_1y_and_reports_result(self, client, ir_dir, monkeypatch, errors, expected):
        import ir_docs
        calls = []

        def fake_download(code_s, depth):
            calls.append((code_s, depth))
            index_path = ir_dir / "3496" / "index.json"
            index = json.loads(index_path.read_text(encoding="utf-8"))
            index["documents"].append({"doc_id": "d2", "doc_type": "setsumei", "date": "20260828"})
            index["collection_errors"] = errors
            index_path.write_text(json.dumps(index), encoding="utf-8")

        monkeypatch.setattr(ir_docs, "download_ir_docs", fake_download)
        resp = client.post("/stock/3496/ir_docs/tdnet")
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/stock/3496#ir-docs")
        assert calls == [("3496", "1y")]
        html = client.get("/stock/3496").data.decode()
        assert expected in html
        assert "IR資料 (2)" in html


class TestCorporateUrlPostRoutes:
    """POST /stock/<code_s>/corporate_url のテスト (issue #208)"""

    def test_corporate_url_post_saves_override(self, client, db_path):
        """正常 URL を渡すと record.corporate_url_override が更新され info flash が出る"""
        resp = client.post("/stock/3496/corporate_url", data={
            "url": "https://example.com/ir",
        })
        assert resp.status_code == 302
        assert "/stock/3496" in resp.headers["Location"]
        loaded = rs.get_research_record("3496", db_path=db_path)
        assert loaded["corporate_url_override"] == "https://example.com/ir"

        follow = client.get("/stock/3496")
        html = follow.data.decode()
        assert "会社HPリンクを更新しました (3496)" in html
        assert "background:#eaffea" in html

    def test_corporate_url_post_empty_clears_override(self, client, db_path):
        """空文字を渡すと上書きがクリアされ「デフォルトに戻しました」flash が出る"""
        # 事前に上書きを入れておく
        rec = rs.get_research_record("3496", db_path=db_path)
        rec["corporate_url_override"] = "https://old.example.com"
        rs.upsert_research_record(rec, db_path=db_path)

        resp = client.post("/stock/3496/corporate_url", data={"url": ""})
        assert resp.status_code == 302
        loaded = rs.get_research_record("3496", db_path=db_path)
        assert loaded["corporate_url_override"] == ""

        follow = client.get("/stock/3496")
        html = follow.data.decode()
        assert "会社HPリンクをデフォルトに戻しました (3496)" in html

    def test_corporate_url_post_rejects_invalid_scheme(self, client, db_path):
        """http/https 以外で始まる URL は error flash で拒否し、record は変更されない"""
        resp = client.post("/stock/3496/corporate_url", data={
            "url": "javascript:alert(1)",
        })
        assert resp.status_code == 302
        loaded = rs.get_research_record("3496", db_path=db_path)
        assert loaded["corporate_url_override"] == ""  # 変更されない

        follow = client.get("/stock/3496")
        html = follow.data.decode()
        assert "会社HPリンクの保存に失敗しました (3496)" in html
        assert "http://" in html or "https://" in html  # エラーメッセージ本文
        assert "background:#ffeaea" in html

    def test_corporate_url_post_handles_unregistered_record(self, client):
        """research_shelve 未登録の銘柄コードでは error flash で 302 リダイレクトする"""
        # 9999 は populated_db で登録していない
        resp = client.post("/stock/9999/corporate_url", data={
            "url": "https://example.com",
        })
        assert resp.status_code == 302
        assert "/stock/9999" in resp.headers["Location"]
        # 9999 は detail 取得時に 404 になるためリダイレクト先で flash 確認は省略
        # (flash は session に保存されるので次のリクエストで消費される)

    def test_detail_button_data_current_uses_override_not_display_url(self, client, db_path):
        """✎ ボタンの data-current は override のみを参照する (既定URLは入れない)

        prompt のデフォルト表示に既定URLが流れ込むと、ユーザーが ✎ を開いて
        そのまま OK するだけで既定URLが override として固定化されてしまう。
        data-current は実際の override 値のみを渡す必要がある。
        """
        # 上書き無し: data-current は空文字
        html = client.get("/stock/3496").data.decode()
        assert 'data-current=""' in html

        # 上書き有り: data-current は override 値
        rec = rs.get_research_record("3496", db_path=db_path)
        rec["corporate_url_override"] = "https://example.com/ir"
        rs.upsert_research_record(rec, db_path=db_path)
        html = client.get("/stock/3496").data.decode()
        assert 'data-current="https://example.com/ir"' in html

    def test_corporate_url_post_does_not_pin_default_url(self, client, db_path, monkeypatch):
        """既定URLと同じ値を保存しても override に固定化されない (codex review対応)

        ✎ を開いてそのまま OK しただけで stocks_shelve 側の corporate_url が
        自動更新で変わっても銘柄詳細に反映されなくなる事故を防ぐ。
        """
        # 3496 の stocks_shelve.corporate_url をテスト用に固定
        from webapp import helpers as _h
        original = _h.get_stock_data
        def patched(code_s):
            data = dict(original(code_s) or {})
            data["corporate_url"] = "https://example.com/default"
            return data
        monkeypatch.setattr(_h, "get_stock_data", patched)

        resp = client.post("/stock/3496/corporate_url", data={
            "url": "https://example.com/default",  # 既定値と同一
        })
        assert resp.status_code == 302
        loaded = rs.get_research_record("3496", db_path=db_path)
        # override は空のまま (デフォルト継続)
        assert loaded["corporate_url_override"] == ""

        follow = client.get("/stock/3496")
        html = follow.data.decode()
        assert "会社HPリンクをデフォルトに戻しました (3496)" in html

    def test_detail_hides_corporate_link_when_no_url(self, client, db_path, monkeypatch):
        """corporate_url も corporate_url_override も空のときリンク要素自体が出ない"""
        # 3496 の override は空のまま、stock の corporate_url を空に置き換え
        from webapp import helpers as _h
        original = _h.get_stock_data
        def patched(code_s):
            data = dict(original(code_s) or {})
            data["corporate_url"] = ""
            return data
        monkeypatch.setattr(_h, "get_stock_data", patched)
        # detail.py 側も同じ helpers を import 経由で参照しているか確認のため
        # routes.detail の名前空間にも patch を当てる
        from webapp.routes import detail as _d
        monkeypatch.setattr(_d, "get_stock_data", patched)

        resp = client.get("/stock/3496")
        html = resp.data.decode()
        # 「会社HP」ラベルが出ていない (リンク要素ごと非表示)
        assert ">会社HP<" not in html
        assert ">会社HP✎<" not in html
        # ✎ ボタン (上書き入口) は常に表示される
        assert 'action="/stock/3496/corporate_url"' in html


class TestKessanCommentApiContract:
    """GET/POST /api/kessan_comment のレスポンス契約 (issue #133)

    旧 post_price_change を返さず、新 post_price_changes のみ返すことを保証する。
    """

    def test_get_unregistered_returns_only_new_schema(self, client):
        """未登録銘柄 GET → デフォルトレスポンスは post_price_changes のみで旧キー無し"""
        resp = client.get("/api/kessan_comment/9999?kessanbi=2026/04/01")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "post_price_changes" in data
        assert data["post_price_changes"] == {"1d": "", "5d": "", "20d": ""}
        assert "post_price_change" not in data

    def test_get_legacy_record_returns_normalized_dict(self, client):
        """旧 post_price_change のみのレコード GET → post_price_changes に正規化、旧キー無し"""
        # fixture の 2024/05/14 は post_price_change="-3.1" のみ
        resp = client.get("/api/kessan_comment/3496?kessanbi=2024/05/14")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["post_price_changes"] == {"1d": "-3.1", "5d": "", "20d": ""}
        assert "post_price_change" not in data

    def test_get_new_format_record_passthrough(self, client, db_path):
        """新形式 post_price_changes 持ちレコード GET → そのまま、旧キー無し"""
        # 直接 shelve に新形式を書き込む
        rec = rs.get_research_record("3496", db_path=db_path)
        rec["kessan_comments"].append({
            "kessanbi": "2026/03/15",
            "quarter": 4,
            "pre_expectation": "○",
            "pre_outlook": "テスト",
            "post_price_changes": {"1d": "+2.5", "5d": "+4.0", "20d": "+8.0"},
            "post_comment": "新形式",
            "kessan_matagi": False,
            "held_before_kessan": False,
            "held_after_kessan": False,
        })
        rs.upsert_research_record(rec, db_path=db_path)
        resp = client.get("/api/kessan_comment/3496?kessanbi=2026/03/15")
        data = resp.get_json()
        assert data["post_price_changes"] == {"1d": "+2.5", "5d": "+4.0", "20d": "+8.0"}
        assert "post_price_change" not in data

    def test_post_response_returns_only_new_schema(self, client, monkeypatch):
        """POST 後のレスポンスにも post_price_changes のみ含まれ、旧キー無し"""
        from webapp import helpers as _helpers
        monkeypatch.setattr(
            _helpers, "calc_price_reactions",
            lambda c, k: {"1d": "+1.0", "5d": "+2.0", "20d": "+3.0"},
        )
        monkeypatch.setattr(_helpers, "_is_possess_now", lambda c: False)
        resp = client.post("/api/kessan_comment/3496", data={
            "kessanbi": "2026/04/22",
            "quarter": "1",
            "pre_expectation": "○",
            "pre_outlook": "API契約テスト",
            "post_comment": "",
        })
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["post_price_changes"] == {"1d": "+1.0", "5d": "+2.0", "20d": "+3.0"}
        assert "post_price_change" not in data


class TestDisclosureRoute:
    """GET /disclosure のテスト (issue #148 関連で新設)"""

    def test_disclosure_returns_200(self, client):
        """ファイル未生成でも 200 を返し、未生成案内を表示"""
        resp = client.get("/disclosure")
        assert resp.status_code == 200

    def test_disclosure_shows_unavailable_message_when_html_missing(self, client, monkeypatch):
        """disclosure_data.html 未生成時は未生成案内が表示される"""
        from webapp.routes import disclosure as _disc_route
        monkeypatch.setattr(_disc_route, "get_disclosure_html_parts", lambda: {"available": ""})
        resp = client.get("/disclosure")
        html = resp.data.decode()
        assert "disclosure_data.html" in html
        assert "未生成" in html

    def test_disclosure_renders_html_when_available(self, client, monkeypatch):
        """disclosure_data.html が利用可能なら body / header / footer が描画される"""
        from webapp.routes import disclosure as _disc_route
        monkeypatch.setattr(_disc_route, "get_disclosure_html_parts", lambda: {
            "available": "1",
            "css": ".disc-table { color: red; }",
            "header": "<h1>適宜開示 <span>2026-04-26</span></h1>",
            "body": '<table class="disc-table"><tr><td>テストデータ</td></tr></table>',
            "footer": "<footer>fin</footer>",
        })
        resp = client.get("/disclosure")
        html = resp.data.decode()
        assert "テストデータ" in html
        assert "適宜開示" in html
        assert "fin" in html

    def test_global_nav_has_disclosure_link(self, client):
        """グローバルナビに /disclosure へのリンクがある (タブ名は「決算・開示」)"""
        resp = client.get("/")
        html = resp.data.decode()
        assert 'href="/disclosure"' in html
        assert "決算・開示" in html


class TestDisclosureRouteKessanCard:
    """GET /disclosure の決算日カード表示テスト (issue #213 で /market から移設)

    当日決算 (kessanbi == today) は中身は past 扱いで反応コメ枠を出すが、
    カードの見た目 ("(済)" ラベル / past クラス) は通常表示にする。
    """

    def _make_stub_entry(self, code_s, kessanbi, **overrides):
        base = {
            "code_s": code_s,
            "stock_name": f"銘柄{code_s}",
            "kessanbi": kessanbi,
            "quarter": 4,
            "pre_expectation": "",
            "pre_outlook": "",
            "post_price_changes": {"1d": "", "5d": "", "20d": ""},
            "post_comment": "",
            "has_comment": False,
            "is_possess": False,
            "kessan_matagi": False,
            "held_before_kessan": False,
            "held_after_kessan": False,
        }
        base.update(overrides)
        return base

    @pytest.mark.parametrize("changes, expected", [
        ({"pts": "+2", "1d": "-3", "5d": "+5", "20d": "+10"},
         ["PTS +2%", "翌日 -3%", "5日後 +5%", "20日後 +10%"]),
        ({"pts": "", "1d": "", "5d": "0", "20d": "+10"},
         ["5日後 0%", "20日後 +10%"]),
        ({"pts": "", "1d": "", "5d": "", "20d": ""}, []),
    ])
    def test_reaction_labels_with_missing_periods(self, client, monkeypatch, changes, expected):
        """欠損した期間を詰めても各数値のラベルはずれず、編集表示とも一致する。"""
        from datetime import date
        from bs4 import BeautifulSoup
        from webapp.routes import disclosure

        day = "2026/10/30"
        monkeypatch.setattr(disclosure, "get_market_kessan_data", lambda: {
            "base_day": date(2026, 11, 1),
            "future_entries": [], "past_entries": [], "today_entries": [],
            "older_past_entries": [],
            "recent_past_entries": [(day, [self._make_stub_entry(
                "6501", day, post_price_changes=changes,
            )])],
        })
        soup = BeautifulSoup(client.get("/disclosure").get_data(as_text=True), "html.parser")
        assert [e.get_text(" ", strip=True) for e in soup.select(
            ".kessan-price-change .kessan-reaction"
        )] == expected
        assert [e.get_text(" ", strip=True) for e in soup.select(
            ".kessan-post-price-change .kessan-reaction"
        )] == [text for text in expected if not text.startswith("PTS")]

    def test_today_card_has_no_done_label(self, client, monkeypatch):
        """当日決算カード (today_entries) は "(済)" ラベルなし、past クラスなしで描画される"""
        from datetime import datetime as _dt
        today_str = _dt.today().strftime("%Y/%m/%d")
        today_md = _dt.today().strftime("%m/%d")
        yesterday_str = "2026/04/26"

        from webapp.routes import disclosure as _disc_route
        monkeypatch.setattr(
            _disc_route, "get_market_kessan_data",
            lambda: {
                "base_day": _dt.today().date(),
                "future_entries": [],
                "past_entries": [],
                "recent_past_entries": [
                    (yesterday_str, [self._make_stub_entry("7203", yesterday_str)]),
                ],
                "today_entries": [
                    (today_str, [self._make_stub_entry("6501", today_str)]),
                ],
                "older_past_entries": [],
            },
        )

        resp = client.get("/disclosure")
        html = resp.data.decode()
        assert resp.status_code == 200

        # 当日カード: "(済)" なし、past クラスなし
        assert f'<div class="card-date">{today_md}</div>' in html
        # 前日カード: "(済)" あり、past クラスあり
        assert '<div class="card-date">04/26 (済)</div>' in html
        assert 'kessan-card past' in html

    def test_status_badges_for_hold_and_semi_only(self, client, monkeypatch):
        """保有・準保有の行にバッジが付き、監視には付かない。保有の ☆ は出ない"""
        from datetime import datetime as _dt
        day = "2026/04/26"
        from webapp.routes import disclosure as _disc_route
        monkeypatch.setattr(_disc_route.ps, "list_records", lambda: [
            {"code_s": "7203", "status": "1保"},
            {"code_s": "6501", "status": "2準"},
            {"code_s": "9984", "status": "3監"},
        ])
        monkeypatch.setattr(
            _disc_route, "get_market_kessan_data",
            lambda: {
                "base_day": _dt.today().date(),
                "future_entries": [], "past_entries": [], "today_entries": [],
                "older_past_entries": [],
                "recent_past_entries": [(day, [
                    self._make_stub_entry("7203", day, is_possess=True),
                    self._make_stub_entry("6501", day),
                    self._make_stub_entry("9984", day),
                ])],
            },
        )

        html = client.get("/disclosure").data.decode()
        assert html.count('class="status-badge status-hold">保有</span>') == 1
        assert html.count('class="status-badge status-semi">準保有</span>') == 1
        assert "status-watch" not in html
        assert "kessan-possess-mark" not in html and "is-possess" not in html

    def test_today_card_still_renders_post_fields(self, client, monkeypatch):
        """当日カードでも中身は past (is_past=True) として render され、反応コメ・株価変動率枠が出る"""
        from datetime import datetime as _dt
        today_str = _dt.today().strftime("%Y/%m/%d")

        from webapp.routes import disclosure as _disc_route
        monkeypatch.setattr(
            _disc_route, "get_market_kessan_data",
            lambda: {
                "base_day": _dt.today().date(),
                "future_entries": [],
                "past_entries": [],
                "recent_past_entries": [],
                "today_entries": [
                    (today_str, [self._make_stub_entry("6501", today_str)]),
                ],
                "older_past_entries": [],
            },
        )

        resp = client.get("/disclosure")
        html = resp.data.decode()
        # data-is-past="1" で past 扱い (反応コメ枠が出る)
        assert 'data-is-past="1"' in html


class TestMarketRouteThemeNews:
    """issue #165: /market に theme-news 調査結果と手動実行ボタンを表示する。

    - 当日 (.md + .md.done) があれば当日表示
    - 当日無ければ前回分 (最新 .md.done 付き) を「前回分」ラベルで表示
    - 当日 .md.running があれば「実行中...」+ ボタン disabled
    - meta.json があれば「💰 約$X」コストバッジ
    POST /market/theme_news/run / GET /market/theme_news/status の挙動も検証
    """

    def _setup_history_dir(self, tmp_path, monkeypatch, fixed_today):
        from webapp.routes import market as _market_route
        monkeypatch.setattr(_market_route, "get_price_day", lambda _now: fixed_today)
        monkeypatch.setattr(_market_route, "_THEME_NEWS_HISTORY_DIR", tmp_path)
        return _market_route

    @pytest.mark.parametrize("today_md,today_done,prev_md,prev_done,expect_label,expect_btn_disabled", [
        # 当日両揃い → 当日表示 + 再実行ボタン (disabled なし)
        (True, True, False, False, "2026-05-21", False),
        # 当日 done 無し + 前日両揃い → 前日表示 + 「前回分」ラベル
        (False, False, True, True, "2026-05-20", False),
        # 何も無し → 「未実施」表示
        (False, False, False, False, "未実施", False),
        # 当日途中ファイル (md だけで done 無し) + 前日両揃い → 前日表示 (途中 md は公開しない)
        (True, False, True, True, "2026-05-20", False),
    ])
    def test_display_fallback_and_button(
        self, client, tmp_path, monkeypatch,
        today_md, today_done, prev_md, prev_done, expect_label, expect_btn_disabled,
    ):
        from datetime import date as _date
        fixed_today = _date(2026, 5, 21)
        self._setup_history_dir(tmp_path, monkeypatch, fixed_today)

        if today_md:
            (tmp_path / "2026-05-21.md").write_text("## 当日見出し\n", encoding="utf-8")
        if today_done:
            (tmp_path / "2026-05-21.md.done").touch()
        if prev_md:
            (tmp_path / "2026-05-20.md").write_text("## 前日見出し\n", encoding="utf-8")
        if prev_done:
            (tmp_path / "2026-05-20.md.done").touch()

        resp = client.get("/market")
        html = resp.data.decode()
        assert "📰 テーマニュース調査" in html
        assert expect_label in html
        # 「前回分」ラベルは today_done 無しで前日があるときだけ出る
        if not today_done and prev_done:
            assert "前回分" in html
        # 実行ボタンは常に存在
        assert 'id="theme-news-run-btn"' in html

    @pytest.mark.parametrize("query,expect_date,expect_prev,expect_next,expect_label", [
        # クエリ無し → 当日。前は 05-19 (05-20 は done 無しで飛ばす)、次は無し
        ("", "2026-05-21", "2026-05-19", None, None),
        # 過去日を指定 → その日を「過去分」で出す
        ("?theme_news_date=2026-05-19", "2026-05-19", "2026-05-18", "2026-05-21", "過去分"),
        # 不正値・done 無しの日 → クエリ無しと同じ
        ("?theme_news_date=abc", "2026-05-21", "2026-05-19", None, None),
        ("?theme_news_date=2026-05-20", "2026-05-21", "2026-05-19", None, None),
    ])
    def test_date_navigation(self, client, tmp_path, monkeypatch,
                             query, expect_date, expect_prev, expect_next, expect_label):
        from datetime import date as _date
        self._setup_history_dir(tmp_path, monkeypatch, _date(2026, 5, 21))
        for d in ("2026-05-18", "2026-05-19", "2026-05-21"):
            (tmp_path / f"{d}.md").write_text(f"## {d} 見出し\n", encoding="utf-8")
            (tmp_path / f"{d}.md.done").touch()
        (tmp_path / "2026-05-20.md").write_text("## 途中\n", encoding="utf-8")

        html = client.get("/market" + query).data.decode()
        assert f"{expect_date} 見出し" in html
        for target in (expect_prev, expect_next):
            if target:
                assert f"theme_news_date={target}#theme-news-section" in html
        assert html.count("theme_news_date=") == len([t for t in (expect_prev, expect_next) if t])
        if expect_label:
            assert expect_label in html
        else:
            assert "過去分" not in html

    def test_running_state_disables_button_and_shows_message(self, client, tmp_path, monkeypatch):
        from datetime import date as _date
        fixed_today = _date(2026, 5, 21)
        self._setup_history_dir(tmp_path, monkeypatch, fixed_today)
        (tmp_path / "2026-05-21.md.running").touch()

        resp = client.get("/market")
        html = resp.data.decode()
        assert "実行中..." in html
        # button[disabled] (空属性 or `disabled="disabled"` のいずれか)
        assert "theme-news-run-btn" in html and "disabled" in html

    def test_meta_cost_badge(self, client, tmp_path, monkeypatch):
        import json
        from datetime import date as _date
        fixed_today = _date(2026, 5, 21)
        self._setup_history_dir(tmp_path, monkeypatch, fixed_today)
        (tmp_path / "2026-05-21.md").write_text("# 本文", encoding="utf-8")
        (tmp_path / "2026-05-21.md.done").touch()
        (tmp_path / "2026-05-21.md.meta.json").write_text(
            json.dumps({"estimated_cost_usd": 28.53, "usage": {}}), encoding="utf-8"
        )
        resp = client.get("/market")
        html = resp.data.decode()
        assert "💰 約 $28.53" in html

    def test_run_endpoint_409_when_already_running(self, client, tmp_path, monkeypatch):
        from datetime import date as _date
        fixed_today = _date(2026, 5, 21)
        self._setup_history_dir(tmp_path, monkeypatch, fixed_today)
        (tmp_path / "2026-05-21.md.running").touch()

        resp = client.post("/market/theme_news/run")
        assert resp.status_code == 409
        assert resp.get_json()["status"] == "already_running"

    def test_status_endpoint_reports_marker_states(self, client, tmp_path, monkeypatch):
        from datetime import date as _date
        fixed_today = _date(2026, 5, 21)
        self._setup_history_dir(tmp_path, monkeypatch, fixed_today)
        # 完了状態
        (tmp_path / "2026-05-21.md").write_text("# 本文", encoding="utf-8")
        (tmp_path / "2026-05-21.md.done").touch()

        resp = client.get("/market/theme_news/status")
        assert resp.status_code == 200
        s = resp.get_json()
        assert s["date"] == "2026-05-21"
        assert s["done"] is True
        assert s["running"] is False
        assert s["has_today_history"] is True


class TestMarketRouteThemeBreakout:
    """issue #509: /market のテーマ別のブレイク。CSV が無い・壊れていても 500 にせず、この欄だけ省く。"""

    @pytest.mark.parametrize("scenario,expect_section", [
        ("valid", True),
        ("missing", False),
        ("broken", False),
    ])
    def test_render_and_fallback(self, client, tmp_path, monkeypatch, scenario, expect_section):
        import theme_breakout

        monkeypatch.setattr(theme_breakout, "RESULT_DIR", str(tmp_path))
        path = tmp_path / "shintakane_result_261023.csv"
        if scenario == "valid":
            lines = ["コード,銘柄名,種類,業績スコア,テーマ", "【本日銘柄】"]
            lines += [f'{1000 + i},銘柄{i},高,{60 + i},半導体' for i in range(5)]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        elif scenario == "broken":
            path.write_bytes(b"\xff\xfe\x00broken")

        resp = client.get("/market")
        assert resp.status_code == 200
        html = resp.data.decode()
        assert ('id="theme-breakout-section"' in html) is expect_section
        if expect_section:
            assert "発掘元:日次レポート テーマ=半導体 日付=2026-10-23" in html


class TestMarketRouteStateLegend:
    """/market の市場ステート折りたたみ凡例と列ヘッダーツールチップ補完。"""

    def test_legend_injected_and_legacy_headers_enriched(self, client, monkeypatch):
        from webapp.routes import market as _market_route

        legacy_body = (
            '<h2>市場</h2>\n'
            '<table class="market-table">\n'
            '<thead><tr>\n'
            '  <th class="col-dd">DD</th><th class="col-ftd">FTD/ラリー</th>\n'
            '  <th class="col-state">市場状態</th>\n'
            '</tr></thead><tbody></tbody></table>'
        )
        monkeypatch.setattr(
            _market_route,
            "get_market_html_parts",
            lambda: {"available": True, "css": "", "header": "", "body": legacy_body},
        )
        resp = client.get("/market")
        assert resp.status_code == 200
        html = resp.data.decode()

        # 初期閉じの折りたたみ凡例が market-table の直前に差し込まれる
        assert '<details class="market-state-legend"' in html
        assert '<details class="market-state-legend" open' not in html
        assert html.index('class="market-state-legend"') < html.index('<table class="market-table">')
        for keyword in ("市場ステート凡例", "上昇トレンド", "圧力下", "調整相場", "25取引日", "Day 4"):
            assert keyword in html

        # 未再生成の静的HTMLでも列ヘッダーに data-tap-explain + title が補完される
        for cls_name in ("col-dd", "col-ftd", "col-state"):
            assert f'<th class="{cls_name}" data-tap-explain title="' in html


class TestMarketRouteCalendar:
    """issue #165: /market に株カレンダーを表示する。

    events.json (theme-news skill が更新) を読んで Jinja に渡し、
    インラインで JS レンダリングする。3 ケース:
      - 正常: 配列で 2 件 → available=True, count=2, summary に "(2件)" 表示
      - ファイル無し: available=False, summary に "(未登録)" 表示
      - 壊れた JSON: 同上 (例外を出さない)
    """

    @pytest.mark.parametrize("scenario,content,expect_available,expect_count,expect_summary", [
        ("valid_2",
         '[{"id":"a","title":"イベントA","start":"2026-05-20","end":"2026-05-20","importance":"high","themes":["半導体"],"body":"本文A"},'
         ' {"id":"b","title":"イベントB","start":"2026-05-22","end":"2026-05-22","importance":"mid","themes":[],"body":"本文B"}]',
         True, 2, "(2件)"),
        ("missing", None,   False, 0, "(未登録)"),
        ("broken",  "{not valid json", False, 0, "(未登録)"),
    ])
    def test_load_calendar_payload_and_render(
        self, client, tmp_path, monkeypatch, scenario, content, expect_available, expect_count, expect_summary,
    ):
        from datetime import date as _date
        from webapp.routes import market as _market_route

        fixed_today = _date(2026, 5, 21)
        monkeypatch.setattr(_market_route, "get_price_day", lambda _now: fixed_today)
        events_path = tmp_path / "events.json"
        if content is not None:
            events_path.write_text(content, encoding="utf-8")
        monkeypatch.setattr(_market_route, "_CALENDAR_EVENTS_JSON", events_path)

        payload = _market_route._load_calendar_payload()
        assert payload["available"] is expect_available
        assert payload["events_count"] == expect_count
        assert payload["today"] == "2026-05-21"

        resp = client.get("/market")
        html = resp.data.decode()
        assert "📅 株カレンダー" in html
        assert expect_summary in html
        if expect_available and expect_count > 0:
            # インラインテンプレートが include され、events が JSON で埋め込まれる
            assert 'class="theme-news-calendar"' in html
            assert "イベントA" in html


class TestDetailGyoutaiThemes:
    """issue #205: 銘柄詳細ページのセクター inline 編集 (AJAX 即時保存)。

    既存 portfolio.update_memo (POST /portfolio/<code_s>/memo) を AJAX で再利用。
    保存ボタンは無く、change/blur で即送信する portfolio_list.html と同方式。
    """

    @pytest.fixture
    def portfolio_app(self, db_path, tmp_path, monkeypatch):
        import portfolio_shelve as ps
        portfolio_db = str(tmp_path / "test_portfolio_shelve")
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)

        rec_3496 = rs.create_research_record("3496", "アズーム", overall_rating="A")
        rs.upsert_research_record(rec_3496, db_path=db_path)
        rec_1234 = rs.create_research_record("1234", "テスト未登録", overall_rating="B")
        rs.upsert_research_record(rec_1234, db_path=db_path)

        ps.add_to_watch("3496", reason="テスト用", db_path=portfolio_db)
        ps.transition_status("3496", "1保", reason="テスト用 1保 へ", db_path=portfolio_db)
        # issue #282: テーママスター必須化に伴い、テストで使う name を登録
        ps.create_theme("AI", db_path=portfolio_db)
        ps.create_theme("半導体", db_path=portfolio_db)
        ps.create_theme("新規テーマ", db_path=portfolio_db)

        app = create_app()
        app.config["TESTING"] = True
        return app, portfolio_db

    @pytest.fixture
    def portfolio_client(self, portfolio_app):
        app, _ = portfolio_app
        return app.test_client()

    def test_registered_stock_renders_inline_inputs(self, portfolio_client):
        """登録済銘柄: セクター inline edit (data-code 付き wrapper + 2 select) が出る"""
        html = portfolio_client.get("/stock/3496").data.decode()
        assert 'class="gyoutai-themes-inline" data-code="3496"' in html
        assert 'name="gyoutai_themes_0"' in html
        assert 'name="gyoutai_themes_1"' in html
        # AJAX 化したので保存ボタンは無い、form タグも無い
        assert "action=\"/portfolio/3496/memo\"" not in html

    def test_existing_themes_prefilled(self, portfolio_app):
        """事前に保存したテーマが select の selected 属性として出力される"""
        import portfolio_shelve as ps
        app, portfolio_db = portfolio_app
        ps.update_memo("3496", {"gyoutai_themes": ["AI", "半導体"]}, db_path=portfolio_db)

        html = app.test_client().get("/stock/3496").data.decode()
        # select 化されたので value="X" selected の形式で確認
        assert 'value="AI"' in html
        assert 'value="半導体"' in html
        assert 'selected' in html

    def test_unregistered_stock_hides_inline_inputs(self, portfolio_client):
        """未登録銘柄では inline edit (gyoutai_themes_0 入力) が出ない"""
        html = portfolio_client.get("/stock/1234").data.decode()
        assert 'name="gyoutai_themes_0"' not in html
        assert 'class="gyoutai-themes-inline"' not in html

    def test_ajax_post_returns_json_with_themes(self, portfolio_app):
        """X-Requested-With 付き POST → 200 + JSON、display.gyoutai_themes に保存値が返る"""
        app, _ = portfolio_app
        client = app.test_client()
        resp = client.post(
            "/portfolio/3496/memo",
            data={"gyoutai_themes_0": "新規テーマ", "gyoutai_themes_1": ""},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["ok"] is True
        assert body["display"]["gyoutai_themes"] == ["新規テーマ"]

    def test_ajax_post_persists(self, portfolio_app):
        """AJAX POST 後、portfolio_shelve.memo.gyoutai_themes に反映される"""
        import portfolio_shelve as ps
        app, portfolio_db = portfolio_app
        client = app.test_client()
        client.post(
            "/portfolio/3496/memo",
            data={"gyoutai_themes_0": "新規テーマ", "gyoutai_themes_1": ""},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        rec = ps.get_record("3496", db_path=portfolio_db)
        assert (rec.get("memo") or {}).get("gyoutai_themes") == ["新規テーマ"]

    def test_ajax_post_records_strategy_change_reason(self, portfolio_app):
        """戦略の変更と一緒に送った reason が、変更履歴に残る (issue #492)"""
        import portfolio_shelve as ps
        app, portfolio_db = portfolio_app
        ps.seed_trade_ideas(db_path=portfolio_db)
        client = app.test_client()
        resp = client.post(
            "/portfolio/3496/memo",
            data={"trade_idea": "GARP", "reason": " 押し目で中長期に切り替え "},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert resp.status_code == 200
        last = ps.list_strategy_history("3496", db_path=portfolio_db)[-1]
        assert (last["new"], last["reason"]) == ("GARP", "押し目で中長期に切り替え")

    def test_ajax_post_clears_when_all_empty(self, portfolio_app):
        """既存テーマあり → 全スロット空文字 AJAX POST → gyoutai_themes が空 list に"""
        import portfolio_shelve as ps
        app, portfolio_db = portfolio_app
        ps.update_memo("3496", {"gyoutai_themes": ["AI", "半導体"]}, db_path=portfolio_db)

        client = app.test_client()
        client.post(
            "/portfolio/3496/memo",
            data={"gyoutai_themes_0": "", "gyoutai_themes_1": ""},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        rec = ps.get_record("3496", db_path=portfolio_db)
        assert (rec.get("memo") or {}).get("gyoutai_themes") == []

    def test_detail_renders_when_memo_is_not_dict(self, portfolio_app, monkeypatch):
        """memo が None / 非 dict の旧データでも詳細ページが 500 にならない (codex P2)。

        _normalize_loaded_memo は非 dict の memo を素通しするので、
        portfolio_record["memo"] が None になり得る。`get("memo", {}).get(...)` は
        memo キーが存在し値が None だと AttributeError を投げるため、
        詳細ページ側で dict ガードが必要。

        ps.get_record をモンキーパッチして memo=None のレコードを返させる。
        """
        import portfolio_shelve as ps
        app, portfolio_db = portfolio_app

        original_get = ps.get_record

        def patched_get(code_s, db_path=None):
            rec = original_get(code_s, db_path=db_path)
            if rec and code_s == "3496":
                rec = dict(rec)
                rec["memo"] = None
            return rec

        monkeypatch.setattr(ps, "get_record", patched_get)

        # GET /stock/3496 で 500 にならないこと
        resp = app.test_client().get("/stock/3496")
        assert resp.status_code == 200
        # セクター inline edit (input) は出る (空値で)
        html = resp.data.decode()
        assert 'name="gyoutai_themes_0"' in html


class TestTransitionWithQty:
    """issue #269: POST /portfolio/<code>/transition に qty を同時送信したときの挙動"""

    @pytest.fixture
    def portfolio_app(self, db_path, tmp_path, monkeypatch):
        import portfolio_shelve as ps
        portfolio_db = str(tmp_path / "test_portfolio_shelve")
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)

        rec = rs.create_research_record("3496", "アズーム", overall_rating="A")
        rs.upsert_research_record(rec, db_path=db_path)
        # 3496 を 1保 で登録
        ps.add_to_watch("3496", reason="テスト", db_path=portfolio_db)
        ps.transition_status("3496", "1保", db_path=portfolio_db)

        app = create_app()
        app.config["TESTING"] = True
        return app, portfolio_db

    @pytest.mark.parametrize(
        "new_status, qty_form, expected_qty, expected_status",
        [
            # 同一ステータス (1保 → 1保) + qty 更新 → status 変わらず、qty だけ反映
            ("1保", "250", 250, "1保"),
            # 異ステータス遷移 (1保 → 2準) + qty 送信 → status 変更、qty は無視 (元のまま)
            ("2準", "999", 0, "2準"),  # add_to_watch 直後 qty=0、2準 では update_qty が呼ばれない
            # 1保 のまま qty="" (空) → qty 変更なし、status も 1保 のまま (no-op)
            ("1保", "", 0, "1保"),
        ],
        ids=["same-1ho-update-qty", "to-2jun-ignore-qty", "1ho-empty-noop"],
    )
    def test_transition_qty_combinations(
        self, portfolio_app, new_status, qty_form, expected_qty, expected_status
    ):
        import portfolio_shelve as ps
        app, portfolio_db = portfolio_app
        client = app.test_client()

        resp = client.post(
            "/portfolio/3496/transition",
            data={"new_status": new_status, "qty": qty_form, "reason": ""},
        )
        # redirect (302) または 200 を許容 (実装は redirect)
        assert resp.status_code in (200, 302)

        rec = ps.get_record("3496", db_path=portfolio_db)
        assert rec["status"] == expected_status
        assert rec["qty"] == expected_qty

    def test_transition_rejects_invalid_qty(self, portfolio_app):
        import portfolio_shelve as ps
        app, portfolio_db = portfolio_app
        client = app.test_client()

        resp = client.post(
            "/portfolio/3496/transition",
            data={"new_status": "1保", "qty": "-5", "reason": ""},
        )
        # error flash + redirect、status/qty は変更されない (1保 / qty=0 のまま)
        assert resp.status_code in (200, 302)
        rec = ps.get_record("3496", db_path=portfolio_db)
        assert rec["status"] == "1保"
        assert rec["qty"] == 0


class TestTransitionRequiresStrategy:
    """issue #363: 新規1保遷移 (2準/3監→1保) は売買戦略 (trade_idea) を必須化する"""

    @pytest.fixture
    def portfolio_app(self, db_path, tmp_path, monkeypatch):
        import portfolio_shelve as ps
        portfolio_db = str(tmp_path / "test_portfolio_shelve")
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)

        rec = rs.create_research_record("3496", "アズーム", overall_rating="A")
        rs.upsert_research_record(rec, db_path=db_path)
        # 3496 を 3監 で登録 (add_to_watch は 3監 で登録)
        ps.add_to_watch("3496", reason="テスト", db_path=portfolio_db)

        app = create_app()
        app.config["TESTING"] = True
        return app, portfolio_db

    @pytest.mark.parametrize(
        "trade_idea_form, expect_status, expect_idea",
        [
            # 空 (未分類) のまま 1保 → 弾かれて 3監 のまま、戦略も空
            ("", "3監", ""),
            # 有効な戦略 (シードされる "GARP") → 1保 に遷移し戦略も保存
            ("GARP", "1保", "GARP"),
            # マスター未登録の戦略名 → update_memo が ValueError で弾き、3監 のまま
            ("存在しない戦略", "3監", ""),
        ],
        ids=["empty-rejected", "valid-strategy-ok", "invalid-strategy-rejected"],
    )
    def test_new_hold_requires_strategy(
        self, portfolio_app, trade_idea_form, expect_status, expect_idea
    ):
        import portfolio_shelve as ps
        app, portfolio_db = portfolio_app
        client = app.test_client()

        resp = client.post(
            "/portfolio/3496/transition",
            data={"new_status": "1保", "trade_idea": trade_idea_form, "reason": ""},
        )
        assert resp.status_code in (200, 302)

        rec = ps.get_record("3496", db_path=portfolio_db)
        assert rec["status"] == expect_status
        assert (rec["memo"].get("trade_idea") or "") == expect_idea

    def test_existing_hold_qty_change_no_strategy_required(self, portfolio_app):
        """既に1保の株数のみ変更は戦略必須化の対象外 (trade_idea なしでも成功)"""
        import portfolio_shelve as ps
        app, portfolio_db = portfolio_app
        # 先に戦略マスターをシードし、戦略付きで 1保 にしておく
        ps.seed_trade_ideas(db_path=portfolio_db)
        ps.update_memo("3496", {"trade_idea": "GARP"}, db_path=portfolio_db)
        ps.transition_status("3496", "1保", db_path=portfolio_db)
        client = app.test_client()

        # 1保 のまま株数のみ変更 (trade_idea 送信なし) → 成功、戦略は保持
        resp = client.post(
            "/portfolio/3496/transition",
            data={"new_status": "1保", "qty": "300", "reason": ""},
        )
        assert resp.status_code in (200, 302)
        rec = ps.get_record("3496", db_path=portfolio_db)
        assert rec["status"] == "1保"
        assert rec["qty"] == 300
        assert rec["memo"].get("trade_idea") == "GARP"

    def test_code_status_endpoint_changes_watch_to_semi(self, portfolio_app):
        """一覧上部のコード指定操作はユニバース追加でなくステータス変更を行う。"""
        import portfolio_shelve as ps
        app, portfolio_db = portfolio_app

        resp = app.test_client().post(
            "/portfolio/status",
            data={"code_s": "3496", "new_status": "2準"},
        )

        assert resp.status_code == 302
        assert ps.get_record("3496", db_path=portfolio_db)["status"] == "2準"

    def test_code_status_endpoint_requires_strategy_for_hold(self, portfolio_app):
        """コード指定の保有化でも売買戦略と株数を必須にする。"""
        import portfolio_shelve as ps
        app, portfolio_db = portfolio_app
        client = app.test_client()

        client.post("/portfolio/status", data={
            "code_s": "3496", "new_status": "1保", "qty": "100",
        })
        assert ps.get_record("3496", db_path=portfolio_db)["status"] == "3監"

        client.post("/portfolio/status", data={
            "code_s": "3496", "new_status": "1保", "qty": "100",
            "trade_idea": "GARP",
        })
        record = ps.get_record("3496", db_path=portfolio_db)
        assert record["status"] == "1保"
        assert record["qty"] == 100

    @pytest.mark.parametrize(
        "status_query, expected_label",
        [
            ("hold", "保有に追加"),
            ("semi", "準保有に追加"),
            ("watch", "監視に追加"),
        ],
    )
    def test_code_add_button_follows_display_status(
        self, portfolio_app, status_query, expected_label
    ):
        """コード追加の操作先は現在表示中のステータスに一致する。"""
        app, _ = portfolio_app

        html = app.test_client().get(
            f"/portfolio?status={status_query}"
        ).data.decode()

        assert 'id="toggle-status-edit"' in html
        assert '▷ ステータス編集</button>' in html
        assert 'id="status-edit-panel" style="display:none;"' in html
        assert f">{expected_label}</button>" in html


class TestPortfolioHoldSummary:
    """保有 (status=hold) フィルタ表示時の運用総額 / 保有株数基準日サマリーの統合テスト"""

    @pytest.fixture
    def portfolio_app(self, db_path, tmp_path, monkeypatch):
        import portfolio_shelve as ps
        portfolio_db = str(tmp_path / "test_portfolio_shelve")
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)

        ps.create_theme("半導体", db_path=portfolio_db)
        ps.create_theme("ロボット", db_path=portfolio_db)

        rec = rs.create_research_record("3496", "アズーム", overall_rating="A")
        rs.upsert_research_record(rec, db_path=db_path)
        ps.add_to_watch("3496", reason="テスト", db_path=portfolio_db)
        ps.transition_status("3496", "1保", db_path=portfolio_db)
        ps.update_qty("3496", 100, db_path=portfolio_db)
        ps.update_memo("3496", {"gyoutai_themes": ["半導体"]}, db_path=portfolio_db)
        # gyoutai_theme フィルタでの絞り込み対象外になる別銘柄 (テーマ不一致)。
        # 全保有からの集計がフィルタの影響を受けないことを検証するために使う
        rec2 = rs.create_research_record("6324", "ハーモニック", overall_rating="B")
        rs.upsert_research_record(rec2, db_path=db_path)
        ps.add_to_watch("6324", reason="テスト", db_path=portfolio_db)
        ps.transition_status("6324", "1保", db_path=portfolio_db)
        ps.update_qty("6324", 100, db_path=portfolio_db)
        ps.update_memo("6324", {"gyoutai_themes": ["ロボット"]}, db_path=portfolio_db)
        # 保有株数の基準日はCSV取込 (position_source) の as_of から出す
        ps.upsert_position_source(
            "楽天", "特定", "現物", as_of="2026-08-13", row_count=1, db_path=portfolio_db,
        )

        # 一覧画面は _bulk_get_stock_data 経由で stocks_shelve を読むので、
        # こちらを差し替えて price を固定 (position_value 計算用)
        from webapp import helpers as _h

        def patched_bulk(code_list):
            prices = {"3496": 2500, "6324": 1000}
            return {c: ({"price": prices[c]} if c in prices else {}) for c in code_list}

        monkeypatch.setattr(_h, "_bulk_get_stock_data", patched_bulk)

        app = create_app()
        app.config["TESTING"] = True
        return app

    def test_hold_filter_shows_summary(self, portfolio_app):
        client = portfolio_app.test_client()
        resp = client.get("/portfolio?status=hold")
        html = resp.data.decode()
        assert resp.status_code == 200
        assert "運用総額" in html
        # 3496: 2500×100=25万 + 6324: 1000×100=10万 = 35万
        assert "35</b> 万円" in html
        # position_source を登録済みなので as_of がそのまま出る
        # (「未取込」は CSV 取込フォーム側でも使う文言なので、サマリー部分を丸ごと照合する)
        assert "株数基準日\n      2026-08-13" in html

    def test_hold_summary_ignores_gyoutai_theme_filter(self, portfolio_app):
        """運用比率ガイドはテーマ絞り込みの影響を受けず、常に全保有で集計する。

        gyoutai_theme 指定時は表の行 (rows) がテーマ一致銘柄だけに絞られるが、
        運用比率ガイドはポートフォリオ全体の話なので、絞り込みで運用総額が
        小さく出たり、テーマに保有が無ければノーポジ扱いになってはいけない
        (PR #423 レビュー指摘)。
        """
        client = portfolio_app.test_client()
        resp_all = client.get("/portfolio?status=hold")
        resp_filtered = client.get("/portfolio?status=hold&gyoutai_theme=半導体")
        html_all = resp_all.data.decode()
        html_filtered = resp_filtered.data.decode()

        assert "1 件表示" in html_filtered or "1件表示" in html_filtered  # 半導体は3496のみ
        # 全保有 (35万円) がテーマ絞り込み後も同じ値で出る
        assert "35</b> 万円" in html_all
        assert "35</b> 万円" in html_filtered

    def test_other_filters_hide_summary(self, portfolio_app):
        client = portfolio_app.test_client()
        for status in ("semi", "watch", ""):
            resp = client.get(f"/portfolio?status={status}")
            html = resp.data.decode()
            assert "運用総額" not in html, f"status={status} でサマリーが漏れている"
            assert "株数基準日" not in html, f"status={status} でサマリーが漏れている"


# ==================================================
# /portfolio/csv-import (issue #397 Phase3)
# ==================================================
class TestPortfolioCsvImport:
    """ポートフォリオCSV取込 (プレビュー→反映) の統合テスト"""

    @pytest.fixture
    def csv_import_app(self, db_path, tmp_path, monkeypatch):
        import portfolio_shelve as ps
        portfolio_db = str(tmp_path / "test_portfolio_shelve")
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)
        # _sync_txt_safely() が my_watch_list.txt を書く先、resolve_stock_name が
        # 参照する stocks_shelve を隔離する (本番データを誤って上書きしないため)。
        stocks_db = str(tmp_path / "test_stocks_shelve")
        monkeypatch.setattr("db_shelve.STOCKS_SHELVE", stocks_db)
        monkeypatch.setattr("webapp.helpers.STOCKS_SHELVE", stocks_db)
        monkeypatch.setattr("portfolio_shelve.DATA_DIR", str(tmp_path))

        import webapp.routes.portfolio as portfolio_routes
        monkeypatch.setattr(
            portfolio_routes, "PORTFOLIO_CSV_IMPORT_TMP_DIR", str(tmp_path / "csv_import_tmp")
        )
        monkeypatch.setattr(portfolio_routes, "PORTFOLIO_CSV_DIR", str(tmp_path / "portfolio_csv"))

        rec = rs.create_research_record("6501", "日立", overall_rating="A")
        rs.upsert_research_record(rec, db_path=db_path)
        ps.add_to_watch("6501", reason="テスト", db_path=portfolio_db)
        ps.transition_status("6501", "2準", db_path=portfolio_db)
        ps.seed_trade_ideas(db_path=portfolio_db)
        ps.update_memo("6501", {"trade_idea": "GARP"}, db_path=portfolio_db)

        app = create_app()
        app.config["TESTING"] = True
        return app

    def _csv_bytes(self, rows):
        import csv
        import io
        buf = io.StringIO()
        csv.writer(buf).writerows(rows)
        return buf.getvalue().encode("shift_jis")

    def _upload_files(self):
        # 6501 (2準+trade_idea) を保有100株として検出させ、新規IN自動反映を発火させる縮図データ
        return {
            "csv_files": [
                (
                    io.BytesIO(self._csv_bytes([
                        ["■ 保有商品詳細 (すべて）"],
                        ["種別", "銘柄コード・ティッカー", "銘柄", "口座", "保有数量", "［単位］",
                         "平均取得価額", "［単位］"],
                        ["国内株式", "6501", "日立", "特定", "100", "株", "4750", "円"],
                    ])),
                    "rakuten_spot.csv",
                ),
                (
                    io.BytesIO(self._csv_bytes([
                        ["■表示形式", "個別銘柄"],
                        ["口座区分", "銘柄コード", "銘柄名", "市場名称", "売買", "信用区分", "弁済期限",
                         "建玉数量［株］", "執行中［株］", "建単価[円]"],
                    ])),
                    "rakuten_margin.csv",
                ),
                (
                    io.BytesIO(self._csv_bytes([
                        [],
                        ["保有証券一覧"],
                        ["株式（特定預り）"],
                        ["銘柄コード", "銘柄名称", "保有株数", "売却注文中", "取得単価", "現在値",
                         "取得金額", "評価額", "評価損益"],
                    ])),
                    "SaveFile.csv",
                ),
                (
                    io.BytesIO(self._csv_bytes([
                        [],
                        ["信用建玉一覧"],
                        ["個別表示"],
                        ["銘柄コード", "銘柄名称", "売/買建", "市場", "期限", "建日", "返済期限", "預り",
                         "建株数", "注文中", "建単価"],
                    ])),
                    "SaveFile (1).csv",
                ),
            ],
        }

    def test_preview_then_apply_auto_in(self, csv_import_app):
        import portfolio_shelve as ps
        client = csv_import_app.test_client()
        resp = client.post(
            "/portfolio/csv-import/preview",
            data=self._upload_files(),
            content_type="multipart/form-data",
        )
        html = resp.data.decode()
        assert resp.status_code == 200
        assert "6501" in html
        assert "新規IN候補" in html
        # 新規IN対象は反映前に戦略を選び直せる (issue #397 Phase3b)。
        # 初期値は現在設定済みの GARP が selected になっている。
        assert 'name="trade_idea_6501"' in html
        assert 'value="GARP" selected' in html
        # メモ欄は複数行 (Enter で改行)。1行入力だと Enter で反映が走ってしまう
        assert '<textarea name="note_6501"' in html

        # プレビュー画面から token/as_of を抜き出す
        import re
        token = re.search(r'name="token" value="([0-9a-f]+)"', html).group(1)
        as_of = re.search(r'name="as_of" value="([\d-]+)"', html).group(1)

        # 確認画面で戦略を GARP から 中期モメンタム に変更し、振り返りメモも入力して反映する
        resp = client.post(
            "/portfolio/csv-import/apply",
            data={
                "token": token, "as_of": as_of,
                "trade_idea_6501": "中期モメンタム", "note_6501": "テスト用の振り返りメモ\n2行目",
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        record = ps.get_record("6501")
        assert record["status"] == "1保"
        assert record["qty"] == 100
        assert record["memo"]["trade_idea"] == "中期モメンタム"

        logs = ps.list_action_logs("6501")
        hold_log = next(l for l in logs if l.get("status_to") == "1保")
        assert "テスト用の振り返りメモ\n2行目" in hold_log["reason"]

    def test_apply_rejects_invalid_token(self, csv_import_app):
        client = csv_import_app.test_client()
        resp = client.post(
            "/portfolio/csv-import/apply",
            data={"token": "../../etc", "as_of": "2026-08-11"},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert "プレビューが期限切れです" in resp.data.decode()

    def test_cancel_removes_uploaded_csvs(self, csv_import_app, tmp_path):
        import re

        client = csv_import_app.test_client()
        resp = client.post(
            "/portfolio/csv-import/preview",
            data=self._upload_files(),
            content_type="multipart/form-data",
        )
        token = re.search(r'name="token" value="([0-9a-f]+)"', resp.data.decode()).group(1)
        tmp_dir = tmp_path / "csv_import_tmp" / token
        assert tmp_dir.is_dir()

        resp = client.post("/portfolio/csv-import/cancel", data={"token": token})

        assert resp.status_code == 302
        assert not tmp_dir.exists()

    def test_apply_is_available_when_preview_has_no_diffs(self, csv_import_app, tmp_path):
        """差分ゼロでもCSVスナップショットを反映できる。"""
        import portfolio_shelve as ps
        import re

        ps.transition_status("6501", "1保", qty=100)
        ps.update_qty("6501", 100, log_action=False)
        client = csv_import_app.test_client()
        resp = client.post(
            "/portfolio/csv-import/preview",
            data=self._upload_files(),
            content_type="multipart/form-data",
        )
        html = resp.data.decode()
        assert "差分はありません" in html
        assert 'action="/portfolio/csv-import/apply"' in html
        token = re.search(r'name="token" value="([0-9a-f]+)"', html).group(1)
        as_of = re.search(r'name="as_of" value="([\d-]+)"', html).group(1)

        resp = client.post("/portfolio/csv-import/apply", data={"token": token, "as_of": as_of})

        assert resp.status_code == 302
        assert ps.compute_merged_qty("6501") == 100
        # 反映した CSV の原本は運用機に残る (MBA の Downloads から消せるように)
        kept = list((tmp_path / "portfolio_csv").glob("*/*.csv"))
        assert len(kept) == len(self._upload_files()["csv_files"])

    def test_quick_import_flashes_when_nothing_found(self, csv_import_app, monkeypatch):
        """未取込CSVが無ければ取り込まず、メッセージを出して一覧へ戻る。"""
        import webapp.routes.portfolio as portfolio_routes
        monkeypatch.setattr(portfolio_routes.csv_import, "find_unimported_csvs",
                            lambda *a, **k: [])
        client = csv_import_app.test_client()

        resp = client.post("/portfolio/csv-import/quick", follow_redirects=True)

        assert "未取込のポートフォリオCSVは見つかりませんでした" in resp.data.decode()

    def test_quick_import_copies_found_csvs_and_previews(self, csv_import_app, monkeypatch, tmp_path):
        """発見したCSVを一時ディレクトリへコピーし、差分プレビューを返す。

        コピーするのは apply が tmp_dir を再読込する設計のため (元ファイルを
        直接使うと apply/cancel の rmtree が ~/Downloads を消してしまう)。
        """
        import webapp.routes.portfolio as portfolio_routes
        src = tmp_path / "assetbalance(JP)_20260914_221044.csv"
        src.write_bytes(self._csv_bytes([
            ["■ 保有商品詳細 (すべて）"],
            ["種別", "銘柄コード・ティッカー", "銘柄", "口座", "保有数量", "［単位］",
             "平均取得価額", "［単位］"],
            ["国内株式", "6501", "日立", "特定", "100", "株", "4750", "円"],
        ]))
        monkeypatch.setattr(portfolio_routes.csv_import, "find_unimported_csvs",
                            lambda *a, **k: [str(src)])
        client = csv_import_app.test_client()

        resp = client.post("/portfolio/csv-import/quick")

        assert resp.status_code == 200
        assert 'action="/portfolio/csv-import/apply"' in resp.data.decode()
        # 元ファイルは消えず、コピーが tmp 側に残っている
        assert src.exists()
        copied = list((tmp_path / "csv_import_tmp").glob("*/*.csv"))
        assert [p.name for p in copied] == ["0_assetbalance(JP)_20260914_221044.csv"]


# ==================================================
# /portfolio/csv-import/bulk (issue #635)
# ==================================================
class TestPortfolioBulkImport:
    """約定・注文照会 (逆指値)・保有の一括取り込み"""

    # 保有CSV取込と同じ隔離環境を使う (継承すると親のテストが二重に走る)
    csv_import_app = TestPortfolioCsvImport.csv_import_app
    _csv_bytes = TestPortfolioCsvImport._csv_bytes

    ORDER_HEADER = ["注文番号", "状況(逆指値)", "銘柄コード・市場", "取引", "売買", "口座",
                    "逆指値条件", "注文数量[株/口]", "約定数量[株/口]"]

    @pytest.fixture
    def downloads(self, csv_import_app, tmp_path, monkeypatch):
        import stop_orders
        import webapp.routes.portfolio as portfolio_routes
        d = tmp_path / "Downloads"
        d.mkdir()
        monkeypatch.setattr(portfolio_routes.csv_import, "quick_import_source",
                            lambda *a, **k: (str(d), "テストのDownloads"))
        monkeypatch.setattr("webapp.routes.trade_history.TRADE_HISTORY_DIR", str(tmp_path / "trade_history"))
        monkeypatch.setattr(stop_orders, "STOP_ORDERS_DIR", str(tmp_path / "stop_orders"))
        monkeypatch.setattr("portfolio_review.REVIEW_DIR", str(tmp_path / "portfolio_review"))
        # 約定 (楽天) と、6501 の現物に逆指値が入った注文照会
        header = ",".join(["約定日"] + ["c%d" % i for i in range(1, 28)])
        row = ["0"] * 28
        row[0], row[2], row[6], row[7], row[10], row[11], row[16] = \
            "2026/12/01", "6501", "現物", "買付", "100", "4750", "-475000"
        (d / "tradehistory(JP)_20261203.csv").write_bytes((header + "\n" + ",".join(row) + "\n").encode("shift_jis"))
        (d / "stockorder(JP)_20261203.csv").write_bytes(self._csv_bytes([
            self.ORDER_HEADER,
            ["1", "待機中", "6501 東証", "現物", "売付", "特定",
             "市場価格が4,300円以下なら成行で執行(期間指定2027/01/14)", "100", "0"],
        ]))
        self._app = csv_import_app
        return d

    def _holdings_csv(self, d):
        (d / "assetbalance(JP)_20261203_090000.csv").write_bytes(self._csv_bytes([
            ["■ 保有商品詳細 (すべて）"],
            ["種別", "銘柄コード・ティッカー", "銘柄", "口座", "保有数量", "［単位］", "平均取得価額", "［単位］"],
            ["国内株式", "6501", "日立", "特定", "100", "株", "4750", "円"],
        ]))

    @pytest.mark.parametrize("with_holdings", [True, False])
    def test_bulk_import_imports_fills_and_checks_stop_orders(self, downloads, tmp_path, with_holdings):
        """約定を取り込み、逆指値を突き合わせ、保有があれば差分プレビュー (反映はしない)、無ければ一覧へ戻る。"""
        import portfolio_shelve as ps
        if with_holdings:
            self._holdings_csv(downloads)
        client = self._app.test_client()

        resp = client.post("/portfolio/csv-import/bulk", follow_redirects=True)
        html = resp.data.decode()

        assert len(ps.list_fills("6501")) == 1
        assert (tmp_path / "stop_orders" / "latest.json").exists()
        assert "約定: 新規 1 件 (楽天 1)" in html
        assert "注文照会: 楽天 stockorder(JP)_20261203.csv" in html
        if with_holdings:
            assert 'action="/portfolio/csv-import/apply"' in html
            # 保有反映前でも、今回の残高 CSV で突き合わせる
            assert "保有: 今回の CSV で突き合わせ 楽天/現物" in html
            assert ps.compute_merged_qty("6501") == 0
        else:
            assert "未取込の保有CSVはありません" in html

    def test_bulk_import_warns_when_order_csv_is_not_refetched(self, downloads):
        """Downloads に残った前回の注文照会を読み直しただけなら、取り直していないと出す。"""
        client = self._app.test_client()
        client.post("/portfolio/csv-import/bulk", follow_redirects=True)

        html = client.post("/portfolio/csv-import/bulk", follow_redirects=True).data.decode()

        assert "前回取り込んだもの (stockorder(JP)_20261203.csv" in html

    @pytest.mark.parametrize("basis, expected", [
        # SBI は必要なときだけ取るので、取っていなくても行を出さない
        ({"楽天/現物": "未反映の CSV a.csv", "SBI/現物": "2026-11-29 18:09"}, None),
        ({"楽天/現物": "未反映の CSV a.csv", "楽天/信用": "2026-11-30 20:59"},
         "保有: 今回取得なし 楽天/信用 (前回取込 2026-11-30 20:59)"),
    ])
    def test_summary_flags_only_rakuten_sources_not_refetched(self, basis, expected):
        from webapp.routes.portfolio import _bulk_import_summary
        check = {"counts": dict.fromkeys(("missing", "inactive_only", "short", "covered", "unconfirmed"), 0),
                 "coverage_pct": None, "expiring": 0, "strategy_unknown": [], "source_file": "s.csv",
                 "fetched_at": "2026-12-04T08:00:00", "order_reused": False, "holdings_basis": basis,
                 "items": []}

        texts = [x["text"] for x in _bulk_import_summary([], check, "", "2026-12-04")]

        assert [t for t in texts if t.startswith("保有: 今回取得なし")] == ([expected] if expected else [])

    def test_summary_lists_each_leaking_lot_with_value_to_put_margin_first(self):
        """逆指値が漏れている玉は1玉1行で、入れる値まで出す。線を割った玉は値を出さない (issue #640)。"""
        from webapp.routes.portfolio import _bulk_import_summary

        def item(code, kind, status, **kw):
            return {"code_s": code, "stock_name": "銘柄" + code, "broker": "楽天", "kind": kind,
                    "account_class": "特定", "qty": 100, "status": status, "need_qty": 100,
                    "line_broken": False, "suggested_trigger": None, "suggested_from": None, **kw}
        check = {"counts": {"missing": 2, "inactive_only": 0, "short": 1, "covered": 1, "unconfirmed": 0},
                 "coverage_pct": 50.0, "expiring": 0, "strategy_unknown": [], "source_file": "s.csv",
                 "fetched_at": "2026-12-05T08:00:00", "order_reused": False, "holdings_basis": {},
                 "items": [item("1111", "現物", "missing", suggested_trigger=950, suggested_from="損切りライン"),
                           item("2222", "信用", "short", need_qty=50, suggested_trigger=1900, suggested_from="25MA"),
                           item("3333", "信用", "missing", line_broken=True),
                           item("4444", "現物", "covered", need_qty=0)]}

        texts = [x["text"] for x in _bulk_import_summary([], check, "", "2026-12-05")
                 if x["text"].startswith("逆指値 (")]

        assert texts == [
            "逆指値 (逆指値なし): 3333 銘柄3333 楽天信用 100株 → 入れる値 線を割っている (点検の扱いに従う)",
            "逆指値 (逆指値なし): 1111 銘柄1111 楽天現物 100株 → 入れる値 100株 @950 (損切りライン)",
            "逆指値 (株数不足): 2222 銘柄2222 楽天信用 100株 → 入れる値 50株 @1,900 (25MA)",
        ]

    @pytest.mark.parametrize("filename, ok", [
        ("stockorder(JP)_20261203.csv", True),
        ("SaveFile.csv", False),
    ])
    def test_manual_stop_orders_import(self, downloads, tmp_path, filename, ok):
        """▾ の注文照会: 楽天の注文照会の名前のものだけ取り込んで突き合わせる。"""
        data = {"csv_file": (io.BytesIO((downloads / "stockorder(JP)_20261203.csv").read_bytes()), filename)}
        html = self._app.test_client().post(
            "/portfolio/stop-orders/import", data=data,
            content_type="multipart/form-data", follow_redirects=True).data.decode()

        assert (tmp_path / "stop_orders" / "latest.json").exists() is ok
        assert ("逆指値: カバー率" in html) is ok


    @pytest.mark.parametrize("fetched, expected", [
        ({"ok": True, "files": ["assetbalance(JP)_20261203_090000.csv"], "failed_step": None, "error": None},
         "自動取得: 1 ファイル"),
        ({"ok": False, "files": ["assetbalance(JP)_20261203_090000.csv"], "failed_step": "楽天: 注文照会",
          "error": "Timeout"}, "自動取得が「楽天: 注文照会」で止まりました"),
        ({"ok": False, "files": [], "failed_step": "楽天: ログイン待ち", "error": "Timeout"},
         "自動取得が「楽天: ログイン待ち」で止まりました"),
    ])
    def test_fetch_then_bulk_import(self, downloads, monkeypatch, fetched, expected):
        """取得の結果をサマリーの先頭に出し、落とせた分があれば差分プレビューへ、無ければ一覧へ戻る。"""
        import broker_fetch
        self._holdings_csv(downloads)
        calls = []
        monkeypatch.setattr(broker_fetch, "fetch_on_mba", lambda sbi: calls.append(sbi) or fetched)

        html = self._app.test_client().post(
            "/portfolio/csv-import/fetch", data={"sbi": "1"}, follow_redirects=True).data.decode()

        assert calls == [True]
        assert expected in html
        assert ('action="/portfolio/csv-import/apply"' in html) is bool(fetched["files"])  # issue #636


# ==================================================
# /portfolio/themes (issue #282)
# ==================================================
class TestPortfolioThemes:
    """テーママスター編集画面の smoke テスト"""

    @pytest.fixture
    def themes_app(self, db_path, tmp_path, monkeypatch):
        import portfolio_shelve as ps
        portfolio_db = str(tmp_path / "test_portfolio_shelve")
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)
        # 編集対象の銘柄を登録する
        ps.add_to_watch("3496", db_path=portfolio_db)
        ps.create_theme("半導体", "test", db_path=portfolio_db)

        app = create_app()
        app.config["TESTING"] = True
        return app, portfolio_db

    def test_index_returns_200(self, themes_app):
        app, _ = themes_app
        client = app.test_client()
        resp = client.get("/portfolio/themes")
        assert resp.status_code == 200
        assert "半導体" in resp.data.decode()

    def test_create_and_delete_roundtrip(self, themes_app):
        import portfolio_shelve as ps
        app, portfolio_db = themes_app
        client = app.test_client()
        # 作成
        resp = client.post(
            "/portfolio/themes/create",
            data={"name": "防衛", "description": "防衛関連"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert ps.get_theme("防衛", db_path=portfolio_db) is not None
        # 削除
        resp = client.post(
            "/portfolio/themes/防衛/delete", follow_redirects=False
        )
        assert resp.status_code == 302
        assert ps.get_theme("防衛", db_path=portfolio_db) is None

    def test_update_renames(self, themes_app):
        import portfolio_shelve as ps
        app, portfolio_db = themes_app
        client = app.test_client()
        resp = client.post(
            "/portfolio/themes/半導体/update",
            data={"name": "セミコン", "description": "renamed"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert ps.get_theme("半導体", db_path=portfolio_db) is None
        assert ps.get_theme("セミコン", db_path=portfolio_db)["description"] == "renamed"


class TestPortfolioThemeSummary:
    """セクター別 RSスコア サマリー画面の smoke テスト (issue #283)"""

    @pytest.fixture
    def summary_app(self, db_path, tmp_path, monkeypatch):
        import portfolio_shelve as ps
        portfolio_db = str(tmp_path / "test_portfolio_shelve")
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)
        # セクター付きで 1 件登録 (集計対象になる)
        memo = ps.create_memo(gyoutai_themes=["半導体"])
        ps.add_to_watch("3496", memo=memo, db_path=portfolio_db)

        app = create_app()
        app.config["TESTING"] = True
        return app

    @pytest.mark.parametrize("url", [
        "/portfolio/themes/summary",
        "/portfolio/themes/summary?sort=momentum",
        "/portfolio/themes/summary?sort=dev_1d",
        "/portfolio/themes/summary?sort=dev_a",
        "/portfolio/themes/summary?sort=dev_b",
    ])
    def test_summary_returns_200(self, summary_app, url):
        client = summary_app.test_client()
        resp = client.get(url)
        assert resp.status_code == 200
        html = resp.data.decode()
        assert "セクター別 RSスコア サマリー" in html
        assert "半導体" in html

    def test_rotation_chart_shown(self, summary_app, monkeypatch):
        """順位と TMF がそろうと表の上に4区分の図が出る (issue #616)。"""
        import make_market_db
        from webapp import helpers
        monkeypatch.setattr(helpers, "_bulk_get_stock_data",
                            lambda codes: {c: {"chg_26w": 1.2, "tmf": 60.0} for c in codes})
        monkeypatch.setattr(make_market_db, "get_market_db", lambda: {"topix": {"chg_26w": 1.0}})
        html = summary_app.test_client().get("/portfolio/themes/summary").data.decode()
        assert 'class="sector-rotation"' in html
        assert "RS強・買い優勢" in html


class TestChatLinkRoutes:
    """issue #265: 外部チャットリンク AJAX ルート"""

    def test_add_update_delete_flow(self, client, db_path):
        """追加 → 更新 → 削除の一連と永続化を検証"""
        # 追加 (201, links に1件)
        resp = client.post("/stock/3496/chat_link",
                           data={"label": "ChatGPT", "url": "https://chat.example/a"})
        assert resp.status_code == 201
        assert resp.get_json()["links"] == [
            {"label": "ChatGPT", "url": "https://chat.example/a"}
        ]
        # 永続化確認
        assert rs.get_research_record("3496", db_path=db_path)["chat_links"] == [
            {"label": "ChatGPT", "url": "https://chat.example/a"}
        ]
        # 更新 (200, index 0 を上書き)
        resp = client.post("/stock/3496/chat_link/0",
                           data={"label": "Claude", "url": "https://claude.example/b"})
        assert resp.status_code == 200
        assert resp.get_json()["links"] == [
            {"label": "Claude", "url": "https://claude.example/b"}
        ]
        # 削除 (200, 空に戻る)
        resp = client.post("/stock/3496/chat_link/0/delete")
        assert resp.status_code == 200
        assert resp.get_json()["links"] == []
        assert rs.get_research_record("3496", db_path=db_path)["chat_links"] == []

    @pytest.mark.parametrize("path, data, status", [
        # 不正 URL (http/https 以外) → 400
        ("/stock/3496/chat_link", {"label": "x", "url": "ftp://x"}, 400),
        ("/stock/3496/chat_link", {"label": "x", "url": ""}, 400),
        # 未登録銘柄 → 404
        ("/stock/9999/chat_link", {"label": "x", "url": "https://x.example"}, 404),
        # index 範囲外 (chat_links 空なので 0 も範囲外) → 400
        ("/stock/3496/chat_link/5", {"label": "x", "url": "https://x.example"}, 400),
        ("/stock/3496/chat_link/5/delete", {}, 400),
    ])
    def test_error_cases(self, client, path, data, status):
        resp = client.post(path, data=data)
        assert resp.status_code == status
        assert resp.get_json()["ok"] is False


class TestIrQaRoutes:
    """issue #436: IR問い合わせ回答 AJAX ルート"""

    def test_add_update_delete_flow(self, client, db_path):
        """追加 → 更新 → 削除の一連と永続化を検証 (更新・削除は id 指定)"""
        resp = client.post("/stock/3496/ir_qa",
                           data={"answered_at": "2026/08/20", "body": "増産は順調"})
        assert resp.status_code == 201
        entries = resp.get_json()["entries"]
        assert len(entries) == 1
        entry_id = entries[0]["id"]
        assert entries[0]["answered_at"] == "2026/08/20"
        assert "増産は順調" in entries[0]["body"]
        # 永続化確認
        saved = rs.get_research_record("3496", db_path=db_path)["ir_qa"]
        assert [e["id"] for e in saved] == [entry_id]

        # 更新 (id 指定で本文が差し替わり、id は不変)
        resp = client.post(f"/stock/3496/ir_qa/{entry_id}",
                           data={"answered_at": "2026/08/21", "body": "計画を上方修正"})
        assert resp.status_code == 200
        updated = resp.get_json()["entries"][0]
        assert updated["id"] == entry_id
        assert updated["answered_at"] == "2026/08/21"
        assert "計画を上方修正" in updated["body"]

        # 削除
        resp = client.post(f"/stock/3496/ir_qa/{entry_id}/delete")
        assert resp.status_code == 200
        assert resp.get_json()["entries"] == []
        assert rs.get_research_record("3496", db_path=db_path)["ir_qa"] == []

    @pytest.mark.parametrize("path, data, status", [
        # 日付形式不正 → 400
        ("/stock/3496/ir_qa", {"answered_at": "2026-08-20", "body": "x"}, 400),
        # 本文が空 → 400
        ("/stock/3496/ir_qa", {"answered_at": "2026/08/20", "body": "  "}, 400),
        # 未登録銘柄 → 404
        ("/stock/9999/ir_qa", {"answered_at": "2026/08/20", "body": "x"}, 404),
        # 該当 id 無し → 404
        ("/stock/3496/ir_qa/deadbeef", {"answered_at": "2026/08/20", "body": "x"}, 404),
        ("/stock/3496/ir_qa/deadbeef/delete", {}, 404),
    ])
    def test_error_cases(self, client, path, data, status):
        resp = client.post(path, data=data)
        assert resp.status_code == status
        assert resp.get_json()["ok"] is False

    def test_add_at_limit_returns_409(self, client, db_path):
        """上限到達後の追加は 409 で拒否し、既存を消さない (切り捨てない)。"""
        import research_shelve as rs

        for i in range(1, rs.IR_QA_MAX + 1):
            resp = client.post("/stock/3496/ir_qa",
                               data={"answered_at": f"2026/01/{i:02d}",
                                     "body": f"回答{i}"})
            assert resp.status_code == 201

        resp = client.post("/stock/3496/ir_qa",
                           data={"answered_at": "2025/12/31", "body": "溢れる回答"})
        assert resp.status_code == 409
        assert resp.get_json()["ok"] is False
        saved = rs.get_research_record("3496", db_path=db_path)["ir_qa"]
        assert len(saved) == rs.IR_QA_MAX
        assert "溢れる回答" not in [e["body"] for e in saved]


class TestSuggestThemes:
    """issue #297: POST /stock/<code_s>/suggest_themes (LLM セクター提案)。

    claude -p は呼ばず theme_suggest.suggest_gyoutai_themes をモックして、
    エンドポイントのガード分岐 (設定済み409・事業テキスト空・正常提案) を検証する。
    """

    @pytest.fixture
    def suggest_app(self, db_path, tmp_path, monkeypatch):
        import portfolio_shelve as ps
        portfolio_db = str(tmp_path / "test_portfolio_shelve")
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)

        # 事業テキストあり銘柄 (overview + shikiho_comments)
        rec = rs.create_research_record(
            "3496", "アズーム", overall_rating="A",
            overview="駐車場サブリース", shikiho_comments=["最高益"],
        )
        rs.upsert_research_record(rec, db_path=db_path)
        # 事業テキスト空銘柄
        rec_empty = rs.create_research_record("1234", "空テスト", overall_rating="B")
        rs.upsert_research_record(rec_empty, db_path=db_path)
        # テーママスター登録
        ps.create_theme("不動産", db_path=portfolio_db)
        ps.create_theme("AI", db_path=portfolio_db)
        # 3496 を 3監 で登録 (テーマ未設定)
        ps.add_to_watch("3496", reason="テスト", db_path=portfolio_db)
        ps.add_to_watch("1234", reason="テスト", db_path=portfolio_db)

        app = create_app()
        app.config["TESTING"] = True
        return app

    def test_suggest_returns_confidence_buckets(self, suggest_app, monkeypatch):
        """事業テキスト・マスターありで {preset, low, new} 形式が返る"""
        monkeypatch.setattr(
            "webapp.routes.memo.theme_suggest.suggest_gyoutai_themes",
            lambda business_text, theme_names: {
                "preset": [{"name": "不動産", "confidence": 80}],
                "low": [{"name": "AI", "confidence": 40}],
                "new": [{"name": "認証ソリューション", "confidence": 75, "reason": "..."}],
            },
        )
        resp = suggest_app.test_client().post("/stock/3496/suggest_themes")
        assert resp.status_code == 200
        json = resp.get_json()
        assert json["ok"] is True
        assert json["preset"] == [{"name": "不動産", "confidence": 80}]
        assert json["low"] == [{"name": "AI", "confidence": 40}]
        assert json["new"][0]["name"] == "認証ソリューション"

    def test_suggest_empty_business_text(self, suggest_app):
        """事業テキスト空銘柄は LLM を呼ばず空の buckets + reason を返す"""
        resp = suggest_app.test_client().post("/stock/1234/suggest_themes")
        assert resp.status_code == 200
        assert resp.get_json() == {
            "ok": True, "preset": [], "low": [], "new": [],
            "reason": "no_business_text",
        }

    def test_suggest_rejects_already_set(self, suggest_app):
        """セクター設定済み銘柄は 409 で拒否 (サーバー側ガード)"""
        import portfolio_shelve as ps
        ps.update_memo("3496", {"gyoutai_themes": ["不動産"]})
        resp = suggest_app.test_client().post("/stock/3496/suggest_themes")
        assert resp.status_code == 409


# ==================================================
# /portfolio/shikiho (issue #313)
# ==================================================
class TestPortfolioShikihoRoute:
    """四季報順次更新ページ (一覧ルート + 軽量 data エンドポイント) の統合テスト"""

    @pytest.fixture
    def shikiho_app(self, db_path, tmp_path, monkeypatch):
        import portfolio_shelve as ps
        portfolio_db = str(tmp_path / "test_portfolio_shelve")
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", db_path)
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)

        period = rs.current_shikiho_period()
        # 3496: 今号コメントあり (=入力済み)。9999: research 未登録 (portfolio のみ)。
        rec = rs.create_research_record(
            "3496", "アズーム", overall_rating="A",
            overview="駐車場サブリース",
            shikiho_comments=[
                {"period": "25.12", "comment": "旧号コメント"},
                {"period": period, "comment": "今号コメント"},
            ],
        )
        rs.upsert_research_record(rec, db_path=db_path)
        # _parse_status_filter は status 未指定時に保有 (1保) をデフォルトにするため、
        # charts() と同じく ?status= (空="すべて") を付けてテストする。両銘柄は 3監 のまま。
        ps.add_to_watch("3496", reason="テスト", db_path=portfolio_db)
        # 9999 は research 未登録のまま portfolio にだけ置きたい。add_to_watch は
        # research レコードを自動作成するようになったため (イナゴ元の保存先確保)、
        # ここでは upsert_record で直接書き込んで「未登録」状態を作る。
        ps.upsert_record(ps.create_record("9999", status="3監"), db_path=portfolio_db)

        app = create_app()
        app.config["TESTING"] = True
        return app

    def test_shikiho_page_renders_with_progress(self, shikiho_app):
        period = rs.current_shikiho_period()
        resp = shikiho_app.test_client().get("/portfolio/shikiho?status=")
        html = resp.data.decode()
        assert resp.status_code == 200
        assert period in html  # 今号 period 表示
        # research 登録済みの 3496 は対象、未登録の 9999 は除外される
        assert "3496" in html
        # done_count=1 (3496 が今号入力済み)、total=1 (9999 除外)
        assert '<span id="done-count">1</span> / 1' in html
        assert 'id="filter-todo">' in html
        html = shikiho_app.test_client().get("/portfolio/shikiho?status=&todo=1").data.decode()
        assert 'id="filter-todo" checked>' in html

    def test_shikiho_data_returns_overview_and_comments(self, shikiho_app):
        period = rs.current_shikiho_period()
        resp = shikiho_app.test_client().get("/portfolio/shikiho/3496/data")
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["ok"] is True
        assert body["overview"] == "駐車場サブリース"
        # 降順 (新しい period が先頭)
        assert body["shikiho_comments"][0]["period"] == period

    def test_shikiho_data_404_for_unregistered(self, shikiho_app):
        resp = shikiho_app.test_client().get("/portfolio/shikiho/9999/data")
        assert resp.status_code == 404
        assert resp.get_json()["ok"] is False


class TestDevRoute:
    """開発ページと日次バッチのブラウザ実行 (issue #321)"""

    @pytest.fixture
    def dev(self, tmp_path, monkeypatch):
        from webapp.routes import dev
        monkeypatch.setattr(dev, "_STATUS_JSON", tmp_path / "cron_status.json")
        monkeypatch.setattr(dev, "_CRON_LOG", tmp_path / "cron.log")
        monkeypatch.setattr(dev, "_LOCK_FILE", tmp_path / "cron.lock")
        return dev

    def test_pages_and_portal_link(self, client, dev):
        html = client.get("/dev").get_data(as_text=True)
        assert 'id="cron-run-btn"' in html
        assert dev._STARTUP_VERSION["commit"] in html
        assert "KSKInvestSystem/pulls" in html
        top = client.get("/").get_data(as_text=True)
        assert 'href="/dev"' in top
        assert "KSKInvestSystem/pulls" not in top

    def test_run_spawns_cron(self, client, dev, monkeypatch):
        calls = []

        class FakeProc:
            pid = 4242

            def wait(self):
                return 0

        def fake_popen(args, **kwargs):
            calls.append((args, kwargs))
            return FakeProc()

        monkeypatch.setattr(dev.subprocess, "Popen", fake_popen)
        monkeypatch.setenv("FLASK_SECRET_KEY", "secret")
        resp = client.post("/dev/cron/run")
        assert resp.status_code == 202
        (args, kwargs), = calls
        assert args[-1].endswith("shintakane_cron.sh")
        assert kwargs["env"]["SHINTAKANE_WEB_TRIGGER"] == "1"
        assert "FLASK_SECRET_KEY" not in kwargs["env"]
        assert kwargs["start_new_session"] is True
        # マーカーはスクリプトが書く。WebApp が書くと即終了した子の最終状態を上書きしうる
        assert not dev._STATUS_JSON.exists()

    def test_run_rejects_while_running(self, client, dev, monkeypatch):
        dev._LOCK_FILE.write_text(f"{os.getpid()}\n")
        monkeypatch.setattr(dev.subprocess, "Popen", lambda *a, **k: pytest.fail("起動してはいけない"))
        assert client.post("/dev/cron/run").status_code == 409

    @pytest.mark.parametrize("marker, lock_alive, expected", [
        ({"state": "running"}, True, "running"),
        # ロック取得直後でマーカーがまだ前回分
        ({"state": "done", "exit_code": 0}, True, "running"),
        ({"state": "running"}, False, "interrupted"),
        ({"state": "done", "exit_code": 0}, False, "done"),
        ({"state": "failed", "exit_code": 1}, False, "failed"),
        (None, False, "none"),
    ])
    def test_status(self, client, dev, marker, lock_alive, expected):
        if marker is not None:
            dev._STATUS_JSON.write_text(json.dumps(marker))
        if lock_alive:
            dev._LOCK_FILE.write_text(f"{os.getpid()}\n")
        dev._CRON_LOG.write_text("".join(f"line{i}\n" for i in range(250)))
        body = client.get("/dev/cron/status").get_json()
        assert body["state"] == expected
        lines = body["log_tail"].splitlines()
        assert len(lines) == 200 and lines[0] == "line50" and lines[-1] == "line249"

    @pytest.mark.parametrize("marker, lock_alive, expected", [
        ({"state": "failed", "exit_code": 1}, False, True),
        ({"state": "running"}, False, True),  # 中断
        ({"state": "failed", "exit_code": 1}, True, False),  # 再実行中は前回の失敗を出さない
        ({"state": "done", "exit_code": 0}, False, False),
        (None, False, False),
    ])
    def test_nav_alert(self, client, dev, marker, lock_alive, expected):
        if marker is not None:
            dev._STATUS_JSON.write_text(json.dumps(marker))
        if lock_alive:
            dev._LOCK_FILE.write_text(f"{os.getpid()}\n")
        html = client.get("/").get_data(as_text=True)
        assert ('class="nav-alert"' in html) is expected

    # heads = (WebApp 起動時の HEAD, pull 前の HEAD, pull 後の HEAD)
    @pytest.mark.parametrize("env, running, heads, changed, pull_rc, expected_code, web, tunnel", [
        (None, False, ("a", "a", "b"), "scripts/stock_ratings.py", 0, 403, False, False),
        ("production", True, ("a", "a", "b"), "scripts/stock_ratings.py", 0, 409, False, False),
        ("production", False, ("a", "a", "b"), "scripts/stock_ratings.py", 0, 200, True, True),
        ("production", False, ("a", "a", "b"), "", 0, 200, True, False),
        # SSH 等で pull 済み: WebApp だけが古くても tunnel の版は推測しない
        ("production", False, ("a", "b", "b"), "", 0, 200, True, False),
        ("production", False, ("a", "a", "a"), "", 0, 200, False, False),
        ("production", False, ("a", "a", "b"), "scripts/mcp/shikiho_server.py", 1, 500, False, False),
        ("production", False, ("b", "a", "b"), "scripts/ir_docs.py", 0, 200, False, True),
    ])
    def test_deploy(self, client, dev, monkeypatch, env, running, heads, changed, pull_rc,
                    expected_code, web, tunnel):
        if env:
            monkeypatch.setenv("SHINTAKANE_ENV", env)
        else:
            monkeypatch.delenv("SHINTAKANE_ENV", raising=False)
        if running:
            dev._LOCK_FILE.write_text(f"{os.getpid()}\n")
        startup, before, after = heads
        monkeypatch.setattr(dev, "_STARTUP_HEAD", startup)
        rev = iter([before, after])
        git_calls = []

        def fake_run(args, **kwargs):
            git_calls.append(args)
            if args[1] == "rev-parse":
                return subprocess.CompletedProcess(args, 0, stdout=next(rev) + "\n", stderr="")
            if args[1] == "diff":
                assert args[2:] == ["--name-only", before, after, "--", "scripts/"]
                return subprocess.CompletedProcess(args, 0, stdout=changed, stderr="")
            if pull_rc:
                raise subprocess.CalledProcessError(pull_rc, args, output="", stderr="pull失敗")
            return subprocess.CompletedProcess(args, 0, stdout="pulled", stderr="")

        popen_calls = []
        monkeypatch.setattr(dev.subprocess, "run", fake_run)
        monkeypatch.setattr(dev.subprocess, "Popen", lambda args, **k: popen_calls.append((args, k)))
        resp = client.post("/dev/deploy")
        assert resp.status_code == expected_code
        assert bool(git_calls) == (expected_code not in (403, 409))
        assert len(popen_calls) == int(web or tunnel)
        if expected_code == 200:
            assert resp.get_json()["restarting"] is web
            assert resp.get_json()["tunnel_restarting"] is tunnel
        if popen_calls:
            args, kwargs = popen_calls[0]
            assert kwargs["start_new_session"] is True
            assert (dev._WEBAPP_LABEL in args[-1]) is web
            assert (dev._TUNNEL_LABEL in args[-1]) is tunnel
            assert args[-1].startswith("sleep 1;")

    @pytest.mark.parametrize("failure", ["before", "after", "diff", "timeout", "spawn"])
    def test_deploy_reports_failures(self, client, dev, monkeypatch, failure):
        monkeypatch.setenv("SHINTAKANE_ENV", "production")
        monkeypatch.setattr(dev, "_STARTUP_HEAD", "a")
        rev_count = 0

        def fake_git(*args, **kwargs):
            nonlocal rev_count
            if args[0] == "rev-parse":
                rev_count += 1
                if failure == ("before" if rev_count == 1 else "after"):
                    raise subprocess.CalledProcessError(1, ["git", *args], stderr="HEAD取得失敗")
                output = "a" if rev_count == 1 else "b"
            elif args[0] == "diff":
                if failure == "diff":
                    raise subprocess.CalledProcessError(1, ["git", *args], stderr="差分取得失敗")
                output = "scripts/stock_ratings.py"
            else:
                if failure == "timeout":
                    raise subprocess.TimeoutExpired(["git", *args], 60)
                output = "pulled"
            return subprocess.CompletedProcess(args, 0, stdout=output, stderr="")

        def fake_popen(*args, **kwargs):
            if failure == "spawn":
                raise OSError("再起動予約失敗")
            pytest.fail("git 処理失敗時に再起動を予約してはいけない")

        monkeypatch.setattr(dev, "_git", fake_git)
        monkeypatch.setattr(dev.subprocess, "Popen", fake_popen)
        response = client.post("/dev/deploy")
        assert response.status_code == 500
        assert response.get_json()["status"] == "failed"
        assert response.get_json()["output"]
