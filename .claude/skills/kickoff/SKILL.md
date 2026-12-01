---
name: kickoff
description: 作業を始めるときに、前回までの進行状況 (動いている作業・反映待ち・時期が来た予定・判断待ち) を集めて短くまとめ、次に着手する候補を3件出す。「今どうなってる」「状況まとめて」「次なにやる」「kickoff」と言われたとき、または作業開始時に状態の把握を頼まれたときに使用
allowed-tools: Read, Grep, Glob, Bash
---

# 作業開始時の状況把握 (kickoff)

毎回の作業開始で、前回の状態を思い出す手間をなくす。**読むだけ**で、着手・起票・ラベル変更はしない。何に着手するかはユーザーが決める。

## 1. 集める (並列に実行してよい)

| 見るもの | コマンド・場所 |
|---|---|
| 作業中のブランチ・worktree | `git status -sb`、`git worktree list`、`git branch --no-merged main` |
| 開いている PR | `gh pr list --json number,title,headRefName,reviewDecision,updatedAt` |
| 運用機への反映待ち | `ssh macmini 'cd ~/dev/shintakane && git rev-parse --short HEAD'` と `origin/main` を比べ、差があれば `git log --oneline <運用機>..origin/main` |
| 開いている issue | `gh issue list --state open --limit 100 --json number,title,labels,milestone,updatedAt` |
| 最近動いた issue | 上のうち updatedAt が直近7日のものは `gh issue view N --json comments` の最後のコメントだけ読む |
| 進行中の状況と時期の約束 | `~/.claude/projects/-Users-k-sohara-dev-shintakane/memory/MEMORY.md` の「進行中の状況」と、その各ファイル (「次は」「◯月」「確認」などの日付・予定)。セッション開始時に読み込まれた索引は古いことがあるので、必ずファイルを読み直す |
| 優先度の基準 | `doc/開発方針.md` の「いま強化する領域」 |
| 他の Claude セッション | ListAgents (使えるときだけ) |

ラベルの意味: `impl-only` = 仕様確定済みで実装だけ / `close?` = close 候補 (判断保留) / `priority:high`・`priority:low`。Milestone は四半期 (例 `2026-Q4`)。

## 2. 分ける

開いている issue を3種類に分ける。

| 種類 | 判定 | 進め方 |
|---|---|---|
| A. 仕様検討 | `impl-only` が無く、本文に未決の論点がある | ユーザーと1本ずつ |
| B. 実装のみ | `impl-only` が付いている | 実装セッションか Codex に渡せる |
| C. 調査・確認 | 実装を伴わない確認・計測・データの点検 (メモリの「◯月に確認」など) | バックグラウンドに回せる |

## 3. 出力 (この形で、全体で40行程度まで)

```
## 動いているもの
- ブランチ・worktree・PR・他セッション (なければ「なし」)
## 反映待ち
- 運用機に未反映のコミット (なければ「なし」)
## 時期が来たもの
- 今日の日付で期限・予定に達した、または近いもの (出どころのメモリか issue を添える)
## 判断待ち
- `close?` の issue、ユーザーの返事待ちで止まっている issue
## 次の候補
| 種類 | issue | なぜ今 (1行) | 並列にできない相手 |
- A を1件、B を1〜2件、C を1件まで。推奨には「推奨:」と書く
- 選ぶ順: Milestone の今期 → priority:high → 開発方針の「いま強化する領域」→ 依存の先にあるもの
- 同じファイル・同じ DB を触る組み合わせは並列にしない (ks_util.py、db_shelve.py、make_stock_db.py など)
```

issue 番号を出すときは、何の issue かを10〜20字で添える (例「#621 ユニバース外のブ+ を週1で調べる」)。番号だけでは何のことか分からない (2026-12-01 のユーザーの指摘)。数えきれないものは件数だけ書く (例「Milestone なしの issue 12件」)。issue の要約を並べ直さない。

## 4. ユーザーが候補を選んだら

B を実装セッションや Codex に渡す場合は、依頼文を作る。

```
#N <題名>
- 決まった仕様: (issue 本文の「決まったこと」から。足りなければ渡さず A に戻す)
- 完了の条件: 通すテスト (.claude/rules/testing.md の対応表) と、確かめること
- 触る範囲 / 触らない範囲
- 止まる場所: コミットまで (push・PR・運用機への反映は指示があるまでしない)
```

## しないこと
- issue の起票・ラベル変更・close・コメント投稿
- 作業の着手 (選ばれても、着手は次の指示から)
- 運用機への反映
