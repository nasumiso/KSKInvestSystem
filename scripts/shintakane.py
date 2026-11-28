#!/usr/bin/env python3

import argparse
import sys
import os
import re
from datetime import datetime, timedelta
import csv
import json
import shutil
import traceback
import glob

import make_stock_db as stock_db
import make_market_db

import kessan
import pts_data
from ks_util import *


def search_fromcsv(fname):
    """新高値csvを読み込んで各銘柄情報をディクショナリのリストにして返す

    Returns: ファイルから得られる銘柄データ(dict)のリスト
    """
    if not os.path.exists(fname):
        return []

    result_list = []
    csv_r = csv.reader(
        open(fname, "r", encoding="utf-8")
    )  # python3ではrbではなくrで開く
    for row in csv_r:
        row_dict = {}
        row_dict["rank"] = row[0]  # 順位
        # dict["code"] = row[1].split()[0]
        row_dict["code_s"] = row[1].split()[0]
        row_dict["name"] = row[1].split()[1] if len(row[1].split()) > 1 else "名前不明"
        row_dict["place"] = row[2]  # 市場
        row_dict["sector"] = row[3]  # セクター
        row_dict["kabuka"] = int(float(row[4].replace(",", "")))  # 株価
        row_dict["zenjitsuhi"] = int(float(row[5].replace(",", "")))
        row_dict["zenjitsuhi_per"] = row[6]
        row_dict["dekidaga"] = float(row[7].replace(",", ""))
        row_dict["origin"] = "shintakane"
        result_list.append(row_dict)
    return result_list


def search_fromcsv_dekidakaup(fname):
    """
    新高値csvからディクショナリにして返す
    """
    if not os.path.exists(fname):
        return []

    result_list = []
    csv_r = csv.reader(
        open(fname, "r", encoding="utf-8")
    )  # python3ではrbではなくrで開く
    for row in csv_r:
        row_dict = {}
        row_dict["rank"] = row[0]
        # dict["code"] = row[1].split()[0]
        row_dict["code_s"] = row[1].split()[0]
        row_dict["name"] = row[1].split()[1] if len(row[1].split()) > 1 else "名前不明"
        row_dict["place"] = row[2]
        row_dict["sector"] = row[3]
        row_dict["kabuka"] = int(float(row[4].replace(",", "")))
        row_dict["zenjitsuhi"] = int(float(row[5].replace(",", "")))
        row_dict["zenjitsuhi_per"] = row[6]
        row_dict["dekidaga"] = float(row[7].replace(",", ""))
        row_dict["average_dekidaga"] = float(row[8].replace(",", ""))  # 平均出来高
        row_dict["dekidaka_upratio"] = row[9]  # 出来高増加率
        row_dict["origin"] = "dekidakaup"
        result_list.append(row_dict)
    return result_list


TODAY_STOCKS_DIR = os.path.join(DATA_DIR, "today_stocks")
TODAY_STOCKS_HISTORY_DIR = os.path.join(TODAY_STOCKS_DIR, "history")
RESULT_DATA_DIR = os.path.join(DATA_DIR, "shintakane_result_data")
RESULT_HISTORY_DIR = os.path.join(RESULT_DATA_DIR, "history")
HISTORY_KEEP_DAYS = 30
os.makedirs(TODAY_STOCKS_DIR, exist_ok=True)


def _archive_old_csvs(prefix):
    """30日以前のCSVをhistory/に移動する

    Args:
        prefix: ファイル名プレフィックス（"shintakane", "dekidakaup", "pts"）
    """
    cutoff = datetime.today() - timedelta(days=HISTORY_KEEP_DAYS)
    cutoff_str = "%02d%02d%02d" % (cutoff.year - 2000, cutoff.month, cutoff.day)
    pattern = os.path.join(TODAY_STOCKS_DIR, "%s_*.csv" % prefix)
    moved = 0
    for fpath in glob.glob(pattern):
        basename = os.path.basename(fpath)
        date_part = basename.replace(prefix + "_", "").replace(".csv", "")
        if date_part < cutoff_str:
            os.makedirs(TODAY_STOCKS_HISTORY_DIR, exist_ok=True)
            shutil.move(fpath, TODAY_STOCKS_HISTORY_DIR)
            moved += 1
    if moved > 0:
        log_debug("%s: %d件のCSVを履歴に移動しました" % (prefix, moved))


def _archive_old_result_csvs():
    """30日以前のshintakane_result_YYMMDD.csvをhistory/に移動"""
    cutoff = datetime.today() - timedelta(days=HISTORY_KEEP_DAYS)
    cutoff_str = "%02d%02d%02d" % (cutoff.year - 2000, cutoff.month, cutoff.day)
    pattern = os.path.join(RESULT_DATA_DIR, "shintakane_result_*.csv")
    moved = 0
    for fpath in glob.glob(pattern):
        basename = os.path.basename(fpath)
        date_part = basename.replace("shintakane_result_", "").replace(".csv", "")
        if date_part < cutoff_str:
            os.makedirs(RESULT_HISTORY_DIR, exist_ok=True)
            shutil.move(fpath, RESULT_HISTORY_DIR)
            moved += 1
    if moved > 0:
        log_debug("shintakane_result: %d件のCSVを履歴に移動しました" % moved)


def get_shintakane_day_txtname(today):
    """
    datetime から日付新高値テキストファイル名を取得
    """
    txt_template = os.path.join(DATA_DIR, "today_stocks", "shintakane_%02d%02d%02d")
    today_txt = txt_template % (today.year - 2000, today.month, today.day)
    return today_txt


def get_dekidakaup_day_txtname(today):
    """
    datetime から日付テキストファイル名を取得
    """
    txt_template = os.path.join(DATA_DIR, "today_stocks", "dekidakaup_%02d%02d%02d")
    today_txt = txt_template % (today.year - 2000, today.month, today.day)
    return today_txt


def get_latest_dekidakaup_fname():
    # 今日の日付
    today = datetime.today()
    today_csv = get_dekidakaup_day_txtname(today) + ".csv"
    # 探す
    count = 0
    CountMax = 60
    while not os.path.exists(today_csv) and count < CountMax:
        log_print("注：今日の情報がありません", today_csv, count)
        today = today - timedelta(1)
        today_csv = get_dekidakaup_day_txtname(today) + ".csv"
        count += 1
    if count >= CountMax:
        log_warning("今日の出来高急増ファイルが見つかりません。")
        return "", today
    return today_csv, today


def get_latest_shintakane_fname():
    """
    最新日付の新高値ファイル名を返す
    """
    # 今日の日付
    today = datetime.today()
    today_csv = get_shintakane_day_txtname(today) + ".csv"
    # 探す
    count = 0
    CountMax = 60
    while not os.path.exists(today_csv) and count < CountMax:
        log_print("注：今日の情報がありません", today_csv, count)
        today = today - timedelta(1)
        today_csv = get_shintakane_day_txtname(today) + ".csv"
        count += 1
    if count >= CountMax:
        log_warning("今日の新高値ファイルが見つかりません。")
        return "", today
    return today_csv, today


def search_fromcsv_pts(fname):
    """PTS CSVを読み込んで各銘柄情報をディクショナリのリストにして返す

    カラム構成は新高値CSVと同じ8カラム（search_fromcsvと同一）
    """
    if not os.path.exists(fname):
        return []

    result_list = []
    csv_r = csv.reader(open(fname, "r", encoding="utf-8"))
    for row in csv_r:
        row_dict = {}
        row_dict["rank"] = row[0]
        row_dict["code_s"] = row[1].split()[0]
        row_dict["name"] = row[1].split()[1] if len(row[1].split()) > 1 else "名前不明"
        row_dict["place"] = row[2]
        row_dict["sector"] = row[3]
        row_dict["kabuka"] = int(float(row[4].replace(",", "")))
        row_dict["zenjitsuhi"] = int(float(row[5].replace(",", "").replace("+", ""))) if row[5] else 0
        row_dict["zenjitsuhi_per"] = row[6]
        row_dict["dekidaga"] = float(row[7].replace(",", ""))
        row_dict["origin"] = "pts"
        result_list.append(row_dict)
    return result_list


def get_pts_day_txtname(today):
    """datetime からPTS日付CSVファイルパス (拡張子なし) を生成

    pts_data.get_pts_csv_path_for_date() に委譲。戻り値は ``.csv`` を含まない
    既存契約を維持する。
    """
    csv_path = pts_data.get_pts_csv_path_for_date(today.date() if isinstance(today, datetime) else today)
    if csv_path.endswith(".csv"):
        return csv_path[:-4]
    return csv_path


def get_latest_pts_fname():
    """最新日付のPTSファイル名を返す"""
    today = datetime.today()
    today_csv = get_pts_day_txtname(today) + ".csv"
    count = 0
    CountMax = 60
    while not os.path.exists(today_csv) and count < CountMax:
        log_debug("PTS: 今日の情報がありません", today_csv, count)
        today = today - timedelta(1)
        today_csv = get_pts_day_txtname(today) + ".csv"
        count += 1
    if count >= CountMax:
        log_warning("PTSファイルが見つかりません。")
        return "", today
    return today_csv, today


def _is_csv_active(latest_csv_dt, base_day):
    """CSVファイル日付が当日営業日(base_day)と一致するか判定する。

    latest_csv_dt は get_latest_*_fname() が返すファイル日付で時刻は現在時刻のまま。
    get_price_day() を再適用すると 17時前に前日へ二重補正されるため、日付部分
    (.date()) と base_day を直接比較する。
    """
    return bool(latest_csv_dt) and latest_csv_dt.date() == base_day


def _origin_to_mark(origin):
    """origin文字列を表示用記号へ変換する。"""
    mark = ""
    if str(origin).find("shintakane") >= 0:
        mark += "高"
    if str(origin).find("dekidakaup") >= 0:
        mark += "出"
    if str(origin).find("pts") >= 0:
        mark += "P"
    return mark


def todays_shintakane(upd=UPD_INTERVAL):
    """本日の新高値銘柄データを解析して結果を表示する"""
    log_print("=" * 30)
    log_print("新高値銘柄の解析を開始します・・")
    # 設定パラメータ
    BACK_DAY = 14  # 10 すでに調査したとみなす日数
    # DEKIDAGA_VALUE = 1000*50 # 株価*出来高
    DEKIDAGA_VALUE = 10000  # 株価*出来高
    # LOWEST_PURCHASE_MONEY_VALUE = 80*10000 # 最低購入代金
    # MARKET_CAP = 1000000 # 時価総額 百万円

    # today = datetime.today()
    today_data, latest_csv_dt = get_latest_shintakane_fname()
    today_data_d, latest_csv_dt_d = get_latest_dekidakaup_fname()
    today_data_p, latest_csv_dt_p = get_latest_pts_fname()
    log_debug("最新新高値ファイル:", today_data, today_data_d, today_data_p)

    # 各種フィルタ関数：テンバガー成長株の条件
    # 出来高による候補フィルタ関数：一定以上の出来高に絞る
    def dekidaga_filter(val):
        # return val['dekidaga']*val['kabuka'] >= DEKIDAGA_VALUE
        return val["dekidaga"] == 0 or val["dekidaga"] >= DEKIDAGA_VALUE

    def compose_list(day_list_s, day_list_d):
        day_list_codes = [c["code_s"] for c in day_list_s]
        for item in day_list_d:
            if item["code_s"] in day_list_codes:
                # 同じ銘柄は、要素を合成する
                for d in day_list_s:
                    if d["code_s"] == item["code_s"]:
                        d["origin"] = d["origin"] + item["origin"]
                        # PTS銘柄の場合はPTS側の株価・前日比・出来高を優先
                        if item.get("origin", "").find("pts") >= 0:
                            d["kabuka"] = item["kabuka"]
                            d["zenjitsuhi"] = item["zenjitsuhi"]
                            d["zenjitsuhi_per"] = item["zenjitsuhi_per"]
                            d["dekidaga"] = item["dekidaga"]
                        break
            else:
                # 新高値にない銘柄は追加
                day_list_s.append(item)
        return day_list_s

    def create_already_list():
        """過去のデータを分析し、既に見た銘柄リストを作成"""
        already_list = []
        # stocks = stock_db.load_stock_db()	# 全銘柄情報をロード
        # print stocks.keys()
        BACK_DAY_DEKIDAKA = 5
        for i in range(BACK_DAY, 0, -1):  # 昨日から
            day = latest_csv_dt - timedelta(i)
            day_csv = get_shintakane_day_txtname(day) + ".csv"
            # 出来高急増リストも追加
            day_csv_d = get_dekidakaup_day_txtname(day) + ".csv"
            day_list = []
            if os.path.exists(day_csv):
                day_list = search_fromcsv(day_csv)
                # 出来高急増は一定日数以内
                if i < BACK_DAY_DEKIDAKA:
                    day_list_d = search_fromcsv_dekidakaup(day_csv_d)
                else:
                    day_list_d = []
                # PTSも出来高急増と同様に一定日数以内に制限
                if i < BACK_DAY_DEKIDAKA:
                    day_csv_p = get_pts_day_txtname(day) + ".csv"
                    day_list_p = search_fromcsv_pts(day_csv_p)
                else:
                    day_list_p = []
                # day_listとday_list_d, day_list_pを合成
                log_debug(
                    "新高値銘柄%d個と出来高急増銘柄%d個とPTS銘柄%d個を合成(%s)"
                    % (len(day_list), len(day_list_d), len(day_list_p), day.date())
                )
                compose_list(day_list, day_list_d)
                compose_list(day_list, day_list_p)
            if len(day_list) == 0:
                continue
            log_debug("----- %s(%d)を分析" % (day_csv, len(day_list)))

            # 各種フィルタ判定した上でリスト作成
            day_list_filtered = day_list
            log_debug("候補銘柄%d個" % len(day_list_filtered))
            # まだalready_listにないものは追加
            already_code = [c["code_s"] for c in already_list]
            for d in day_list_filtered:
                if not d["code_s"] in already_code:
                    already_list.append(d)

        return already_list
        # return list(set(already_list))	#重複削除

    # 過去すでにみた銘柄リスト(コード)
    already_list = create_already_list()
    already_list_code = [a["code_s"] for a in already_list]

    # 今日のを分析
    log_debug("本日:", today_data, "を分析")

    def create_today_list():
        today_list = []  # 本日更新銘柄データ(dict)のリスト
        if today_data.endswith(".csv"):
            today_list = search_fromcsv(today_data)
            # 出来高急増も追加
            today_list_d = search_fromcsv_dekidakaup(today_data_d)
            # PTSも追加
            today_list_p = search_fromcsv_pts(today_data_p)
            log_debug(
                "新高値銘柄%d個と出来高急増銘柄%d個とPTS銘柄%d個を合成"
                % (len(today_list), len(today_list_d), len(today_list_p))
            )
            compose_list(today_list, today_list_d)
            compose_list(today_list, today_list_p)
            # today_listには本日銘柄: 本日の新高値と出来高とPTS銘柄リスト
            log_debug("本日銘柄%s個" % len(today_list))
        return today_list

    today_list = create_today_list()
    today_list_code = [t["code_s"] for t in today_list]

    # 決算発表/修正の銘柄を追加
    kessan_lst_code = get_todays_kessan_list()
    log_debug("決算更新追加:", len(kessan_lst_code), "個")
    log_debug(kessan_lst_code)
    # 更新を行う必要のあるすべての銘柄
    updatelist_all_code = already_list_code + today_list_code + kessan_lst_code
    updatelist_all_code = list(set(updatelist_all_code))  # 重複削除
    # TODO: ETFや投資法人を除外する
    # ETFや投資法人のコードリストを取得して除外
    etf_codes = set(stock_db.load_etf_codes())
    updatelist_all_code = [
        code for code in updatelist_all_code if code not in etf_codes
    ]

    # ---- マスターデータ更新
    # 最低購入代金取得のためdbを更新
    log_print("---> masterデータ更新(最低購入代金、銘柄概要取得のため)")
    stocks = stock_db.update_db_rows(
        updatelist_all_code, tables=["master"], upd=upd, sync=False
    )
    log_print("<---- masterデータ更新完了")

    def filter_today_list(lst):
        """候補に対してを出来高上昇率、ETFなどで
        調査不要なものを省く
        """

        # print "候補数:", len(lst)
        def filter_dekidakaup(item):
            if "dekidaka_upratio" not in item:
                return True
            return float(item["dekidaka_upratio"].replace(",", "")) >= 300

        lst = [item for item in lst if filter_dekidakaup(item)]  # 出来高上昇率300%以上

        def filter_themes(item):
            stock = stocks.get(item["code_s"])
            if not stock:
                return False
            themes = stock.get("themes", "")
            return themes != ""

        # print "候補数2:", len(lst)
        lst = [item for item in lst if filter_themes(item)]

        def filter_etf_closure():
            """ETFコードリストをクロージャでキャッシュ"""
            etf_codes = stock_db.load_etf_codes()

            def filter_etf(item):  # noqa: E306
                code_s = item["code_s"]
                return code_s not in etf_codes

            return filter_etf

        filter_etf = filter_etf_closure()
        # log_print("候補数3:", len(lst))
        lst = [item for item in lst if filter_etf(item)]
        # log_print("候補数4:", len(lst))
        return lst

    # 調査不要なものを除く(stocksが必要なのでここで)
    today_list = filter_today_list(today_list)
    already_list = filter_today_list(already_list)

    def save_kabutan_origin():
        """本日リスト掲載の株探由来記号をDBへ保存する。"""
        # base_day は「当日とみなす営業日」(17時前は前日)。
        base_day = get_price_day(datetime.today())
        active_sources = {
            "shintakane": _is_csv_active(latest_csv_dt, base_day),
            "dekidakaup": _is_csv_active(latest_csv_dt_d, base_day),
            "pts": _is_csv_active(latest_csv_dt_p, base_day),
        }
        saved_at = datetime.today()
        updates = []
        for item in today_list:
            origin = item.get("origin", "")
            mark = ""
            if active_sources["shintakane"] and origin.find("shintakane") >= 0:
                mark += "高"
            if active_sources["dekidakaup"] and origin.find("dekidakaup") >= 0:
                mark += "出"
            if active_sources["pts"] and origin.find("pts") >= 0:
                mark += "P"
            if not mark:
                continue
            updates.append(
                {
                    "code_s": item["code_s"],
                    "kabutan_origin": mark,
                    "kabutan_origin_date": saved_at,
                }
            )
        # shelve へ直接永続化する(stocks は export 済み dict のため保存されない)
        stock_db.persist_stock_fields(updates)

    save_kabutan_origin()
    already_list_code = [a["code_s"] for a in already_list]
    today_list_code = [a["code_s"] for a in today_list]
    # 未調査フィルタ
    today_only_list = [c for c in today_list if not c["code_s"] in already_list_code]
    today_already_list = [t for t in today_list if t not in today_only_list]
    already_only_list = [t for t in already_list if not t["code_s"] in today_list_code]

    log_print(
        "本日銘柄%d [未調査 %d 調査済み%d] | 過去銘柄%d"
        % (
            len(today_list),
            len(today_only_list),
            len(today_already_list),
            len(already_only_list),
        )
    )

    # today_list_candiate = today_list
    def update_price_gyoseki_shihyo(today_list_all):
        """今日と過去も考慮した銘柄today_list_allに対して
        DB更新(価格、業績、指標、理論株価)
        """
        # ---- 価格データ更新
        log_print("")
        log_print("----> 価格データ更新")
        stocks = stock_db.update_db_rows(
            today_list_all, tables=["price"], upd=upd, sync=False
        )
        log_print("<---- 価格データ更新完了")

        # ------------------------------
        # 業績の更新
        # ------------------------------
        # 業績取得のためdbを更新
        log_print("=" * 20)
        log_print("業績を更新します", upd)
        log_print("=" * 20)
        # lates:Trueで業績や指標を更新
        # print "業績更新:", today_list_all
        stocks = stock_db.update_db_rows(
            today_list_all, tables=["gyoseki"], upd=upd, sync=False
        )

        # ---- 指標の更新
        log_print("=" * 20)
        log_print("指標を更新します")
        log_print("=" * 20)
        # dryscrapeでのreuter情報は封印していることに注意
        # print "%　指標更新:", code_list
        stocks = stock_db.update_db_rows(
            today_list_all, tables=["shihyo"], upd=upd, sync=False
        )

        # ---- 理論株価の更新
        log_print("=" * 20)
        log_print("理論株価を更新します")
        log_print("=" * 20)
        stocks = stock_db.update_db_rows(
            today_list_all, tables=["rironkabuka"], upd=upd, sync=False
        )

        return stocks

    # 価格更新: これコメントアウトすれば速くなる
    stocks = update_price_gyoseki_shihyo(updatelist_all_code)

    # ---- マーケットの更新
    def update_market():
        make_market_db.update_market_db()
        make_market_db.create_market_csv()

    update_market()  # マーケットDB更新、アップロード

    # ---- ここから結果表示
    # コードのみリストと　コード、表、出来高詳細、最低購入代金
    def puts(x):
        log_print(x, end=" ")

    COLUMNS = [
        "コード",
        "銘柄名",
        "種類",
        "市場",
        "セクター",
        # "詳細セクター",
        "株価",
        "前日比(%)",
        "出来高",
        "時価総額",
        "ローソク足ボラティリティ(20, 5)",
        "売り圧力レシオ(20, 5)",
        "シグナル",
        "タグ",
        "決算",
        "業績スコア",
        "指標",
        "RS",
        "テーマ人気",
        "テーマ",
        "概要",
        "ニュース1",
        "ニュース2",
        "ニュース3",
    ]
    TO_CSV = True
    rows = []
    if TO_CSV:
        rows.append(COLUMNS)
    else:
        [puts(c) for c in COLUMNS]

    import disclosure
    news_by_code = disclosure.load_todays_news()

    def puts_detail(d):
        # 銘柄の情報表示
        kabuka = d["kabuka"]
        code = stock_db.get_code_exp(d["code_s"])
        stock = stocks[d["code_s"]]
        stock_name = stock_db.get_stock_name_exp(stock)
        sector = stock.get("sector", "セクター名不明")  # d["sector"]
        market = stock.get("market", "市場不明")
        # sector_detail = stock["sector_detail"]
        market_cap = int(stock["market_cap"])
        try:
            vola = ",".join(
                [str(round(v, 0)) for v in stock.get("stddev_volatility", [])]
            )
        except TypeError:
            log_warning("volaが取得できない")
            vola = 0
        sprs = stock.get("sell_pressure_ratio", [])
        sprs_w = stock.get("sell_pressure_ratio_w", [])
        import price

        sell_press = price.get_spr_expr(sprs, sprs_w)
        # pocket_pivot = stock.get("pocket_pivot", "")
        signal, tags = stock_db.make_signal(stock)
        tags = "/".join(tags)
        kessanbi = kessan.get_kessanbi_expr(stock)
        score_gyoseki = int(stock.get("score_gyoseki", 0))
        shihyo_pt = stock.get("shihyo_pt", 0)
        relates_rank = stock.get("relates_rank", 0)
        mom_pt = stock.get("momentum_pt", 0) + 0.1 * relates_rank
        # momentum = stock[4] + 0.1 * relates_rank
        funda_pt = stock.get("funda_pt", 0)
        overview = stock.get("overview", "")
        purchase_money = int(stock.get("lowest_purchase_money", 0)) / 10000
        origin = _origin_to_mark(d["origin"])
        major_theme = make_market_db.get_major_theme(stock.get("themes", ""))
        if TO_CSV:
            row = [
                code,
                stock_name,
                origin,
                market,
                sector,
                # sector_detail,
                kabuka,
                d["zenjitsuhi_per"],
                d["dekidaga"],
                market_cap,
                vola,
                sell_press,
                signal,
                tags,
                kessanbi,
                score_gyoseki,
                shihyo_pt,
                mom_pt,
                funda_pt,
                major_theme,
                overview,
            ]
            # ニュース列（最大3件）
            news_list = news_by_code.get(d["code_s"], [])
            for i in range(3):
                if i < len(news_list):
                    date_e, type_e, heading, url = news_list[i]
                    # 見出し内のダブルクォートをエスケープ
                    heading = heading.replace('"', '""')
                    cell = '=HYPERLINK("%s","%s %s %s")' % (url, date_e, type_e, heading)
                    row.append(cell)
                else:
                    row.append("")
            rows.append(row)
        else:
            try:
                log_print(
                    "%s %s [%s] %s %s(%s) %d(%s) %d | %d万 %d億"
                    % (
                        code,
                        stock_name,
                        origin,
                        market,
                        sector,
                        # sector_detail,
                        kabuka,
                        d["zenjitsuhi_per"],
                        d["dekidaga"],
                        purchase_money,
                        market_cap,
                    )
                )
                log_print(
                    "    %.2f %d | %d %d %d"
                    % (vola, sell_press, score_gyoseki, shihyo_pt, mom_pt)
                )
                log_print("    %s" % overview)
            except TypeError as e:
                log_print("表示エラー", e)

    log_print()

    def score_func(t):
        code_s = t["code_s"]
        stock = stocks[code_s]
        score_gyoseki = stock.get("score_gyoseki", 0)
        score_shihyo = stock.get("shihyo_pt", 0)
        score_mom = stock.get("momentum_pt", 0)
        return score_gyoseki * 0.5 + score_shihyo * 0.2 + score_mom * 0.3

    if TO_CSV:
        rows.append(["【本日銘柄】"])
    else:
        log_print("【本日銘柄】")
    # 今日のものを出力
    today_list_show = sorted(today_only_list, key=score_func, reverse=True)
    [puts_detail(d) for d in today_list_show]

    log_print()
    if TO_CSV:
        rows.append(["【本日既出銘柄】"])
    else:
        log_print("【本日既出銘柄】")
    today_already_list_sort = sorted(today_already_list, key=score_func, reverse=True)
    [puts_detail(d) for d in today_already_list_sort]
    rows.append(["【過去銘柄】"])
    already_only_list_sort = sorted(already_only_list, key=score_func, reverse=True)
    [puts_detail(d) for d in already_only_list_sort]

    # CSV書き込み
    if TO_CSV:
        shintakane_result_csv = os.path.join(
            DATA_DIR,
            "shintakane_result_data/shintakane_result_%02d%02d%02d.csv"
            % (latest_csv_dt.year % 2000, latest_csv_dt.month, latest_csv_dt.day),
        )
        log_print(
            "結果CSV書き込み: %s (日付=%s, 本日銘柄=%d, 過去銘柄=%d, 行数=%d)"
            % (shintakane_result_csv, latest_csv_dt.date(),
               len(today_only_list), len(already_only_list), len(rows))
        )
        with open(shintakane_result_csv, "w", encoding="utf-8") as f:
            shintakane_result_csv_w = csv.writer(f)
            shintakane_result_csv_w.writerows(rows)

        shutil.copy2(
            shintakane_result_csv,
            os.path.join(DATA_DIR, "shintakane_result_data/shintakane_result.csv"),
        )
        _archive_old_result_csvs()

    # マーケット情報を表示
    # TODO: yahooUSのhtml形式が変わったようなので対応するまで封印
    # print "マーケット", "-"*10
    # import analyze_market
    # analyze_market.analyze_market()


def convert_kabutan_pts_html(html, max_rows=20):
    """株探のPTSナイトランキングHTMLをパースしてCSV行リストを返す

    カラム構成は新高値CSVと同じ8カラム:
    rank, "code_s name", market, sector, kabuka(PTS株価), zenjitsuhi, zenjitsuhi_per, dekidaga

    出来高1000未満の銘柄はフィルタする（薄商い銘柄を除外）
    """
    rows = []
    m_table = re.search(
        r'<table class="stock_table st_market">(.*?)</table>', html, re.S
    )
    if not m_table:
        return rows
    body = m_table.group(0)
    rank = 1
    for m in re.finditer(
        r'<td class="tac">(.*?)</td>.*?'
        r'<th scope="row" class="tal">(.*?)</th>.*?'
        r'<td class="tac">(.*?)</td>.*?'  # 市場
        r'<td>(.*?)</td>.*?'  # 通常終値
        r'<td>(.*?)</td>.*?'  # PTS株価
        r'<td class="w61">(.*?)</td.*?'  # 前日比
        r'<td class="w50">(.*?)</td>.*?'  # 前日比%
        r'<td>(.*?)</td>',  # 出来高
        body,
        re.S,
    ):
        if rank > max_rows:
            break
        code = re.search(r"\d[0-9a-zA-Z]\d[0-9A-Z]", m.group(1)).group(0)
        stock_name = m.group(2)
        market_name = m.group(3)
        # 通常終値は m.group(4)、PTS株価を使用
        kabuka = m.group(5)
        try:
            zenjitsuhi = re.search(
                r'<span class="(?:up|down)">(.*)</span>', m.group(6)
            ).group(1)
            zenjitsuhi_per = (
                re.search(
                    r'<span class="(?:up|down)">(.*)</span>', m.group(7)
                ).group(1)
                + "%"
            )
        except AttributeError:
            zenjitsuhi = 0
            zenjitsuhi_per = 0
        dekidaka = m.group(8)
        # 出来高1000未満の薄商い銘柄を除外
        try:
            if float(dekidaka.replace(",", "")) < 1000:
                continue
        except (ValueError, AttributeError):
            pass
        row = []
        row.append(str(rank))
        row.append(code + " " + stock_name)
        row.append(market_name)
        row.append("セクター")
        row.append(kabuka)
        row.append(zenjitsuhi)
        row.append(zenjitsuhi_per)
        row.append(dekidaka)
        rank += 1
        rows.append(row)
    return rows


def convert_kabutan_dekidakaup_html(html):
    rows = []
    body = re.search(
        r'<table class="stock_table st_market">(.*?)</table>', html, re.S
    ).group(0)
    # print body
    rank = 1
    for m in re.finditer(
        r'<td class="tac">(.*?)</td>.*?<th scope="row" class="tal">(.*?)</th>.*?<td class="tac">(.*?)</td>.*?<td>(.*?)</td>.*?<td>(.*?)</td>.*?<td>(.*?)</td>.*?<td>(.*?)</td>.*?<td>(.*?)</td>',
        body,
        re.S,
    ):
        # .*?<td class="w61">(.*?)</td.*?<td class="w50">(.*?)</td>
        # TODO: 英数字コード対応
        # code = re.search(r'\d\d\d\d', m.group(1)).group(0)
        code = re.search(r"\d[0-9a-zA-Z]\d[0-9A-Z]", m.group(1)).group(0)
        stock_name = m.group(2)
        market_name = m.group(3)
        kabuka = m.group(4)
        dekidaka = m.group(7)
        try:
            zenjitsuhi = re.search(r'<span class="(?:up|down)">(.*)</span>', m.group(6)).group(1)
            dekidaka_up = re.search(r'<span class="up">(.*)</span>', m.group(8)).group(
                1
            )
        except AttributeError:
            zenjitsuhi = 0
            dekidaka_up = 0

        # 前日比%を株価と前日比から算出
        zenjitsuhi_per = "0"
        if zenjitsuhi != 0:
            try:
                price_val = float(kabuka.replace(",", ""))
                zen_val = float(str(zenjitsuhi).replace(",", "").replace("+", ""))
                prev_price = price_val - zen_val
                if prev_price != 0:
                    per = zen_val / prev_price * 100
                    sign = "+" if per >= 0 else ""
                    zenjitsuhi_per = "%s%.2f%%" % (sign, per)
            except (ValueError, ZeroDivisionError):
                pass

        row = []
        row.append(str(rank))
        row.append(code + " " + stock_name)
        row.append(market_name)
        row.append("セクター")
        row.append(kabuka)
        row.append(zenjitsuhi)
        row.append(zenjitsuhi_per)  # 前日比%
        row.append(dekidaka)  # "出来高"
        row.append("0")  # 平均出来高
        row.append(dekidaka_up)  # 出来高前日比
        rank += 1
        rows.append(row)
    return rows


def convert_kabutan_shintakane_html(html):
    """
    株探の新高値htmlを解析してリストとして取得
    """
    rows = []
    body = re.search(
        r'<table class="stock_table st_market">(.*?)</table>', html, re.S
    ).group(0)
    # print body
    rank = 1
    for m in re.finditer(
        r'<td class="tac">(.*?)</td>.*?<th scope="row" class="tal">(.*?)</th>.*?<td class="tac">(.*?)</td>.*?<td>(.*?)</td>.*?<td>(.*?)</td>.*?<td class="w61">(.*?)</td.*?<td class="w50">(.*?)</td>',
        body,
        re.S,
    ):
        # 英数字コード対応
        # code = re.search(r'\d\d\d\d', m.group(1)).group(0)
        code = re.search(r"\d[0-9a-zA-Z]\d[0-9A-Z]", m.group(1)).group(0)
        stock_name = m.group(2)
        market_name = m.group(3)
        kabuka = m.group(4)
        try:
            zenjitsuhi = re.search(r'<span class="(?:up|down)">(.*)</span>', m.group(6)).group(1)
            zenjitsuhi_per = (
                re.search(r'<span class="(?:up|down)">(.*)</span>', m.group(7)).group(1) + "%"
            )
        except AttributeError:
            zenjitsuhi = 0
            zenjitsuhi_per = 0
        # print code, stock_name, market_name, kabuka, zenjitsuhi, zenjitsuhi_per
        row = []
        row.append(str(rank))
        row.append(code + " " + stock_name)
        row.append(market_name)
        row.append("セクター")
        row.append(kabuka)
        row.append(zenjitsuhi)
        row.append(zenjitsuhi_per)
        row.append("0")  # "出来高"
        rank += 1
        rows.append(row)
    return rows


def get_todays_dekidakaup(force=False):
    """本日の出来高増銘柄を株探からスクレイピングして
    csv2保存
    """
    log_print("=" * 30)
    log_print("出来高急増銘柄を更新します・・")
    latest_csv, _ = get_latest_dekidakaup_fname()
    if latest_csv and not force:
        latest_csv_dt = get_file_datetime(latest_csv)
        tdy = datetime.today()
        tdy = get_price_day(tdy)
        goodissue_dt = datetime(tdy.year, tdy.month, tdy.day, PRICE_HOUR)
        if latest_csv_dt > goodissue_dt:
            log_debug(
                "本日分のcsvは取得済みです",
                latest_csv,
                latest_csv_dt,
                "goodissue",
                goodissue_dt,
            )
            return

    log_print("----> 株探から出来高急増情報を取得します・・")
    URL_KABUTAN_DEKIDAKA = "https://kabutan.jp/tansaku/"
    QUERY = "?mode=2_0311&market=0&capitalization=-1&stc=v3&stm=1&page=%d"
    cache_dir = os.path.join(DATA_DIR, "today_stocks", "html_cache")
    path_dekidaka = os.path.join(
        cache_dir, get_http_cachname(URL_KABUTAN_DEKIDAKA + QUERY % 1)
    )
    htmls = []
    try:
        cach_dt = get_file_datetime(path_dekidaka)
        latest_html = file_read(path_dekidaka)
        # 更新日付を取得
        latest_date_m = re.search(
            r'<div class="meigara_count">.*(\d\d\d\d)年(\d\d)月(\d\d)日.*?</div>',
            latest_html,
            re.S,
        )  # re.S:改行を含む
        cach_dt = datetime(
            int(latest_date_m.group(1)),
            int(latest_date_m.group(2)),
            int(latest_date_m.group(3)),
        )
        useCache = cach_dt.date() >= datetime.today().date()
        # TODO: ↑土日も取得してしまう
        log_debug("株探 出来高急増キャシュ：", cach_dt, useCache)
    except (IOError, OSError) as e:
        log_warning("出来高急増ファイルがない", e)
        useCache = False
    html = http_get_html(
        URL_KABUTAN_DEKIDAKA + QUERY % 1, use_cache=useCache, cache_dir=cache_dir
    )
    htmls.append(html)
    # 更新日付
    date_m = re.search(
        r'<div class="meigara_count">.*(\d\d\d\d)年(\d\d)月(\d\d)日.*?</div>',
        html,
        re.S,
    )
    date = date_m.group(1) + date_m.group(2) + date_m.group(3)
    date = date[2:]
    log_debug("株探 出来高急増更新日：", date)
    # ページ分のhtmlを取得
    # ページ数を取得
    page_div = re.search(r'<div class="pagination">(.*?)</div>', html, re.S).group(0)
    pages = [int(m.group(1)) for m in re.finditer(r"page=(\d)", page_div)]
    page_count = max(pages)
    log_debug("ページ数：", page_count)
    with use_requests_session():
        for p in range(page_count):
            if p < 1:
                continue  # 1ページ目は取得済み
            html = http_get_html(
                URL_KABUTAN_DEKIDAKA + QUERY % (p + 1),
                use_cache=useCache,
                cache_dir=cache_dir,
            )
            htmls.append(html)

    rows = []
    for html in htmls:
        rows += convert_kabutan_dekidakaup_html(html)

    # 新高値情報リストを.csvファイルに保存
    csv_fname = os.path.join(DATA_DIR, "today_stocks/dekidakaup_" + date + ".csv")
    csv_w = csv.writer(
        open(csv_fname, "w", encoding="utf-8")
    )  # python3ではwbではなく、テキストモードで読み書き
    csv_w.writerows(rows)
    log_print("今日の出来高急増を%sに保存しました" % csv_fname)
    _archive_old_csvs("dekidakaup")
    log_print("<---- 取得完了")


def get_todays_shintakane(force=False):
    """本日の新高値情報を株探から取得し、
    csvファイルに保存する
    """
    log_print("=" * 30)
    log_print("新高値銘柄を更新します・・")
    latest_csv, _ = get_latest_shintakane_fname()
    if latest_csv and not force:
        latest_csv_dt = get_file_datetime(latest_csv)
        tdy = get_price_day(datetime.today())
        goodissue_dt = datetime(tdy.year, tdy.month, tdy.day, PRICE_HOUR)
        if latest_csv_dt > goodissue_dt:
            log_debug(
                "本日分のcsvは取得済みです",
                latest_csv,
                latest_csv_dt,
                "goodissue",
                goodissue_dt,
            )
            return

    log_print("----> 株探から新高値情報を取得します・・")
    URL_KABUTAN_SHINTAKANE = "https://kabutan.jp/warning/"
    # QUERY = "?mode=3_3&market=0&capitalization=-1&stc=&stm=0&page=%d"
    QUERY = "record_w52_high_price?market=0&capitalization=-1" "&stc=&stm=0&page=%d"
    # 最新キャッシュ取得日を取得
    cache_dir = os.path.join(DATA_DIR, "today_stocks", "html_cache")
    try:
        latest_html = file_read(
            os.path.join(
                cache_dir, get_http_cachname(URL_KABUTAN_SHINTAKANE + QUERY % 1)
            )
        )
        latest_date_m = re.search(
            r'<div class="meigara_count">.*(\d\d\d\d)年(\d\d)月(\d\d)日.*?</div>',
            latest_html,
            re.S,
        )  # re.S:改行を含む
        cach_dt = datetime(
            int(latest_date_m.group(1)),
            int(latest_date_m.group(2)),
            int(latest_date_m.group(3)),
        )
        useCache = cach_dt.date() >= datetime.today().date()
        log_debug("株探新高値 キャシュ：", cach_dt, useCache)
    except IOError:
        useCache = False
    # 最初のページ
    htmls = []
    html = http_get_html(
        URL_KABUTAN_SHINTAKANE + QUERY % 1, use_cache=useCache, cache_dir=cache_dir
    )
    htmls.append(html)
    # 更新日付
    date_m = re.search(
        r'<div class="meigara_count">.*(\d\d\d\d)年(\d\d)月(\d\d)日.*?</div>',
        html,
        re.S,
    )  # re.S:改行を含む
    date = date_m.group(1)[-2:] + date_m.group(2) + date_m.group(3)
    log_debug("株探新高値更新日：", date)
    # ページ分のhtmlを取得
    # ページ数を取得
    try:
        page_div = re.search(r'<div class="pagination">(.*?)</div>', html, re.S).group(
            0
        )
        pages = [int(m.group(1)) for m in re.finditer(r"page=(\d)", page_div)]
        page_count = max(pages)
    except AttributeError:
        log_debug("ページ情報がhtmlにないため1とする")
        page_count = 1
    for p in range(page_count):
        if p < 1:
            continue  # 1ページ目は取得済み
        html = http_get_html(
            URL_KABUTAN_SHINTAKANE + QUERY % (p + 1),
            use_cache=useCache,
            cache_dir=cache_dir,
        )
        htmls.append(html)
    # 新高値htmlからデータを保持
    rows = []
    for html in htmls:
        rows += convert_kabutan_shintakane_html(html)

    # 新高値情報リストを.csvファイルに保存
    csv_fname = os.path.join(DATA_DIR, "today_stocks", "shintakane_" + date + ".csv")
    csv_w = csv.writer(
        open(csv_fname, "w", encoding="utf-8")
    )  # python3ではwbではなく、テキストモードで読み書き
    csv_w.writerows(rows)
    log_print("今日の新高値を%sに保存しました" % csv_fname)
    _archive_old_csvs("shintakane")

    log_print("<---- 取得完了")


URL_KABUTAN_PTS_UP = "https://kabutan.jp/warning/pts_night_price_increase"
URL_KABUTAN_PTS_DOWN = "https://kabutan.jp/warning/pts_night_price_decrease"


def _fetch_pts_page_html(base_url, page, cache_dir, force=False):
    """株探PTSランキングの指定ページHTMLを取得して返す

    page=1 はクエリパラメータなし、page>=2 は ?page=N を付ける。
    通常はキャッシュ HTML の日付を見て当日分があれば再利用する (既存仕様)。
    force=True の場合はキャッシュ判定をスキップして必ず HTTP で再取得する
    (refresh_pts 経由の「最新PTS反映」用途で使う)。
    """
    url = base_url if page == 1 else f"{base_url}?page={page}"
    if force:
        return http_get_html(url, use_cache=False, cache_dir=cache_dir)
    use_cache = False
    try:
        latest_html = file_read(os.path.join(cache_dir, get_http_cachname(url)))
        latest_date_m = re.search(
            r'<div class="meigara_count">.*(\d\d\d\d)年(\d\d)月(\d\d)日.*?</div>',
            latest_html,
            re.S,
        )
        cach_dt = datetime(
            int(latest_date_m.group(1)),
            int(latest_date_m.group(2)),
            int(latest_date_m.group(3)),
        )
        use_cache = cach_dt.date() >= get_price_day(datetime.today()).date()
        log_debug("株探PTS キャッシュ：", url, cach_dt, use_cache)
    except (IOError, OSError, AttributeError):
        use_cache = False
    return http_get_html(url, use_cache=use_cache, cache_dir=cache_dir)


def get_todays_pts(force=False):
    """本日のPTSナイトランキングを株探から取得し、CSVに保存する

    値上がり page=1, page=2(各 max_rows=30) と値下がり page=1(max_rows=15)
    を統合した 1 ファイルに保存する。rank は値上がり 1〜N → 値下がり N+1〜M で連番。
    日付は値上がり page=1 の `<div class="meigara_count">` から取得。
    """
    log_print("=" * 30)
    log_print("PTSナイトランキングを更新します・・")
    latest_csv, _ = get_latest_pts_fname()
    if latest_csv and not force:
        latest_csv_dt = get_file_datetime(latest_csv)
        tdy = datetime.today()
        tdy = get_price_day(tdy)
        goodissue_dt = datetime(tdy.year, tdy.month, tdy.day, PRICE_HOUR)
        if latest_csv_dt > goodissue_dt:
            log_debug(
                "本日分のPTS CSVは取得済みです",
                latest_csv,
                latest_csv_dt,
                "goodissue",
                goodissue_dt,
            )
            return

    log_print("----> 株探からPTSランキングを取得します・・")
    cache_dir = os.path.join(DATA_DIR, "today_stocks", "html_cache")

    # 値上がり page=1 を取得し、日付ヘッダーを抽出
    # force=True の場合は HTML キャッシュも無効化して必ず HTTP 取得する
    html_up_p1 = _fetch_pts_page_html(URL_KABUTAN_PTS_UP, 1, cache_dir, force=force)
    date_m = re.search(
        r'<div class="meigara_count">.*(\d\d\d\d)年(\d\d)月(\d\d)日.*?</div>',
        html_up_p1,
        re.S,
    )
    if not date_m:
        log_warning("PTSランキングの日付を取得できません")
        return
    date = date_m.group(1)[-2:] + date_m.group(2) + date_m.group(3)
    log_debug("株探PTS更新日：", date)

    # 値上がり page=2 と値下がり page=1 を取得
    html_up_p2 = _fetch_pts_page_html(URL_KABUTAN_PTS_UP, 2, cache_dir, force=force)
    html_down_p1 = _fetch_pts_page_html(URL_KABUTAN_PTS_DOWN, 1, cache_dir, force=force)

    # パース (値上がり 2 ページ合算で max_rows=30、値下がり 1 ページで max_rows=15)
    up_rows = convert_kabutan_pts_html(html_up_p1, max_rows=30)
    remaining_up = max(0, 30 - len(up_rows))
    if remaining_up > 0:
        up_rows += convert_kabutan_pts_html(html_up_p2, max_rows=remaining_up)
    down_rows = convert_kabutan_pts_html(html_down_p1, max_rows=15)

    # rank を値上がり 1..N → 値下がり N+1..M で連番に振り直す
    merged_rows = []
    for i, row in enumerate(up_rows + down_rows, start=1):
        row[0] = str(i)
        merged_rows.append(row)

    csv_fname = os.path.join(DATA_DIR, "today_stocks", "pts_" + date + ".csv")
    with open(csv_fname, "w", encoding="utf-8") as f:
        csv_w = csv.writer(f)
        csv_w.writerows(merged_rows)
    log_print(
        "今日のPTSランキングを%sに保存しました (値上がり%d件・値下がり%d件)"
        % (csv_fname, len(up_rows), len(down_rows))
    )
    _archive_old_csvs("pts")
    log_print("<---- 取得完了")


def update_todays_news():
    """本日の銘柄（新高値・出来高急増・PTS）のニュースを収集する

    main()のupdateフェーズから呼び出す。analyzeモードでは呼ばれない。
    """
    import disclosure

    log_print("=" * 30)
    log_print("本日の銘柄ニュースを収集します・・")

    # 本日の各CSVから銘柄コードリストを生成
    code_s_list = []
    shintakane_csv, _ = get_latest_shintakane_fname()
    if shintakane_csv:
        code_s_list += [d["code_s"] for d in search_fromcsv(shintakane_csv)]
    dekidakaup_csv, _ = get_latest_dekidakaup_fname()
    if dekidakaup_csv:
        code_s_list += [d["code_s"] for d in search_fromcsv_dekidakaup(dekidakaup_csv)]
    pts_csv, _ = get_latest_pts_fname()
    if pts_csv:
        code_s_list += [d["code_s"] for d in search_fromcsv_pts(pts_csv)]
    # 重複除去
    code_s_list = list(set(code_s_list))

    if not code_s_list:
        log_print("ニュース収集対象銘柄がありません")
        return

    log_print("ニュース収集対象: %d銘柄" % len(code_s_list))
    disclosure.update_disclosure_for_today(code_s_list)
    log_print("<---- ニュース収集完了")


def parse_kessan_html(html):
    """決算ページのhtmlを解析して、決算修正と決算発表の
    リストを返す
    決算修正と決算発表のhtmlは同じフォーマットなので、
    wordを変えることで両方取得できる"""

    def re_search_kessan(word, body_html):
        kessan_list = []
        # 24.3 フォーマット変更対応
        re_expr = (
            r'<td class="news_time"><time datetime="(.*?)T.*?">.*?</time></td>.*?<td><div class=".*?%s.*?" data-code="(.*?)">.*?</div></td>.*?<td><a href="(.*?)">(.*?)</a></td>'
            % word
        )
        for m in re.finditer(
            re_expr, body_html, re.S
        ):  # .decode('utf-8'): python3ではhtmlはbytes型なのでdecodeする?
            date = m.group(1).replace("-", "/")
            # datetime.strptime(date, "%Y/%m/%d")
            code_s = m.group(2)
            link = m.group(3)
            summary = m.group(4)
            kessan_list.append((code_s, date, link, summary))
        if not kessan_list:
            log_warning("決算ページフォーマット変更?")
        return kessan_list

    # 決算情報のテーブルは1ページに `s_news_list mgbt0` と `s_news_list mgt0` の
    # 2つに分かれている。両方を連結して対象にしないと後半テーブルの記事が漏れる
    bodies = re.findall(
        r'<table class="s_news_list[^"]*">(.*?)</table>', html, re.S
    )
    body_html = "".join(bodies)
    mod_lst = re_search_kessan("ctg3_ks", body_html)
    log_print("決算修正:", [item[:2] for item in mod_lst])

    announce_lst = re_search_kessan("ctg3_kk", body_html)
    log_print("決算発表:", [item[:2] for item in announce_lst])
    return mod_lst, announce_lst


# ------------------------------
# 決算関係
# ------------------------------
def get_todays_kessan_list(positive=False):
    cache_csv_path = os.path.join(DATA_DIR, "todays_kessan_data", "todays_kessan.csv")
    csv_r = csv.reader(
        open(cache_csv_path, "r", encoding="utf-8")
    )  # python3ではrbではなくrで開く
    code_s_lst = []
    for row in csv_r:
        if kessan.is_positive_kessan(row[3]):
            code_s_lst.append(row[0])
    return code_s_lst


def _migrate_kessan_html_cache(kessan_dir, cache_dir):
    """旧パス(todays_kessan_data/)のHTMLキャッシュをhtml_cache/に移動"""
    for fname in os.listdir(kessan_dir):
        if fname.startswith("todays_kessan_page_") and fname.endswith(".html"):
            shutil.move(os.path.join(kessan_dir, fname), os.path.join(cache_dir, fname))


def update_todays_kessan():
    """決算速報URLを解析して銘柄コード更新リストにする"""
    modify_lst = []
    announce_lst = []
    kessan_dir = os.path.join(DATA_DIR, "todays_kessan_data")
    cache_dir = os.path.join(kessan_dir, "html_cache")
    os.makedirs(cache_dir, exist_ok=True)
    # 旧パスからの移行（初回のみ）
    _migrate_kessan_html_cache(kessan_dir, cache_dir)
    cache_csv_path = os.path.join(kessan_dir, "todays_kessan.csv")
    log_print("-" * 30)
    log_print("決算発表/修正に対するDB更新")
    log_print("-" * 30)
    # とりあえず、本日分までページを読むことにする
    page_max = 33  # 最大確認ページ数
    before_day = 2  # 本日からさかのぼって確認する日数
    with use_requests_session():
        for p in range(page_max):
            page = p + 1
            TODAYS_KESSAN_URL = "https://kabutan.jp/news/?page=%d" % page
            cache_fname = "todays_kessan_page_%d.html" % page
            cache_path = os.path.join(cache_dir, cache_fname)
            # 1ページの日付でキャッシュを使うか判定
            # if page == 1:
            use_cache = False
            if os.path.exists(cache_path):
                cache_date = get_price_day(get_file_datetime(cache_path))

                tdy_date = get_price_day(datetime.today())
                if os.path.exists(cache_path) and tdy_date <= cache_date:
                    use_cache = True
                log_print(
                    "%dページ決算発表キャッシュ日付:%s キャッシュ:%s"
                    % (page, cache_date, use_cache)
                )

            kessan_html = http_get_html(
                TODAYS_KESSAN_URL,
                use_cache=use_cache,
                cache_dir=cache_dir,
                cache_fname=cache_fname,
            )
            # print ux_cmd_head(kessan_html)
            # 決算htmlの日付を取得
            mod, announce = parse_kessan_html(kessan_html)
            # print mod, announce
            modify_lst += mod
            announce_lst += announce
            if not mod and not announce:
                # 接続失敗や Kabutan のフォーマット変更で当該ページから何も取れなかった場合、
                # ループを継続しても次ページ以降も同様に失敗する可能性が高いので打ち切る。
                # 累積 (modify_lst / announce_lst) ではなく今回のページ (mod / announce) を
                # 見ることで、2 ページ目以降の取得失敗も検出できる。
                # これまで取得済みの内容で後続処理 (CSV 書き込み・DB 反映) に進む。
                log_warning(
                    "%dページで決算データを 1 件も取得できなかったため打ち切ります" % page
                )
                break
            if len(modify_lst) > 0:
                current_day = datetime.strptime(modify_lst[-1][1], "%Y/%m/%d").date()
            else:
                current_day = datetime.strptime(announce_lst[-1][1], "%Y/%m/%d").date()
            today = datetime.today().date()
            kessan_ge_day = today - timedelta(before_day)
            log_print(
                "決算ページ:%d 今読んでいる決算日付:%s ここまで取得日:%s"
                % (page, current_day, kessan_ge_day)
            )
            if p > 0 and kessan_ge_day > current_day:
                break

    # CSVキャッシュに保存
    with open(
        cache_csv_path, "w", encoding="utf-8"
    ) as f:  # python3ではwbではなく、テキストモードで読み書き
        csv_w = csv.writer(f)
        kessan_lst = modify_lst + announce_lst
        csv_w.writerows(kessan_lst)
        log_print(cache_csv_path, "に保存しました")

    # ---- DBに反映
    stocks = stock_db.load_stock_db()
    # raise "hoge"
    for item in modify_lst:
        code_s = item[0]
        mod_date = item[1]
        try:
            stocks[code_s]["kessan_mod_date"] = mod_date
            stocks[code_s]["kessan_announce"] = "修正," + item[2] + "," + item[3]
            log_print(
                "決算修正:", code_s, stocks[code_s]["stock_name"], mod_date, item[3]
            )
        except KeyError:
            log_print(code_s, "はDBにありません")
    for item in announce_lst:
        code_s = item[0]
        announce_date = item[1]
        try:
            kessanbi = stocks[code_s].get("kessanbi")
            if kessanbi and kessanbi != announce_date:
                stocks[code_s]["kessanbi"] = announce_date
                log_print("決算発表日更新", code_s, announce_date)
            # kessanbi は次回予定日に上書きされ得るため、直近決算実績日は
            # 別フィールドで確実に保持する (スナップショットの決算日ラベルに使う)
            stocks[code_s]["kessan_jisseki_date"] = announce_date
            stocks[code_s]["kessan_announce"] = "発表," + item[2] + "," + item[3]
        except KeyError:
            log_print(code_s, "はDBにありません")
            continue
        log_print(
            "決算発表:",
            code_s,
            stocks[code_s].get("stock_name", "銘柄名不明"),
            announce_date,
            item[3],
        )
    stock_db.save_stock_db(stocks)
    # ついでにmake_market_dbで表示される監視銘柄の決算日付更新
    update_pf_kessan_db(stocks)


def update_pf_kessan_db(stocks):
    log_print("-" * 10, "監視銘柄決算データ更新", "-" * 10)
    import kessan

    kessan.save_pf_kessan_db(stocks)


def _credit_expected_latest_date(today):
    """信用評価損益率で期待する latest.date を返す。

    元データは週次・金曜日付だが、公表は翌週水曜ごろまで遅れる。
    そのため「直近金曜の翌水曜以降」になったら、その金曜を期待値にする。
    祝日は考慮しない。
    """
    days_since_friday = (today.weekday() - 4) % 7
    friday = today - timedelta(days=days_since_friday)
    if today < friday + timedelta(days=5):
        friday -= timedelta(days=7)
    return friday.isoformat()


def _credit_cache_is_fresh(out_path, today):
    """credit_balance.json が today 時点で取得不要なら True。

    generated_at が today と同日でも、latest.date が期待される金曜に追いついていなければ
    再取得する。早朝に古い週次データでキャッシュし、同日中に元データが更新された場合の
    取り逃しを避けるため。
    """
    if not os.path.exists(out_path):
        return False
    try:
        with open(out_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        gen_at = payload.get("generated_at")
        if not gen_at:
            return False
        gen_date = datetime.fromisoformat(gen_at).date()
        latest_date = (payload.get("latest") or {}).get("date")
        if not latest_date:
            return False
    except (OSError, ValueError, KeyError, AttributeError):
        return False
    if gen_date != today:
        return False
    return latest_date >= _credit_expected_latest_date(today)


def _saved_latest_date(out_path):
    """保存済み JSON の latest.date ("YYYY-MM-DD") を返す。無い/壊れていれば None。

    日次データ (新高安・VI・F&G) で「保存済みが最新営業日に追いついているか」を
    判定するために使う。取得前スキップ (_recent_weekday との比較) と
    取得後の巻き戻し防止ガードの両方で参照する。
    """
    if not os.path.exists(out_path):
        return None
    try:
        with open(out_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        d = (payload.get("latest") or {}).get("date")
    except (OSError, ValueError, KeyError, AttributeError):
        return None
    return d or None


def _fgjp_has_missing_component(out_path):
    """保存済み fear_greed_jp.json の最新エントリに None 成分があれば True を返す。

    VI 取得の一時失敗などで成分が欠けたまま保存されると、latest.date だけを見る
    スキップ判定では翌営業日まで欠損が残り market ページに "—" が出続ける。
    欠損日は再取得させるためのガード。読めない/成分が無い場合は False (従来動作)。
    """
    if not os.path.exists(out_path):
        return False
    try:
        with open(out_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        components = (payload.get("latest") or {}).get("components") or {}
    except (OSError, ValueError, AttributeError):
        return False
    return any(v is None for v in components.values())


def _recent_weekday(now):
    """now (datetime) から見た「期待される最新営業日」を "YYYY-MM-DD" で返す。

    日次データの取得前スキップで「保存済みが最新営業日に追いついているか」を
    祝日カレンダー無しで近似判定するために使う。2段階で補正する:
      1. 17時カットオーバー (get_price_day): 17時前は前日 (市場データ未確定のため)。
      2. 土日補正: 土→前金曜、日→前々金曜。
    祝日は判定しない (カレンダー不要)。祝日当日・祝日翌営業日17時前は基準が祝日に
    なり saved とズレて毎回 fetch するが、頻度極小のため割り切る (Simplicity First)。
    """
    d = get_price_day(now)  # 17時カットオーバー済みの date
    wd = d.weekday()  # 月=0 .. 日=6
    if wd >= 5:  # 土(5)/日(6) は直前の金曜へ
        d -= timedelta(days=wd - 4)
    return d.isoformat()


def update_credit_balance():
    """信用評価損益率 (2市場) を nikkei225jp.com から取得して JSON 保存 (issue #211)。

    キャッシュ: generated_at が今日と同日なら HTTP 取得をスキップする。
    取得失敗時は log_warning で残し、既存ファイルがあればそのまま使う。
    デイリー全体は止めない。
    """
    import market_breadth

    out_path = os.path.join(DATA_DIR, "code_rank_data", "credit_balance.json")
    today = get_price_day(datetime.today())
    if _credit_cache_is_fresh(out_path, today):
        latest = _saved_latest_date(out_path)
        expected = _credit_expected_latest_date(today)
        log_print(
            "---- 信用評価損益率 キャッシュ有効のためスキップ "
            f"(generated_at={today.isoformat()} latest={latest} expected={expected})"
        )
        return

    log_print("----> 信用評価損益率 (2市場) 更新")
    try:
        rows = market_breadth.fetch_credit_balance_weekly()
    except Exception as e:
        log_warning(f"[credit_balance] 取得失敗のためスキップ: {e}")
        return
    if not rows:
        log_warning("[credit_balance] 取得結果が空")
        return
    history = rows[-30:]
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": "nikkei225jp.com (2市場・日経新聞算出)",
        "latest": history[-1],
        "history": history,
    }
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    log_print(
        f"<---- 信用評価損益率 更新完了 latest={history[-1]['date']} "
        f"eval={history[-1]['credit_eval_rate']}%"
    )


CREDIT_DAILY_EST_FILE = "credit_daily_est.json"
# 銘柄ごとの信用残 (日ごとに1ファイル、期限なし)。JPX は5営業日より前を消すので取り直せない (issue #612)
CREDIT_BY_ISSUE_DIR = "credit_by_issue"


def _save_credit_by_issue(day, url, balances):
    """銘柄ごとの信用残を code_rank_data/credit_by_issue/YYYY-MM-DD.json.gz に保存する (issue #612)。

    同じ日のファイルがあれば書かない (後から値が変わらないように)。一時ファイルから差し替える。
    """
    import gzip

    path = os.path.join(DATA_DIR, "code_rank_data", CREDIT_BY_ISSUE_DIR, f"{day}.json.gz")
    if os.path.exists(path):
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {"date": day, "source": url,
               "columns": ["buy_shares", "buy_amount", "sell_shares", "sell_amount"],
               "issues": balances}
    tmp = path + ".tmp"
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)
    log_print(f"<---- 銘柄ごとの信用残 {day} {len(balances)}銘柄を保存")


def update_credit_daily_estimate():
    """JPX の銘柄別信用取引残高 (日次) から信用評価損益率を推計して追記する (issue #600)。

    JPX には直近5営業日分しか置かれず遡れないため、history は切らずに貯める。
    記録済みの基準日は取り直さない (分割の扱いなどで、後から値が変わらないように)。
    初回や、バッチが数日止まった後は、置かれている未記録の日をまとめて埋める (1日約2分)。
    取得失敗時は log_warning で残してスキップし、デイリー全体は止めない。
    同じ PDF から銘柄ごとの信用残も保存する (issue #612)。推計が記録済みでも、そのファイルが無い日は読み直す。
    """
    import market_breadth

    out_path = os.path.join(DATA_DIR, "code_rank_data", CREDIT_DAILY_EST_FILE)
    history = []
    if os.path.exists(out_path):
        try:
            with open(out_path, "r", encoding="utf-8") as f:
                history = json.load(f).get("history") or []
        except (OSError, ValueError, AttributeError) as e:
            # 壊れたファイルを上書きすると貯めた記録を失うので、取りに行かずに止める
            log_warning(f"[credit_daily_est] 読み込み失敗のためスキップ: {e}")
            return
    recorded = {h["date"] for h in history}
    try:
        listed = market_breadth.list_margin_daily_pdf_urls()
    except Exception as e:
        log_warning(f"[credit_daily_est] 一覧の取得失敗のためスキップ: {e}")
        return
    by_issue_dir = os.path.join(DATA_DIR, "code_rank_data", CREDIT_BY_ISSUE_DIR)
    # 推計が記録済みでも、銘柄ごとの信用残 (#612) が無い日は PDF を読み直す
    todo = [(d, url) for d, url in listed
            if d not in recorded or not os.path.exists(os.path.join(by_issue_dir, f"{d}.json.gz"))]
    if not todo:
        log_print(f"---- 信用評価損益率 (日次推計) 記録済みのためスキップ (latest={max(recorded, default=None)})")
        return

    log_print(f"----> 信用評価損益率 (日次推計) 更新: {', '.join(d for d, _ in todo)}")
    for listed_day, url in todo:
        try:
            base_day, holdings, balances = market_breadth.fetch_margin_by_issue(url)
        except Exception as e:
            log_warning(f"[credit_daily_est] {listed_day} の取得失敗のためスキップ: {e}")
            continue
        try:
            _save_credit_by_issue(base_day, url, balances)
        except OSError as e:
            log_warning(f"[credit_by_issue] {base_day} の保存失敗: {e}")
        if base_day in recorded:
            continue  # 推計は記録済み (銘柄ごとの信用残だけ取り直した日)
        try:
            codes = market_breadth.top_codes_by_amount(holdings)
            closes, split = market_breadth.fetch_closes_for_margin(codes, base_day)
        except Exception as e:
            log_warning(f"[credit_daily_est] {listed_day} の取得失敗のためスキップ: {e}")
            continue
        if base_day != listed_day:
            log_warning(f"[credit_daily_est] ファイル名 {listed_day} と基準日 {base_day} が違う")
        if split:
            log_warning(f"[credit_daily_est] {base_day} 基準日後に分割があり外した: {', '.join(split)}")
        rate, coverage = market_breadth.estimate_credit_eval_rate(holdings, closes)
        if rate is None or base_day in recorded:
            log_warning(f"[credit_daily_est] {base_day} は推計できない、または記録済み")
            continue
        if coverage < market_breadth.CREDIT_EST_MIN_COVERAGE:
            # 記録すると取り直さないので、欠けた値を残さず次の実行に回す
            log_warning(
                f"[credit_daily_est] {base_day} はカバー率 {coverage:.1%} で低すぎるため記録しない "
                f"(est={rate:.2f}% n={len(closes)})"
            )
            continue
        history.append({
            "date": base_day,
            "est_rate": round(rate, 2),
            "coverage": round(coverage, 3),
            "n_codes": len(closes),
        })
        recorded.add(base_day)
        history.sort(key=lambda h: h["date"])
        payload = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "source": "JPX 銘柄別信用取引残高 (東証) と yfinance の終値から推計",
            "latest": history[-1],
            "history": history,
        }
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        # 遡って取り直せない記録なので、書き込み途中で止まっても壊れないようアトミックに差し替える
        file_write(out_path, json.dumps(payload, ensure_ascii=False, indent=2))
        log_print(
            f"<---- 信用評価損益率 (日次推計) {base_day} est={rate:.2f}% "
            f"coverage={coverage:.1%} n={len(closes)}"
        )


def update_new_high_low():
    """年初来 新高値/新安値 銘柄数を nikkei225jp.com から取得して JSON 保存 (issue #292)。

    キャッシュ・失敗時の扱いは update_credit_balance と同じ (デイリー全体は止めない)。
    """
    import market_breadth

    out_path = os.path.join(DATA_DIR, "code_rank_data", "new_high_low.json")

    saved_latest = _saved_latest_date(out_path)
    if saved_latest is not None and saved_latest >= _recent_weekday(datetime.now()):
        log_print(f"---- 新高値新安値 最新営業日を保持済みのためスキップ (saved={saved_latest})")
        return

    log_print("----> 新高値新安値 更新")
    try:
        rows = market_breadth.fetch_new_high_low()
    except Exception as e:
        log_warning(f"[new_high_low] 取得失敗のためスキップ: {e}")
        return
    if not rows:
        log_warning("[new_high_low] 取得結果が空")
        return
    fetched_latest = rows[-1]["date"]
    if saved_latest is not None and saved_latest > fetched_latest:
        log_print(f"---- 新高値新安値 保存済みが新しいためスキップ (saved={saved_latest} fetched={fetched_latest})")
        return
    history = rows[-30:]
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": "nikkei225jp.com (new.php)",
        "latest": history[-1],
        "history": history,
    }
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    log_print(
        f"<---- 新高値新安値 更新完了 latest={history[-1]['date']} "
        f"高={history[-1]['new_high']} 安={history[-1]['new_low']}"
    )


def update_nikkei_vi():
    """日経VI (恐怖指数) を nikkei225jp.com から取得して JSON 保存 (issue #292)。

    キャッシュ・失敗時の扱いは update_credit_balance と同じ (デイリー全体は止めない)。
    """
    import market_breadth

    out_path = os.path.join(DATA_DIR, "code_rank_data", "nikkei_vi.json")

    saved_latest = _saved_latest_date(out_path)
    if saved_latest is not None and saved_latest >= _recent_weekday(datetime.now()):
        log_print(f"---- 日経VI 最新営業日を保持済みのためスキップ (saved={saved_latest})")
        return

    log_print("----> 日経VI 更新")
    try:
        rows = market_breadth.fetch_nikkei_vi()
    except Exception as e:
        log_warning(f"[nikkei_vi] 取得失敗のためスキップ: {e}")
        return
    if not rows:
        log_warning("[nikkei_vi] 取得結果が空")
        return
    fetched_latest = rows[-1]["date"]
    if saved_latest is not None and saved_latest > fetched_latest:
        log_print(f"---- 日経VI 保存済みが新しいためスキップ (saved={saved_latest} fetched={fetched_latest})")
        return
    history = rows[-30:]
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": "nikkei225jp.com (vix.php)",
        "latest": history[-1],
        "history": history,
    }
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    log_print(
        f"<---- 日経VI 更新完了 latest={history[-1]['date']} "
        f"vi={history[-1]['nikkei_vi']}"
    )


def update_fear_greed_jp(force=False):
    """日本市場版 Fear & Greed Index を計算して JSON 保存 (issue #212)。

    breadth (日経終値・値上がり/値下がり・新高値/安値) は daily2year.json から取得し、
    日経VI は VI 時系列を直接取得する。10年金利は財務省の CSV から取る (#524)。
    取得できない成分は除外して残り成分で合成する。
    キャッシュ・失敗時の扱いは他の update_* と同じ (デイリー全体は止めない)。
    force=True は取得先変更後など、同じ基準日の成分も取り直すときに使う。
    """
    import market_breadth
    import fear_greed_jp

    out_path = os.path.join(DATA_DIR, "code_rank_data", "fear_greed_jp.json")

    saved_latest = _saved_latest_date(out_path)
    if not force and saved_latest is not None and saved_latest >= _recent_weekday(datetime.now()):
        if not _fgjp_has_missing_component(out_path):
            log_print(f"---- 日本版Fear&Greed 最新営業日を保持済みのためスキップ (saved={saved_latest})")
            return
        log_print(f"---- 日本版Fear&Greed 保存済み({saved_latest})に欠損成分があるため再取得")

    log_print("----> 日本版Fear&Greed 更新")
    try:
        breadth_history = market_breadth.fetch_market_breadth_daily()
    except Exception as e:
        log_warning(f"[fear_greed_jp] breadth 取得失敗のためスキップ: {e}")
        return
    if not breadth_history:
        log_warning("[fear_greed_jp] breadth 取得結果が空")
        return

    # 日経VI はフル履歴を取得して正規化に使う。
    # nikkei_vi.json は30日分しか保持せず min-max レンジが狭すぎる (直近2年で正規化したい)
    # ため、breadth と同様にここで生データを直接取得する。取得失敗時は VI 成分のみ除外。
    vi_history = []
    try:
        vi_history = market_breadth.fetch_nikkei_vi()
    except Exception as e:
        log_warning(f"[fear_greed_jp] 日経VI取得失敗 (VI成分を除外): {e}")

    # 10年金利 (安全資産の成分、#524)。取得失敗時はこの成分だけ除外する。
    jgb_history = []
    try:
        jgb_history = market_breadth.fetch_jgb10()
    except Exception as e:
        log_warning(f"[fear_greed_jp] 10年金利取得失敗 (安全資産成分を除外): {e}")

    latest_date = breadth_history[-1]["date"]
    if saved_latest is not None and saved_latest > latest_date:
        log_print(f"---- 日本版Fear&Greed 保存済みが新しいためスキップ (saved={saved_latest} fetched={latest_date})")
        return
    vi_history_for_fgjp = vi_history
    if vi_history and latest_date:
        vi_history_for_fgjp = [
            v for v in vi_history if v.get("date", "") <= latest_date
        ] or vi_history

    jgb_history = [j for j in jgb_history if j.get("date", "") <= latest_date]
    result = fear_greed_jp.compute_fear_greed_jp(
        breadth_history, vi_history_for_fgjp, jgb_history
    )
    if result is None:
        log_warning("[fear_greed_jp] 全成分が None のためスキップ")
        return

    components = result.get("components") or {}
    for key in ("momentum", "strength", "breadth"):
        if components.get(key) is not None:
            components[key]["date"] = latest_date
    if components.get("volatility") is not None and vi_history_for_fgjp:
        components["volatility"]["date"] = vi_history_for_fgjp[-1].get("date")
    # 金利は翌営業日に公表されるので、安全資産の日付は前営業日になることが多い
    if components.get("safe_haven") is not None and jgb_history:
        components["safe_haven"]["date"] = jgb_history[-1].get("date")

    # history は date + score + components を全部残す (前日比・5日前比の表示と、推移のグラフ用。#615)
    prev_history = []
    if os.path.exists(out_path):
        try:
            with open(out_path, "r", encoding="utf-8") as f:
                prev_history = (json.load(f).get("history") or [])
        except (OSError, ValueError):
            prev_history = []
    entry = {"date": latest_date, "score": result["score"],
             "components": result["components"]}
    history = [h for h in prev_history if h.get("date") != latest_date]
    history.append(entry)

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": "nikkei225jp.com (daily2year.json / vix.php)・財務省 国債金利情報 より独自合成 (CNN構造準拠)",
        "latest": {"date": latest_date, **result},
        "history": history,
    }
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    log_print(
        f"<---- 日本版Fear&Greed 更新完了 latest={latest_date} "
        f"score={result['score']} ({result['rating']})"
    )


def main(force=False):
    """メイン関数"""
    # TODO: 新高値更新タイミングをタグで
    # TODO: 業績発表日、反映のらぐのため一日余裕もたせる
    # TODO: 今Qが通期予想伸びより良いも考慮（進捗率的なもの進捗率を見たほうが正確ではある）
    args = "update analyze"
    args += " " + " ".join(sys.argv[1:])
    log_print("args:", args)
    # 新高値銘柄一覧の最新情報を取得する
    if "update" in args:
        update_todays_kessan()  # テストコメントアウト
        get_todays_shintakane(force=force)
        get_todays_dekidakaup(force=force)
        get_todays_pts(force=force)
        update_todays_news()
        update_credit_balance()
        update_credit_daily_estimate()
        try:
            import credit_history

            # 後から登録した銘柄の信用残の過去分 (issue #612)。初回の全銘柄分は手で流す
            credit_history.backfill(limit=credit_history.BATCH_LIMIT)
        except Exception as e:  # noqa: BLE001 - 日次バッチは止めない
            log_warning(f"[credit_history] 過去分の取得失敗: {e}")
        update_new_high_low()
        update_nikkei_vi()
        update_fear_greed_jp()  # VI 更新後に呼ぶ (nikkei_vi.json を参照するため)
    # 新高値銘柄の各種解析
    if "analyze" in args:
        todays_shintakane(UPD_INTERVAL)  # UPD_FORCE/UPD_INTERVAL/UPD_CACHE/UPD_REEVAL
        # GoogleDriveにアップロード
        shintakane_result_csv = os.path.join(
            DATA_DIR, "shintakane_result_data/shintakane_result.csv"
        )
        import googledrive

        # 非同期アップロード（ファイルロックでプロセス間排他制御）
        googledrive.upload_csv_async(shintakane_result_csv, "shintakane_result")
    # 現在の銘柄DBをもとに決算DBの更新
    if "udpate_kessan_db" in args:
        stocks = stock_db.load_stock_db()
        update_pf_kessan_db(stocks)


# TODO: やりたいが保留リスト
# 直近決算も更新候補にする
# https://kabutan.jp/warning/?mode=4_2&market=0&capitalization=-1&stc=&stm=0&page=1
# https://kabutan.jp/warning/?mode=4_3
# TODO: 週足で過去イチの出来高銘柄は、already_listから選んでタグ付けしたい
if __name__ == "__main__":
    # ロガーの初期化
    logger = setup_logger("shintakane")

    # カレントディレクトリをこの.pyの場所に
    with chdir(os.path.abspath(os.path.dirname(__file__))):
        parser = argparse.ArgumentParser()
        parser.add_argument(
            "--quiet", action="store_true", help="標準出力(print)を抑制する"
        )
        parser.add_argument(
            "--force", action="store_true",
            help="CSV存在チェックをスキップし、HTML取得とCSV生成を強制実行する"
        )
        args = parser.parse_args()
        log_print("=" * 30)
        log_print("shintakane.pyを実行します", args)
        log_print("=" * 30)
        try:
            if args.quiet:
                log_print("標準出力を抑制します")
                with suppress_stdout():
                    main(force=args.force)
                log_print("抑制終了")
            else:
                main(force=args.force)
            # 非同期アップロードの完了を待つ
            import googledrive
            googledrive.wait_all_uploads()
        except Exception as e:
            log_print("エラー発生", e)
            logger.exception(
                "Unhandled exception occurred:\n%s", traceback.format_exc()
            )
            raise e
