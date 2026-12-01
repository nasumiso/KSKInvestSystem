---
name: slack-ir-qa
description: Slack の IR回答チャンネル (#ir問い合わせ C044K313WAE) の直近の投稿を読み、保有・監視 (1保・2準・3監) の銘柄を優先に ir_qa の登録案を作り、確認を取ってから運用機の WebApp に登録する。「Slack の IR回答を取り込んで」「slack-ir-qa」と言われたときに使用
disable-model-invocation: true
---

# Slack の IR回答を ir_qa に取り込む (/slack-ir-qa)

issue #630。判断の理由は [判断記録 2026-12-01](../../../doc/decisions/2026-12-01-SlackのIR回答はユニバースの銘柄だけ頼んだときに取り込む.md)。定期実行はしない。頼まれたときに読み、**人が確認したものだけ**登録する。

## 線引き

- Slack は読むだけ。投稿・リアクション・返信はしない
- 登録先は**運用機**の WebApp (`http://kosukemac-mini:5001`)。開発機のコピーには入れない。DB を直接書かず、API を通す (ロックと検証を WebApp に任せる)
- 本文は要約・言い換えをしない。外すのは絵文字コード・罫線・引用記号だけ
- 銘柄と回答日を決めるのは人。コードが本文に無い投稿の銘柄は候補を出すだけ

## 始める前に

- Slack のツール (`mcp__claude_ai_Slack__*`) が無ければ止める。claude.ai の「設定 → コネクタ」で Slack をつなぎ、Claude Code を起動し直してもらう
- `curl -s -m 5 -o /dev/null -w '%{http_code}' http://kosukemac-mini:5001/` が 200 でなければ止める (運用機の WebApp が止まっている)

## 1. 読む

- **既定は前回からの差分**。補足なしに頼まれたら、控え (6.) の最新の ts より後の投稿だけを読む。最新の ts は `ssh macmini 'tail -1 ~/shintakane_data/slack_ir/C044K313WAE.jsonl'` の `ts`。期間や銘柄の指定があればそれに従う
- `slack_read_channel(channel_id="C044K313WAE", limit=100, oldest=<控えの最新の ts>)` (detailed) で読む。100 を指定しても1回に返るのは 20〜40 件ほどで、出力が大きいとファイルに落ちる。ファイルを `json.loads` して `=== Message from ... ===` で投稿ごとに分ける。`cursor` が返る間は次のページも読む
- 差分だけでは、控え済みの投稿に後から付いたスレッド返信は拾えない。控えの直近2週間の投稿のうち返信数が変わったもの (チャンネルの読み直しで分かる) があれば、そのスレッドも読み直す
- Slack の無料プランは **90 日より前を読めない**。間が空くと投稿が消える前に控えられないので、少なくとも月に1回は流す
- 投稿ごとに控える: **ts** (`Message TS`)、投稿日 (JST)、本文、スレッドの返信数
- 返信がある投稿は `slack_read_thread` (detailed。concise だと返信の ts が出ない) で返信も読み、親の本文の後ろに続ける。返信の ts も控える
- 読んだ結果を書き写さない。スレッドの結果はこのセッションのログ (`~/.claude/projects/<プロジェクト>/<セッションID>.jsonl`) に tool_result として残っているので、そこから機械的に取り出す
- スレッドの返信がチャンネルにも出ていることがある (同じ ts)。ts が同じなら1本として扱う (例: ハリマ化成のまとめは生の回答への返信で、チャンネルにも出ていた)
- 返信が IR回答と関係ない雑談なら本文には入れない。ただし ts は出典に `返信 (ts:..., 本文なし)` として残す。残さないと次に流したとき未登録の返信と見なされ、毎回更新案に上がる

## 2. 銘柄を決める

- 本文の最初の数行の `社名（1234）` / `社名(215A)` からコードを取る
- コードが無い投稿は、社名で MCP `search_stocks` を引く (調査DB の中しか引けない。全角・半角は吸収される)。当たらなければ「コード不明」。社名で当てたものは表に「社名から」と書き、人が確かめる
- **ペア**: 同じ日に同じ銘柄 (コードか社名) の投稿が2本あれば、「生の回答」と「まとめ」として1件にまとめる。見出しに「まとめ」「CIO」があるほうがまとめ側

## 3. 区分を付け、登録済みを除く

1. 保有ステータス: 運用機で `deploy/macmini.sh run python portfolio_list.py --status 1保` (2準・3監も) を流し、コード→ステータスの表を作る
2. 銘柄ごとに MCP `get_ir_qa(code_s, limit=10)`:
   - `found=false` → **対象外** (調査DB に無く、登録すると 404)
   - 既存の本文の出典から `ts:...` を全部集める
   - `total_entries >= 10` → **上限** (登録すると 409。不要な回答を消すかはユーザー)
3. 重複は **ts 単位**で見る:
   - 候補の ts (投稿・まとめの相方・返信) が全部既存にある → **登録済み**で除く
   - 一部だけある (登録後に同じ日のまとめや返信が増えた)、または別の日にまとめが来て生の回答の ts を持つ既存エントリがある → **更新案**
   - どれも無い → **新規案**
4. **手で登録したエントリ** (出典に ts が無い。#630 より前にフォームから貼ったもの) は ts で判定できない。候補の本文の行 (空白を除いて15字以上) の先頭30字が、既存の本文 (タグを外して空白を除いたもの) にいくつ含まれるかで見る。ほぼ全部 → **手で登録済み**で除く。一部だけ → **要確認** (どこが入っていないかを見せ、足すかは人が決める)。2026-12-01 の遡りでは、7銘柄のうち4銘柄が全部入り、3銘柄が一部だけだった
5. 区分: `1保` / `2準` / `3監` (優先) → `調査DBのみ` (参考) → `対象外` / `コード不明` (一覧に出すだけ)

## 4. 本文を作る

- `answered_at` = 投稿日 (JST) の `YYYY/MM/DD`。ペアは生の回答側の投稿日。投稿に回答日は無いので投稿日で代える
- WebApp の記法は `*太字*` = 太字、`**…**` = 赤字。見出しは `*…*` にする
- 1本だけの投稿は、「CIO評価」などの投稿者の見方の段落から後ろを「まとめ・投稿者コメント」の節に移す

```
*IR回答 (原文ベース)*
<生の回答の本文>

*まとめ・投稿者コメント (CIO評価等)*
<まとめ投稿の本文、または CIO評価の段落。無ければ節ごと省く>

出典: Slack #ir問い合わせ 2026/11/25 (ts:1796000000.000000) / 2026/11/25 (ts:...) / 返信 (ts:...)
```

- **出典には、この本文に入れた投稿と返信の ts を漏れなく書く**。重複の判定はこれだけが頼り
- 外すもの: 絵文字コード (`:dart:` など)、罫線 (━)、行頭の `> `、`Reactions:` の行
- 更新案は、既存の本文に足りない投稿・返信を足して全文を作り直す。出典の ts も足す

## 5. 確認して登録

1. 区分ごとの表を見せる: コード・社名・区分・新規/更新・answered_at・まとめた本数・本文の冒頭。対象外とコード不明は社名と投稿日だけ
2. 登録するものをユーザーに選んでもらう。`調査DBのみ` は既定で外し、選ばれたら入れる。更新案は「既存を更新」か「新規」かも聞く
3. 選ばれたものの全文を見せてから登録する
4. 新規:
   ```bash
   curl -s -w '\n%{http_code}' -X POST "http://kosukemac-mini:5001/stock/<code>/ir_qa" \
     --form-string "answered_at=2026/11/25" --form-string "body=$(cat <本文ファイル>)"
   ```
   本文は scratchpad にファイルで書いてから渡す。Slack 由来の文字列なので `-F` ではなく `--form-string`
5. 更新: entry_id は `get_ir_qa` に出ないので、運用機で読む
   ```bash
   deploy/macmini.sh run python -c "from research_shelve import get_research_record as g; [print(e['id'], e['answered_at'], e['body'][-200:].replace(chr(10),' ')) for e in g('<code>').get('ir_qa', [])]"
   ```
   出典に既存の ts を含むエントリの id に `POST /stock/<code>/ir_qa/<entry_id>` (answered_at は既存の値のまま)
6. 応答: 新規は **201**、更新は **200** が成功。409 = 上限、404 = 調査DB に無い (更新では id 違い)、400 = 日付・本文の不正。成功以外はその1件を止めて報告し、残りは続ける
7. 登録後に `get_ir_qa` で、出典の ts が入っていることを確かめる

## 6. 控えを残す

登録するかどうかにかかわらず、読んだ投稿は**ユニバース外も含めて全部**運用機の `KS_DATA_DIR/slack_ir/C044K313WAE.jsonl` に残す (Slack からは 90 日で消えるため。Drive への複製にも入る)。

- 1投稿1行の JSON: `channel`・`ts`・`posted_at` (JST)・`author` (表示名)・`user_id`・`text`・`replies` (`ts`・`posted_at`・`author`・`text` の配列)・`fetched_at`。メールアドレスは入れない
- ts で上書きする (返信が増えた投稿は新しい内容に置き換わる)。scratchpad に今回の分を JSONL で書いてから:
  ```bash
  scp <今回の分>.jsonl macmini:shintakane_data/slack_ir/incoming.jsonl
  deploy/macmini.sh run python -c "
  import json, os, ks_util
  d = os.path.join(ks_util.DATA_DIR, 'slack_ir'); a = os.path.join(d, 'C044K313WAE.jsonl'); i = os.path.join(d, 'incoming.jsonl')
  m = {}
  for p in (a, i):
      if os.path.exists(p):
          for l in open(p):
              if l.strip(): r = json.loads(l); m[r['ts']] = r
  open(a, 'w').write(''.join(json.dumps(r, ensure_ascii=False) + chr(10) for r in sorted(m.values(), key=lambda r: float(r['ts']))))
  os.remove(i); print(len(m), '件')"
  ```

## 報告

- 控えの件数 (今回足した件数と合計)
- 登録・更新したもの (コード・社名・answered_at)、除いたもの (登録済み・上限・対象外・コード不明) の件数と銘柄
- 確かめてほしい画面: `http://kosukemac-mini:5001/stock/<code>` の IR問い合わせ欄
