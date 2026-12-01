"""売買履歴ページ (issue #351, #357) ルートテスト。"""

import os
from datetime import datetime, timedelta

import pytest
import portfolio_shelve as ps
import research_shelve as rs
from webapp import create_app


@pytest.fixture
def app(tmp_path, monkeypatch):
    portfolio_db = str(tmp_path / "portfolio")
    stocks_db = str(tmp_path / "stocks")
    research_db = str(tmp_path / "research")

    monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
    monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)
    monkeypatch.setattr("db_shelve.STOCKS_SHELVE", stocks_db)
    monkeypatch.setattr("webapp.helpers.STOCKS_SHELVE", stocks_db)
    monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", research_db)
    monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", research_db)
    monkeypatch.setattr("portfolio_shelve.DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        "portfolio_shelve._fetch_price_proxy",
        lambda code_s, timestamp: {"3496": 1234, "6324": 5678}.get(code_s),
    )

    # 銘柄 3496: 3監 → 1保（未売却）
    rec = rs.create_research_record("3496", "アズーム", overall_rating="A")
    rs.upsert_research_record(rec, db_path=research_db)
    ps.add_to_watch("3496", reason="初回監視", db_path=portfolio_db)
    ps.transition_status("3496", "1保", reason="ブレイク確認", db_path=portfolio_db)

    # 銘柄 6324: 3監 → 1保 → 売却（2準）
    rec2 = rs.create_research_record("6324", "ダイフク", overall_rating="B")
    rs.upsert_research_record(rec2, db_path=research_db)
    ps.add_to_watch("6324", db_path=portfolio_db)
    ps.transition_status("6324", "1保", reason="GARP確認", db_path=portfolio_db)
    ps.transition_status("6324", "2準", reason="目標達成", db_path=portfolio_db)

    app = create_app()
    app.config["TESTING"] = True
    return app


@pytest.fixture
def client(app):
    return app.test_client()


class TestTradeHistoryPage:
    def test_page_returns_200(self, client):
        """/trade-history が 200 を返す。"""
        assert client.get("/trade-history").status_code == 200

    def test_transfer_only_episodes_omit_chart_until_market_sale(self, client):
        """信用新規→現引と振替直後の現物には出さず、実売却した現物には出す。"""
        from webapp.trade_episodes import build_fill_episodes

        for day, side, kind, key in [
            ("2026-11-30", "buy", "信用新規", "open"),
            ("2026-12-01", "buy", "現引", "transfer"),
        ]:
            ps.append_fill(ps.create_fill("7047", trade_date=day, side=side, qty=400,
                                          price=1168.0, amount=467200, trade_kind=kind,
                                          broker="楽天", dedup_key=key))
        episodes = {ep["kind"]: ep["episode_key"] for ep in build_fill_episodes()}
        assert set(episodes) == {"信用", "現物"}
        page = client.get("/trade-history").get_data(as_text=True)
        assert "現引→現物" in page
        assert 'class="ep-chart-box"' not in page
        for key in episodes.values():
            assert client.get("/trade-history/chart", query_string={"episode_key": key}).status_code == 204

        ps.append_fill(ps.create_fill("7047", trade_date="2026-12-02", side="sell", qty=400,
                                      price=1200.0, amount=480000, trade_kind="現物",
                                      broker="楽天", dedup_key="sell"))
        page = client.get("/trade-history").get_data(as_text=True)
        assert f'class="ep-chart-box" data-episode-key="{episodes["信用"]}"' not in page
        assert f'class="ep-chart-box" data-episode-key="{episodes["現物"]}"' in page
        assert client.get("/trade-history/chart",
                          query_string={"episode_key": episodes["現物"]}).status_code == 200

    def test_column_headers_shown(self, client):
        """アクションログタブの種類・日付・株数・株価・理由ヘッダが表示される。

        振り返りメモ列はアクションログ側から撤去し売買履歴タブへ一本化した
        (issue #387 Phase2)。
        """
        html = client.get("/trade-history").data.decode()
        actions = html.split('id="tab-actions"')[1]
        assert "種類" in actions
        assert "日付" in actions
        assert "株数" in actions
        assert "株価" in actions
        assert "理由" in actions
        assert "<th>振り返りメモ</th>" not in actions  # アクションログの列は撤去

    def test_price_proxy_column_shown(self, client):
        """保有・売却イベント日の終値プロキシが株価列に表示される。"""
        html = client.get("/trade-history").data.decode()
        assert "1,234" in html
        assert "5,678" in html

    def test_unsold_episode_shown(self, client):
        """未売却エピソード（3496）が保有サブ行で表示される。"""
        html = client.get("/trade-history").data.decode()
        assert "3496" in html
        assert "ブレイク確認" in html
        assert "保有" in html

    def test_sold_episode_subrows(self, client):
        """売却済みエピソード（6324）は保有・売却の2サブ行が出る。"""
        html = client.get("/trade-history").data.decode()
        assert "6324" in html
        assert "GARP確認" in html
        assert "目標達成" in html
        assert "売却" in html

    def test_two_tabs_present(self, client):
        """売買履歴タブとアクションログタブの両方が1ページに存在する (issue #387)。"""
        html = client.get("/trade-history").data.decode()
        assert 'data-tab="tab-fills"' in html
        assert 'data-tab="tab-actions"' in html
        assert 'id="tab-fills"' in html
        assert 'id="tab-actions"' in html

    def test_fill_does_not_override_action_log_price(self, app, client):
        """fill があってもアクションログ側は price_proxy のまま (突合撤去、issue #387)。

        6324 に実約定 fill (6,990/7,810) を足しても、アクションログタブのエピソードは
        proxy (5,678) を表示し続ける。fill による上書きは行われない。
        """
        with app.app_context():
            ps.append_fill(ps.create_fill("6324", trade_date="2026-06-10", side="buy", qty=300,
                                          price=6990.0, amount=-2097000, trade_kind="信用新規",
                                          dedup_key="th-buy"))
            ps.append_fill(ps.create_fill("6324", trade_date="2026-06-20", side="sell", qty=300,
                                          price=7810.0, amount=2343000, trade_kind="信用返済",
                                          dedup_key="th-sell"))

        html = client.get("/trade-history").data.decode()
        actions = html.split('id="tab-actions"')[1]
        # アクションログタブでは proxy が維持される
        assert "5,678" in actions

    def test_fill_episode_listed_in_fills_tab(self, app, client):
        """fill が建玉ラウンドのエピソードとして売買履歴タブに表示され、実現損益が出る (Phase4b)。

        現物買100@1234 → 売50@1500 + 売50@1510 で 1 現物ラウンドが閉じる。
        平均取得単価1234, 実現 = (1500-1234)*50 + (1510-1234)*50 = 13300 + 13800 = 27100。
        """
        with app.app_context():
            ps.append_fill(ps.create_fill("3496", trade_date="2026-06-15", side="buy", qty=100,
                                          price=1234.0, amount=-123400, trade_kind="現物",
                                          dedup_key="tf-a"))
            ps.append_fill(ps.create_fill("3496", trade_date="2026-06-18", side="sell", qty=50,
                                          price=1500.0, amount=75000, trade_kind="現物",
                                          dedup_key="tf-b1"))
            ps.append_fill(ps.create_fill("3496", trade_date="2026-06-18", side="sell", qty=50,
                                          price=1510.0, amount=75500, trade_kind="現物",
                                          dedup_key="tf-b2"))

        html = client.get("/trade-history").data.decode()
        fills_tab = html.split('id="tab-fills"')[1].split('id="tab-actions"')[0]
        assert "+27,100円" in fills_tab   # 現物ラウンドの実現損益
        assert "1,234" in fills_tab       # 内訳展開の取得単価
        # issue #421: 明細は往復1行に畳まれ、列見出しは「損益率」→「リターン」
        assert "リターン" in fills_tab
        # 同日に単価違いで分けて売った往復行は1行に統合される (13,300 + 13,800)
        assert "+13,300円" not in fills_tab
        assert "+13,800円" not in fills_tab

    def test_genbutsu_and_shinyo_are_separate_episodes(self, app, client):
        """現物と信用は同一銘柄でも別エピソードになる (口座種別で分離、Phase4b)。"""
        with app.app_context():
            ps.append_fill(ps.create_fill("3496", trade_date="2026-06-15", side="buy", qty=100,
                                          price=1000.0, amount=-100000, trade_kind="現物",
                                          dedup_key="tk-genbutsu-b"))
            ps.append_fill(ps.create_fill("3496", trade_date="2026-06-20", side="sell", qty=100,
                                          price=1100.0, amount=110000, trade_kind="現物",
                                          dedup_key="tk-genbutsu-s"))
            ps.append_fill(ps.create_fill("3496", trade_date="2026-06-16", side="buy", qty=100,
                                          price=2000.0, amount=-200000, trade_kind="信用新規",
                                          dedup_key="tk-shinyo-b"))
            ps.append_fill(ps.create_fill("3496", trade_date="2026-06-21", side="sell", qty=100,
                                          price=2200.0, amount=220000, trade_kind="信用返済",
                                          tate_price=2000.0, dedup_key="tk-shinyo-s"))

        html = client.get("/trade-history").data.decode()
        fills_tab = html.split('id="tab-fills"')[1].split('id="tab-actions"')[0]
        # 現物ラウンド: (1100-1000)*100 = 10000、信用ラウンド: (2200-2000)*100 = 20000
        assert "+10,000円" in fills_tab
        assert "+20,000円" in fills_tab
        # 現物・信用の区分バッジが両方出る
        assert "現物" in fills_tab
        assert "信用" in fills_tab

    def test_fill_summary_on_fills_tab(self, app, client):
        """成績サマリー (勝率/ペイオフ) が売買履歴タブに表示される (Phase4b で fill 側へ一本化)。"""
        with app.app_context():
            ps.append_fill(ps.create_fill("3496", trade_date="2026-06-15", side="buy", qty=100,
                                          price=1000.0, amount=-100000, trade_kind="現物",
                                          dedup_key="sm-b"))
            ps.append_fill(ps.create_fill("3496", trade_date="2026-06-20", side="sell", qty=100,
                                          price=1200.0, amount=120000, trade_kind="現物",
                                          dedup_key="sm-s"))
        html = client.get("/trade-history").data.decode()
        fills_tab = html.split('id="tab-fills"')[1].split('id="tab-actions"')[0]
        assert "勝率" in fills_tab
        assert "ペイオフレシオ" in fills_tab

    def test_fill_summary_split_by_year(self, app, client):
        """成績サマリーが決済年ごとに分かれ、年セレクタで選べる。

        年は last_trade_date (= 手仕舞い日) の年。2025年決済 +10,000円 /
        2026年決済 +20,000円 が別々のサマリーとして描画され、初期表示は今年
        (テストの app fixture は 2026年基準) が選択されている。
        """
        with app.app_context():
            # 2025年に決済したラウンド (+10,000円)
            ps.append_fill(ps.create_fill("3496", trade_date="2025-06-15", side="buy", qty=100,
                                          price=1000.0, amount=-100000, trade_kind="現物",
                                          dedup_key="y25-b"))
            ps.append_fill(ps.create_fill("3496", trade_date="2025-06-20", side="sell", qty=100,
                                          price=1100.0, amount=110000, trade_kind="現物",
                                          dedup_key="y25-s"))
            # 2026年に決済したラウンド (+20,000円)
            ps.append_fill(ps.create_fill("6324", trade_date="2026-06-15", side="buy", qty=100,
                                          price=2000.0, amount=-200000, trade_kind="現物",
                                          dedup_key="y26-b"))
            ps.append_fill(ps.create_fill("6324", trade_date="2026-06-20", side="sell", qty=100,
                                          price=2200.0, amount=220000, trade_kind="現物",
                                          dedup_key="y26-s"))
        html = client.get("/trade-history").data.decode()
        fills_tab = html.split('id="tab-fills"')[1].split('id="tab-actions"')[0]
        # 両年が選択肢に出る。初期選択は今年 (2026)
        assert '<option value="2025"' in fills_tab
        assert '<option value="2026" selected>' in fills_tab
        # 年ごとに独立したサマリーブロックが描画される (エピソード単位/銘柄単位で各1つ)
        assert fills_tab.count('data-year="2025"') == 2
        assert fills_tab.count('data-year="2026"') == 2
        # 実現損益は通算 (+30,000円) ではなく年ごとに分かれる。
        # issue #419 の戦略別ビューは全期間集計なので通算値を持つ。ここで見たいのは
        # 「年サマリーが通算になっていないこと」なので、戦略別ビューを除いて判定する。
        year_summary_area = fills_tab.split('id="th-view-strategy"')[0]
        assert "+10,000円" in year_summary_area
        assert "+20,000円" in year_summary_area
        assert "+30,000円" not in year_summary_area

    def test_both_episode_and_stock_views_rendered(self, app, client):
        """issue #391: エピソード単位/銘柄単位を両方サーバがレンダリングする (CSSでの出し分け)。"""
        with app.app_context():
            ps.append_fill(ps.create_fill("3496", trade_date="2026-06-15", side="buy", qty=100,
                                          price=1000.0, amount=-100000, trade_kind="現物",
                                          dedup_key="bv-b"))
            ps.append_fill(ps.create_fill("3496", trade_date="2026-06-20", side="sell", qty=100,
                                          price=1200.0, amount=120000, trade_kind="現物",
                                          dedup_key="bv-s"))
        html = client.get("/trade-history").data.decode()
        fills_tab = html.split('id="tab-fills"')[1].split('id="tab-actions"')[0]
        assert 'class="th-ep-row"' in fills_tab
        assert 'class="th-stock-row"' in fills_tab
        assert 'id="th-view-episode"' in fills_tab
        assert 'id="th-view-stock"' in fills_tab

    def test_action_log_summary_removed(self, client):
        """旧 price_proxy 成績サマリーはアクションログタブから撤去された (Phase4b)。"""
        html = client.get("/trade-history").data.decode()
        actions = html.split('id="tab-actions"')[1]
        # 成績サマリー・実現損益は売買履歴タブへ一本化。アクションログ側は判断の記録のみ
        assert "終値プロキシによる概算" not in actions
        assert "一本化" in actions  # 導線の説明文

    def test_fills_tab_shown_without_episodes(self, tmp_path, monkeypatch):
        """action_log が空でも売買履歴タブに fill エピソードが表示される (issue #387)。"""
        portfolio_db = str(tmp_path / "pf_um")
        stocks_db = str(tmp_path / "st_um")
        research_db = str(tmp_path / "rs_um")
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("db_shelve.STOCKS_SHELVE", stocks_db)
        monkeypatch.setattr("webapp.helpers.STOCKS_SHELVE", stocks_db)
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", research_db)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", research_db)
        monkeypatch.setattr("portfolio_shelve.DATA_DIR", str(tmp_path))
        ps.append_fill(ps.create_fill("6324", trade_date="2026-06-10", side="buy", qty=100,
                                      price=5000.0, amount=-500000, trade_kind="信用新規",
                                      dedup_key="tf-noep"), db_path=portfolio_db)
        app2 = create_app()
        app2.config["TESTING"] = True
        html = app2.test_client().get("/trade-history").data.decode()
        assert "アクションログがありません" in html
        assert "5,000" in html  # 保有中エピソードの内訳に建単価が出る

    def test_latest_import_date_shown_per_broker(self, app, client):
        """取込済み最新約定日が証券会社別に表示され、title に最古〜最新が出る (issue #387)。"""
        with app.app_context():
            ps.append_fill(ps.create_fill("6324", trade_date="2026-01-05", side="buy", qty=100,
                                          price=6990.0, amount=-699000, trade_kind="信用新規",
                                          broker="楽天", dedup_key="li-r0"))
            ps.append_fill(ps.create_fill("6324", trade_date="2026-07-31", side="sell", qty=100,
                                          price=7100.0, amount=710000, trade_kind="信用返済",
                                          tate_price=6990.0, broker="楽天", dedup_key="li-r1"))
            ps.append_fill(ps.create_fill("6324", trade_date="2026-07-21", side="buy", qty=100,
                                          price=500.0, amount=-50000, trade_kind="信用新規",
                                          broker="SBI", dedup_key="li-s"))
        html = client.get("/trade-history").data.decode()
        fills = html.split('id="tab-fills"')[1].split('id="tab-actions"')[0]
        assert "取込済み最新" in fills
        assert "楽天 07-31" in fills
        assert "SBI 07-21" in fills
        # ツールチップに最古〜最新のフルレンジ
        assert "取込済み: 2026-01-05 〜 2026-07-31" in fills

    def test_latest_import_date_updates_after_import(self, app, client):
        """CSV取込後の再表示で最新約定日が更新される (取込のたびに再計算)。"""
        with app.app_context():
            ps.append_fill(ps.create_fill("6324", trade_date="2026-07-10", side="buy", qty=100,
                                          price=6990.0, amount=-699000, trade_kind="信用新規",
                                          broker="楽天", dedup_key="u1"))
        html1 = client.get("/trade-history").data.decode()
        assert "楽天 07-10" in html1
        # 新しい約定を追加 (取込相当) → 再表示で最新日が更新
        with app.app_context():
            ps.append_fill(ps.create_fill("6324", trade_date="2026-07-25", side="sell", qty=100,
                                          price=7100.0, amount=710000, trade_kind="信用返済",
                                          tate_price=6990.0, broker="楽天", dedup_key="u2"))
        html2 = client.get("/trade-history").data.decode()
        assert "楽天 07-25" in html2

    def test_fill_episode_has_review_memo_cell(self, app, client):
        """売買履歴タブの fill エピソード展開に振り返りメモ入力欄が出る (Phase2)。"""
        with app.app_context():
            ps.append_fill(ps.create_fill("6324", trade_date="2026-06-10", side="buy", qty=300,
                                          price=6990.0, amount=-2097000, trade_kind="信用新規",
                                          dedup_key="rm-buy"))
            ps.append_fill(ps.create_fill("6324", trade_date="2026-06-20", side="sell", qty=300,
                                          price=7810.0, amount=2343000, trade_kind="信用返済",
                                          tate_price=6990.0, dedup_key="rm-sell"))
        html = client.get("/trade-history").data.decode()
        fills = html.split('id="tab-fills"')[1].split('id="tab-actions"')[0]
        assert "data-episode-key=" in fills
        assert 'save_fill_memo' not in fills  # url_for は解決済みのURLになる
        assert "/trade-history/fill-memo" in fills

    def test_save_fill_memo(self, app, client):
        """fill エピソードの振り返りメモをエピソードキーで保存・表示できる (Phase2)。"""
        with app.app_context():
            ps.append_fill(ps.create_fill("6324", trade_date="2026-06-10", side="buy", qty=300,
                                          price=6990.0, amount=-2097000, trade_kind="信用新規",
                                          dedup_key="fm-buy"))
            ps.append_fill(ps.create_fill("6324", trade_date="2026-06-20", side="sell", qty=300,
                                          price=7810.0, amount=2343000, trade_kind="信用返済",
                                          tate_price=6990.0, dedup_key="fm-sell"))
            from webapp.trade_episodes import build_fill_episodes
            key = next(e["episode_key"] for e in build_fill_episodes() if e["code_s"] == "6324")

        resp = client.post(
            "/trade-history/fill-memo",
            data={"episode_key": key, "review_memo": "上値で薄く売り過ぎた"},
        )
        assert resp.status_code == 200
        assert resp.get_json()["ok"] is True

        html = client.get("/trade-history").data.decode()
        assert "上値で薄く売り過ぎた" in html

    def test_save_lot_strategy(self, app, client):
        """建てロットに戦略を付ける (issue #492 段階2)。エピソードと同じ値・空は上書きを消す。"""
        from webapp.trade_episodes import build_fill_episodes
        with app.app_context():
            ps.seed_trade_ideas()
            ps.append_fill(ps.create_fill("6324", trade_date="2026-06-10", side="buy", qty=300,
                                          price=6990.0, amount=-2097000, trade_kind="信用新規",
                                          dedup_key="ls-buy"))
            ps.append_fill(ps.create_fill("6324", trade_date="2026-06-20", side="sell", qty=300,
                                          price=7810.0, amount=2343000, trade_kind="信用返済",
                                          tate_date="2026-06-10", tate_price=6990.0,
                                          dedup_key="ls-sell"))
            ep = next(e for e in build_fill_episodes() if e["code_s"] == "6324")
        buy, sell = (f["seq"] for f in ep["fills"])

        def post(seq, idea):
            return client.post("/trade-history/lot-strategy", data={
                "episode_key": ep["episode_key"], "seqs": str(seq), "trade_idea": idea})

        # エピソードが未分類のうちは付けられない
        assert post(buy, "中期テーマ").status_code == 400
        ps.set_episode_strategy(ep["episode_key"], "GARP")
        # 決済側の fill には付けられない
        assert post(sell, "中期テーマ").status_code == 400

        assert post(buy, "中期テーマ").get_json() == {"ok": True, "trade_idea": "中期テーマ", "differs": True}
        assert ps.list_fill_strategies()[("6324", buy)]["trade_idea"] == "中期テーマ"
        # 6月に建てた玉に今日付けたので、後付けの印つきでバッジが出る
        assert 'class="lot-strategy-badge is-late"' in client.get("/trade-history").data.decode()

        for same in ("GARP", ""):
            post(buy, "中期テーマ")
            assert post(buy, same).get_json()["differs"] is False
            assert ps.list_fill_strategies() == {}

    def test_save_lot_match(self, app, client):
        """現物の往復行の出口を手で選ぶ。埋まっている売り・買いより前の売り・他エピソードの
        seq・信用は 400。同じロットの付け直しは受け付け、空で先入先出に戻す。"""
        from webapp.trade_episodes import build_fill_episodes
        with app.app_context():
            for i, (code, d, side, qty, kind) in enumerate([
                    ("6324", "2026-06-01", "buy", 100, "現物"), ("6324", "2026-06-05", "buy", 100, "現物"),
                    ("6324", "2026-06-10", "sell", 100, "現物"), ("6324", "2026-06-15", "buy", 100, "現物"),
                    ("6324", "2026-06-20", "sell", 200, "現物"),
                    ("3496", "2026-06-01", "buy", 100, "信用新規"), ("3496", "2026-06-10", "sell", 100, "信用返済")]):
                ps.append_fill(ps.create_fill(code, trade_date=d, side=side, qty=qty, price=1000.0,
                                              amount=100000, trade_kind=kind, dedup_key=f"lm-{i}",
                                              tate_date="2026-06-01" if kind == "信用返済" else None,
                                              tate_price=1000.0 if kind == "信用返済" else None))
            eps = build_fill_episodes()
        ep = next(e for e in eps if e["code_s"] == "6324")
        shinyo = next(e for e in eps if e["code_s"] == "3496")
        a, b, s1, c, s2 = (f["seq"] for f in ep["fills"])

        def post(buy, sell, key=ep["episode_key"]):
            return client.post("/trade-history/lot-match", data={
                "episode_key": key, "buy_seqs": str(buy), "sell_seq": "" if sell is None else str(sell)})

        assert post(b, s1).get_json() == {"ok": True}
        assert post(b, s1).status_code == 200  # 同じロットの付け直し
        assert ps.list_lot_matches() == {"6324": {b: s1}}
        assert "lot-match-mark" in client.get("/trade-history").data.decode()
        for buy, sell, key in [(a, s1, ep["episode_key"]),       # B で埋まっている
                               (c, s1, ep["episode_key"]),       # 買いより前の売り
                               (a, 9999, ep["episode_key"]),     # このエピソードに無い売り
                               (shinyo["fills"][0]["seq"], shinyo["fills"][1]["seq"],
                                shinyo["episode_key"])]:         # 信用
            assert post(buy, sell, key).status_code == 400
        assert post(b, None).get_json() == {"ok": True}
        assert ps.list_lot_matches() == {}

    def test_save_fill_memo_empty_deletes(self, app, client):
        """空文字を送るとメモが削除される (Phase2)。"""
        with app.app_context():
            ps.append_fill(ps.create_fill("6324", trade_date="2026-06-10", side="buy", qty=300,
                                          price=6990.0, amount=-2097000, trade_kind="信用新規",
                                          dedup_key="fd-buy"))
            ps.append_fill(ps.create_fill("6324", trade_date="2026-06-20", side="sell", qty=300,
                                          price=7810.0, amount=2343000, trade_kind="信用返済",
                                          tate_price=6990.0, dedup_key="fd-sell"))
            from webapp.trade_episodes import build_fill_episodes
            key = next(e["episode_key"] for e in build_fill_episodes() if e["code_s"] == "6324")
            ps.set_fill_memo(key, "消す前")
        client.post("/trade-history/fill-memo", data={"episode_key": key, "review_memo": ""})
        with app.app_context():
            assert ps.get_fill_memo(key) == ""

    def test_save_fill_memo_requires_key(self, client):
        """episode_key が空なら 400 (Phase2)。"""
        resp = client.post("/trade-history/fill-memo", data={"review_memo": "x"})
        assert resp.status_code == 400

    def test_qty_changes_subrow(self, client):
        """株数増加は「買増」サブ行として表示される。"""
        ps.update_qty("3496", 50)
        html = client.get("/trade-history").data.decode()
        assert "買増" in html

    def test_qty_decrease_subrow(self, client):
        """株数減少は「一部売却」サブ行として表示される。"""
        ps.update_qty("3496", 100)
        ps.update_qty("3496", 50)
        html = client.get("/trade-history").data.decode()
        assert "一部売却" in html

    def test_rowspan_present_when_qty_changes(self, client):
        """株数変更があるエピソードは銘柄セルに rowspan="2" が付く（保有+株数変更=2行）。"""
        ps.update_qty("3496", 50)
        html = client.get("/trade-history").data.decode()
        assert 'rowspan="2"' in html  # 保有+株数変更=2行

    def test_qty_in_row_shows_initial_value(self, client):
        """株数変更ログがあれば保有行に最初の変更前株数（→左辺）が表示される。"""
        ps.update_qty("3496", 100)  # 0 → 100 → 左辺 "0" がIN時株数
        html = client.get("/trade-history").data.decode()
        assert "0" in html  # 保有行の株数列に変更前株数が出る

    def test_qty_change_while_holding_generates_action_log(self, app):
        """1保のまま株数変更すると株数変更ログが残る（メモ引数ありで変更メモも保存）。"""
        with app.app_context():
            ps.update_qty("3496", 200, reason="買い増し")
        logs = ps.list_action_logs("3496")
        qty_log = next((l for l in logs if l["action_type"] == "株数変更"), None)
        assert qty_log is not None
        assert "200" in qty_log["reason"]
        assert "買い増し" in qty_log["reason"]

    def test_sell_inherits_hold_review_memo(self, app):
        """保有中に入力した振り返りメモは売却ログに引き継がれる。"""
        with app.app_context():
            # 3496: 1保ログに review_memo を保存
            logs = ps.list_action_logs("3496")
            hold_log = next(l for l in logs if l.get("status_to") == "1保")
            ps.update_action_log_review_memo("3496", hold_log["seq"], "保有中メモ")
            # 売却
            ps.transition_status("3496", "2準", reason="利確")
        sell_log = next(l for l in ps.list_action_logs("3496") if l["action_type"] == "売却")
        assert sell_log["review_memo"] == "保有中メモ"

    def test_empty_portfolio_shows_no_entries(self, tmp_path, monkeypatch):
        """action_log が空の場合はアクションログなしメッセージが表示される (issue #387)。"""
        portfolio_db = str(tmp_path / "portfolio2")
        stocks_db = str(tmp_path / "stocks2")
        research_db = str(tmp_path / "research2")
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("db_shelve.STOCKS_SHELVE", stocks_db)
        monkeypatch.setattr("webapp.helpers.STOCKS_SHELVE", stocks_db)
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", research_db)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", research_db)
        monkeypatch.setattr("portfolio_shelve.DATA_DIR", str(tmp_path))
        app2 = create_app()
        app2.config["TESTING"] = True
        assert "アクションログがありません" in app2.test_client().get("/trade-history").data.decode()


class TestLastActionDate:
    """エピソードの表示順キー: 最新アクション日 (保有/株数変更/売却の最大日付)。"""

    @pytest.mark.parametrize(
        "ep,expected",
        [
            # 売却済み: 売却日が最新
            ({"hold_date": "2026-06-01", "qty_changes": [], "sell_date": "2026-07-02"},
             "2026-07-02"),
            # 保有中で一部売却あり: 株数変更日が最新
            ({"hold_date": "2026-06-01",
              "qty_changes": [{"date": "2026-07-02"}], "sell_date": ""},
             "2026-07-02"),
            # 遡り入力で株数変更日が売却日より後: max が勝つ
            ({"hold_date": "2026-06-01",
              "qty_changes": [{"date": "2026-07-05"}], "sell_date": "2026-07-02"},
             "2026-07-05"),
            # アクションなし: 保有日
            ({"hold_date": "2026-06-01", "qty_changes": [], "sell_date": ""},
             "2026-06-01"),
        ],
    )
    def test_last_action_date(self, ep, expected):
        from webapp.routes.trade_history import _last_action_date
        assert _last_action_date(ep) == expected


class TestImportTradeCsv:
    """CSVアップロード取込 (issue #387 4a): 楽天/SBI 自動判定・原本コピー・不正弾き。"""

    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        portfolio_db = str(tmp_path / "portfolio")
        stocks_db = str(tmp_path / "stocks")
        research_db = str(tmp_path / "research")
        save_dir = tmp_path / "trade_history"
        monkeypatch.setattr("db_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("portfolio_shelve.PORTFOLIO_SHELVE", portfolio_db)
        monkeypatch.setattr("db_shelve.STOCKS_SHELVE", stocks_db)
        monkeypatch.setattr("webapp.helpers.STOCKS_SHELVE", stocks_db)
        monkeypatch.setattr("db_shelve.RESEARCH_SHELVE", research_db)
        monkeypatch.setattr("research_shelve.RESEARCH_SHELVE", research_db)
        monkeypatch.setattr("portfolio_shelve.DATA_DIR", str(tmp_path))
        # 原本コピー先を tmp に差し替え (本番 trade_history を汚さない)
        monkeypatch.setattr("webapp.routes.trade_history.TRADE_HISTORY_DIR", str(save_dir))
        # 個別株を1件ウォッチリスト登録 (SBI ETF除外の対比用)
        rec = rs.create_research_record("6324", "ダイフク", overall_rating="B")
        rs.upsert_research_record(rec, db_path=research_db)
        app = create_app()
        app.config["TESTING"] = True
        return app, save_dir

    def _rakuten_csv(self):
        header = ",".join(["約定日"] + ["c%d" % i for i in range(1, 28)])
        # COL: 0約定日 2コード 6区分 7売買 10数量 11単価 16金額
        row = ["0"] * 28
        row[0], row[2], row[6], row[7], row[10], row[11], row[16] = \
            "2026/6/22", "6324", "現物", "買付", "100", "5678", "-567800"
        return (header + "\n" + ",".join(row) + "\n").encode("shift_jis")

    def _sbi_csv(self):
        lines = [
            "", "約定履歴照会 ", "",
            "約定日,銘柄,銘柄コード,市場,取引,期限,預り,課税,約定数量,約定単価,手数料/諸経費等,税額,受渡日,受渡金額/決済損益",
            '"2026/07/16","ダイフク","6324","東証",株式現物買,"--"," 特定 ","--",100,5678,"--","--","2026/07/21",-567800',
        ]
        return ("\n".join(lines) + "\n").encode("shift_jis")

    def test_rakuten_upload(self, env):
        import io
        app, save_dir = env
        client = app.test_client()
        data = {"csv_files": (io.BytesIO(self._rakuten_csv()), "tradehistory(JP)_20260622.csv")}
        resp = client.post("/trade-history/import", data=data,
                           content_type="multipart/form-data", follow_redirects=True)
        html = resp.data.decode()
        assert "楽天 CSV 取込完了" in html
        assert "新規 1 件" in html
        assert len(ps.list_fills("6324")) == 1
        # 原本が保存先へコピーされている
        assert (save_dir / "tradehistory(JP)_20260622.csv").exists()

    def test_sbi_upload(self, env):
        import io
        app, save_dir = env
        client = app.test_client()
        data = {"csv_files": (io.BytesIO(self._sbi_csv()), "SaveFile_0001.csv")}
        resp = client.post("/trade-history/import", data=data,
                           content_type="multipart/form-data", follow_redirects=True)
        html = resp.data.decode()
        assert "SBI CSV 取込完了" in html
        f = ps.list_fills("6324")
        assert len(f) == 1 and f[0]["broker"] == "SBI"
        assert (save_dir / "SaveFile_0001.csv").exists()

    def test_unknown_csv_rejected(self, env):
        import io
        app, save_dir = env
        client = app.test_client()
        data = {"csv_files": (io.BytesIO("foo,bar\n1,2\n".encode("shift_jis")), "unknown.csv")}
        resp = client.post("/trade-history/import", data=data,
                           content_type="multipart/form-data", follow_redirects=True)
        assert "認識できませんでした" in resp.data.decode()
        # 不正ファイルは保存先へコピーしない
        assert not (save_dir / "unknown.csv").exists()

    def test_multiple_csv_upload_continues_after_failure(self, env):
        """複数ファイルを一括取込し、1つ失敗しても残りは取り込む。

        楽天の期間分割CSVのように同一証券会社が複数あってもよい (約定履歴は
        残高と違い累積のため)。失敗したファイルだけ再アップロードすれば済むよう、
        エラーで全体を止めない。
        """
        import io
        app, save_dir = env
        client = app.test_client()
        # 楽天2件 (別日=別約定なので dedup されない) + SBI1件 + 不正1件
        rakuten2 = self._rakuten_csv().replace(b"2026/6/22", b"2026/6/23")
        data = {"csv_files": [
            (io.BytesIO(self._rakuten_csv()), "tradehistory(JP)_a.csv"),
            (io.BytesIO(rakuten2), "tradehistory(JP)_b.csv"),
            (io.BytesIO(self._sbi_csv()), "SaveFile_0001.csv"),
            (io.BytesIO("foo,bar\n1,2\n".encode("shift_jis")), "unknown.csv"),
        ]}
        resp = client.post("/trade-history/import", data=data,
                           content_type="multipart/form-data", follow_redirects=True)
        html = resp.data.decode()
        assert "楽天 CSV 取込完了" in html and "SBI CSV 取込完了" in html
        assert "認識できませんでした" in html
        # 楽天2件 + SBI1件が取り込まれ、不正ファイルは保存されない
        assert len(ps.list_fills("6324")) == 3
        assert (save_dir / "tradehistory(JP)_b.csv").exists()
        assert not (save_dir / "unknown.csv").exists()

    def test_same_basename_files_do_not_overwrite_original(self, env):
        """同名ファイルを同時に上げても、原本が後勝ちで失われない。

        SBIは現物・信用が同名 SaveFile.csv で降ってくるため、複数選択を
        許可した以上この衝突は実際に起きる (codexレビュー指摘)。
        """
        import io
        app, save_dir = env
        client = app.test_client()
        rakuten2 = self._rakuten_csv().replace(b"2026/6/22", b"2026/6/24")
        data = {"csv_files": [
            (io.BytesIO(self._rakuten_csv()), "SaveFile.csv"),
            (io.BytesIO(rakuten2), "SaveFile.csv"),
        ]}
        resp = client.post("/trade-history/import", data=data,
                           content_type="multipart/form-data", follow_redirects=True)
        assert resp.status_code == 200
        # 2件とも取り込まれ、原本も別名で2つ残る
        assert len(ps.list_fills("6324")) == 2
        assert (save_dir / "SaveFile.csv").exists()
        assert (save_dir / "SaveFile_2.csv").exists()

    def test_no_file_selected(self, env):
        app, _ = env
        resp = app.test_client().post("/trade-history/import", data={},
                                      content_type="multipart/form-data",
                                      follow_redirects=True)
        assert "選択されていません" in resp.data.decode()

    def test_quick_import_finds_only_csvs_with_new_fills(self, env, tmp_path, monkeypatch):
        """~/Downloads の新規約定CSVだけを自動検出し、再実行では候補にしない。"""
        import webapp.routes.trade_history as routes

        app, save_dir = env
        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        source = downloads / "tradehistory(JP)_20260622.csv"
        source.write_bytes(self._rakuten_csv())
        monkeypatch.setattr(routes, "TRADE_HISTORY_DOWNLOADS_DIR", str(downloads))

        client = app.test_client()
        first = client.post("/trade-history/import/quick", follow_redirects=True)
        assert "楽天 CSV 取込完了" in first.data.decode()
        assert len(ps.list_fills("6324")) == 1
        assert (save_dir / source.name).exists()

        # Finder が作る同内容の重複コピーも、原本ハッシュで取込済みと判定する。
        duplicate = downloads / "tradehistory(JP)_20260622 (1).csv"
        duplicate.write_bytes(source.read_bytes())
        second = client.post("/trade-history/import/quick", follow_redirects=True)
        assert "未取込の取引履歴CSVは見つかりませんでした" in second.data.decode()
        assert len(ps.list_fills("6324")) == 1

        # issue #372: 約定が増えておらず同内容だったCSVも、落とした時刻で「確かめた」と記録する。
        # 古いCSVが Downloads に残っているだけでは記録を進めない。
        imported_at = datetime.fromisoformat(ps.get_fill_import_at()["楽天"])
        os.utime(source, (imported_at.timestamp() - 86400 * 30,) * 2)
        os.utime(duplicate, (imported_at.timestamp() + 86400,) * 2)
        client.post("/trade-history/import/quick", follow_redirects=True)
        recorded = datetime.fromisoformat(ps.get_fill_import_at()["楽天"])
        assert recorded - imported_at == timedelta(days=1)

    def test_quick_import_control_is_shown(self, env):
        """手動選択と並んでDownloads自動検出の操作を表示する。"""
        app, _ = env
        html = app.test_client().get("/trade-history").data.decode()
        assert 'action="/trade-history/import/quick"' in html
        assert "ダウンロードフォルダから未取込のCSVを自動で探します" in html


@pytest.fixture
def review_dir(tmp_path, monkeypatch):
    """実レポートに触れず、月次レポートだけ一時ディレクトリに置く。"""
    path = tmp_path / "trade_review"
    path.mkdir()
    monkeypatch.setattr("trade_review.REVIEW_DIR", str(path))
    return path


def test_月次レポートは保存月の新しい順で最新月を表示(client, review_dir):
    for month in ("2025-12", "2026-08", "2026-09"):
        (review_dir / f"{month}.md").write_text(f"## {month}の振り返り", encoding="utf-8")
    for name in ("2026-13.md", "2026-9.md", "notes.md", "2026-10.json"):
        (review_dir / name).write_text("対象外", encoding="utf-8")
    (review_dir / "2026-11.md").mkdir()
    # 追補 (issue #566) は月の一覧に出さず、その月の本レポートの下に出す
    for month in ("2026-08", "2026-09"):
        (review_dir / f"{month}.addendum.md").write_text(f"## {month}の追補", encoding="utf-8")
    html = client.get("/trade-history/reviews").get_data(as_text=True)
    assert html.index("2026年9月") < html.index("2026年8月") < html.index("2025年12月")
    assert html.index('<h2>2026-09の振り返り</h2>') < html.index('<h2>2026-09の追補</h2>')
    assert '<h2>2026-08の振り返り</h2>' not in html and "2026-08の追補" not in html
    assert "対象外" not in html and "2026年10月" not in html and "2026年11月" not in html


def test_月を選んで表を読めるがレポートは変更しない(client, review_dir):
    from bs4 import BeautifulSoup

    (review_dir / "2026-09.md").write_text("## 最新月", encoding="utf-8")
    report = """# 月次レポート

## 振り返り

| 銘柄 | 学び |
| --- | --- |
| テスト銘柄 | **待つ** |

<script>alert('test')</script>

[リンク](javascript:alert(1))
"""
    (review_dir / "2026-08.md").write_text(report, encoding="utf-8")
    (review_dir / "2026-08.json").write_text('{"原本": true}', encoding="utf-8")
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in review_dir.iterdir()}
    response = client.get("/trade-history/reviews/2026-08")
    assert response.status_code == 200
    soup = BeautifulSoup(response.get_data(as_text=True), "html.parser")
    assert soup.select_one('[aria-current="page"]').get_text() == "2026年8月"
    body = soup.select_one(".review-body")
    assert body.select_one("table td").get_text() == "テスト銘柄"
    assert body.select_one("strong").get_text() == "待つ"
    assert not body.select("script, a[href^='javascript:']")
    assert "最新月" not in body.get_text()
    assert before == {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in review_dir.iterdir()}
    assert client.post("/trade-history/reviews/2026-08").status_code == 405


@pytest.mark.parametrize("missing_dir", [False, True])
def test_月次レポートがなければ空状態を表示(client, review_dir, missing_dir):
    if missing_dir:
        review_dir.rmdir()
    response = client.get("/trade-history/reviews")
    assert response.status_code == 200
    assert "保存済みの月次レポートはありません" in response.get_data(as_text=True)


@pytest.mark.parametrize("month", ["2026-07", "2026-13", "2026-9", "2026-09.json", "..%2Fsecret", "%2e%2e"])
def test_未保存月や不正なパスのレポートは表示しない(client, review_dir, month):
    (review_dir / "2026-09.md").write_text("## 本文", encoding="utf-8")
    assert client.get(f"/trade-history/reviews/{month}").status_code == 404


def test_売買履歴から月次レポートへ移動できる(client, review_dir):
    html = client.get("/trade-history").get_data(as_text=True)
    assert 'href="/trade-history/reviews"' in html
    assert "月次レポート →" in html
