---
name: broker-csv
description: 楽天 (指示があれば SBI も) の保有・約定・注文照会 CSV を Claude in Chrome でダウンロードし、運用機の WebApp でクイック取り込みを押し、取り込み済みの CSV を MBA の Downloads からゴミ箱へ移す。「CSV 取ってきて」「broker-csv」と言われたときに使用
disable-model-invocation: true
---

# 証券会社の CSV の取得と取り込み (/broker-csv)

WebApp の保有タブの「楽天CSV取込」(MBA の Playwright で落とす、issue #636) が動くときはそちらを先に使う。このスキルは、画面変更などでそれが止まったときの予備。

`/broker-csv` は楽天だけ、`/broker-csv sbi` は楽天と SBI の両方 (SBI は指示したときだけ。普段の売買はほぼ楽天)。issue #614 で 2026-11-29 に1回通した手順。

## 線引き

- ログイン (ID・パスワード・2段階認証) はユーザーがする。Claude は認証情報を扱わない
- 入るのは保有一覧・建玉一覧・取引履歴・注文照会と、運用機の WebApp だけ。注文照会では CSV を保存するだけで、訂正・取消は押さない。注文・振替・設定の画面には入らない
- 保有の「この内容で反映」は**押さない**。確認画面で止めて、ユーザーに渡す (売却・新規IN の行に戦略や振り返りを書くため)。差分なしでユーザーが押してと言ったときだけ押す
- ダウンロードは、この手順の CSV に限りスキルの起動を許可とみなす。ほかのファイルは聞く

## 始める前に

- **Claude のデスクトップアプリを終了しておく** (Cmd+Q)。起動していると拡張がデスクトップアプリにつながり、Claude Code から使えない (`list_connected_browsers` が空になる)
- 最初に `tabs_context_mcp` (createIfEmpty) でつながったか確かめる。つながらなければ止めてユーザーに伝える

## 1. 楽天

1. 新しいタブで `https://www.rakuten-sec.co.jp/` を開き、ユーザーにログインを頼む。返事は待たず、5秒ごとにタブの URL を見て (`tabs_context_mcp`)、`member.rakuten-sec.co.jp/app/home.do` に変わったら先へ進む。2分たっても変わらなければユーザーに声をかける
2. **作業が終わるまで楽天のタブを閉じない**。楽天はセッションを URL (BV_SessionID) で持つので、閉じると切れてログインし直しになる。WebApp など他のページは別タブで開く
3. ホームの「保有商品一覧」→「すべて」タブの「CSVで保存」→ `assetbalance(all)_YYYYMMDD_HHMMSS.csv`
4. 上のメニューの「信用建玉一覧」→「CSV保存」→ `marginbalance(JP)_YYYYMMDD_HHMMSS.csv`
5. 取引履歴 (国内株式) を開き、期間を「1ヶ月」(`select[name=termCd]` を `1M`。javascript_tool で値を入れて change を送れば足りる) にして「CSV形式で保存」→ `tradehistory(JP)_YYYYMMDD.csv`。重複は取り込み側で落ちるので、期間が前回と重なってよい。口座管理のサブメニュー「取引履歴」から入れる。「CSV形式で保存」は `find` で見つからないことがあるので、スクリーンショットで位置を見てクリックする

6. 注文照会: 上のメニューの「国内株式」→「現物‐注文照会」(注文照会・訂正・取消の画面)。**注文種類の初期値は「現物のみ」**なので、`select[name=orderClass]` を `A` (すべて) にして「表示する」を押し、件数 (「N件中」) が増えたのを見てから「CSVで保存」→ `stockorder(JP)_YYYYMMDD.csv`。表示期間は「当日」でよい (繰越中の逆指値も出る)。同じ日の2回目は `stockorder(JP)_YYYYMMDD (1).csv` の名前で落ちる (取り込みは新しい方を選ぶ)。訂正・取消は押さない。逆指値の突き合わせ (§3.5) に使う

各ダウンロードのあと `ls -lt ~/Downloads | head` で落ちたことを確かめる。

## 2. SBI (`sbi` を指定したときだけ)

SBI のセッションは cookie なので、タブを閉じても切れない。

1. `https://site3.sbisec.co.jp/ETGate/` を開き、ログアウトの表示が無ければユーザーにログインを頼む
2. ヘッダの「口座管理」。中のタブ (サマリー・保有証券・信用建玉…) は**画像**なので、`find` では取れない。スクリーンショットで位置を見てクリックする
3. 「保有証券」タブ →「CSVダウンロード」→ `SaveFile (n).csv` (先頭行が「保有証券一覧」)
4. 「信用建玉」タブ →「CSVダウンロード」→ `SaveFile (n).csv` (先頭行が「信用建玉一覧」)
5. サブメニューの「取引履歴」→ 約定履歴で期間は初期値 (1ヶ月) のまま「照会」→「CSVダウンロード」→ `SaveFile_000001_00000n.csv`

SBI の CSV は名前で中身が分からないので、`iconv -f SHIFT_JIS -t UTF-8` で先頭行を見て確かめる。

## 3. 運用機の WebApp で取り込む

別タブで `http://kosukemac-mini:5001/` を開く。

`/portfolio` の「クイック一括取込」を押す (issue #635)。約定の取り込み → 逆指値の突き合わせ (§3.5 と同じ処理) → 保有の差分プレビューまで1回で進む。差分プレビューで**止める**。保有の CSV が無ければ一覧に戻り、上部にサマリーが出る。

押してから結果が出るまで数秒かかる (MBA の Downloads を SSH で写し、逆指値を突き合わせるため)。押したら10秒ほど待ってから結果を確かめる。すぐ見て変化がなくても、もう一度押さない (二重に送る)。

画面の上部 (「一括取込の結果」) に、約定の新規件数、逆指値の件数、注文照会と保有を今回取り直したかが出る。黄色の行 (前回と同じ注文照会・今回取得なしの保有) があれば、取り直しを忘れていないかを見る。

## 3.5 逆指値の突き合わせ (issue #626)

一括取込で突き合わせ自体は済んでいる (画面は件数まで)。報告に要る「入れる値」などの詳細は、開発機から回して読む (同じ注文照会を読み直すだけなので、結果は変わらない)。

```bash
deploy/macmini.sh run python stop_orders.py check --import 2>&1 | sed -n '/^# 逆指値/,$p'
```

(`shelveDB open/close` のログが大量に出るので、報告の見出しから後ろだけ切り出す)

`--import` は注文照会の CSV を、その時点の `stop_orders.py` で読んで `latest.json` に保存する。読み方を直したら `--import` で取り込み直す (`--import` なしは前回読んだ結果を使う)。そのため Downloads の注文照会 CSV は、報告を確かめるまで片付けない。

楽天の玉は、確認済み・逆指値なし・無効だけ・株数不足のどれかになる。逆指値注文 (状況(逆指値)「待機中」) と逆指値付通常注文 (「受付」) の両方を有効と数える。SBI の玉は注文を取らないので「未確認」になる。現物は、損切り幅か MA の線がある戦略の玉だけが対象。

## 4. 報告

落としたファイル (名前・大きさ)、約定の新規件数、保有の差分の有無をまとめる。

逆指値は、§3.5 の出力から次をまとめる:
- カバー率 (金額) と、未確認の割合・件数
- 「逆指値なし」「無効だけ」「株数不足」「期限が近い」の玉と、出力の「入れる値」(株数と発動値、どの線か)。「線を割っている」の玉は値を書かず、保有の点検 (`/portfolio-review`) で決めた扱いを添える。発注は Claude がしない (ユーザーが証券会社で入れる)
- 発動値は損切りライン・MA と並べて見せるだけにする。良し悪しは書かない
- 保有に当たらない有効な逆指値と、読めなかった条件があればそれも書く

証券会社で入れ直したら、注文照会の CSV だけ取り直して同じコマンドを回し、解消したかを確かめる。保有に差分があれば「確認画面で戦略・振り返りを書いて反映してください」と渡す。

## 5. Downloads の片付け

運用機に**同じ内容の原本がある** CSV だけをゴミ箱 (`~/.Trash`) へ移す。完全削除はしない。

- 約定の原本: 運用機の `~/shintakane_data/trade_history/` (取り込むと保存される)
- 保有の原本: 運用機の `~/shintakane_data/portfolio_csv/<反映時刻>/` (「この内容で反映」を押したときに保存される。反映前のものは残す)
- 注文照会の原本: 運用機の `~/shintakane_data/stop_orders/raw/` (`check --import` で保存される)

```bash
# 運用機にある原本のハッシュ
deploy/macmini.sh run bash -c 'cd ~/shintakane_data && find trade_history portfolio_csv stop_orders/raw -name "*.csv" -exec shasum -a 256 {} +' \
  | awk '{print $1}' | sort -u > "$SCRATCH/ops_hashes.txt"
# MBA の Downloads の証券会社の CSV のうち、同じハッシュがあるものを候補にする
# zsh は一致するファイルが無いグロブでエラーになり、ループごと止まる。bash で nullglob にして回す
cd ~/Downloads && bash -c 'shopt -s nullglob
for f in assetbalance*.csv marginbalance*.csv tradehistory*.csv stockorder*.csv SaveFile*.csv; do
  grep -qx "$(shasum -a 256 "$f" | cut -d" " -f1)" "$0" && echo "$f"
done' "$SCRATCH/ops_hashes.txt"
```

候補の一覧をユーザーに見せ、OK をもらってから `mv` で `~/.Trash/` へ移す。運用機にないものは残し、何が残ったかを伝える。
