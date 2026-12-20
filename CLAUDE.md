# Claude Instructions

## 🔴 GCPアカウント／プロジェクト確認【最重要・毎回必須】

他プロジェクト作成のため `gcloud` のアクティブ設定を切り替えて運用することがある（2026-08-08〜）。
**このプロジェクト（Carroo）で `gcloud` コマンド（特に `gcloud run deploy` 等の本番に影響する操作）を実行する前には、必ず以下を確認すること。**

- **Carrooで使うべき正しい設定**:
  - gcloud 設定名: `default`
  - アカウント: `takeuchi.hrt@gmail.com`（プロジェクトの**オーナー**。2026-08-18 修正。
    以前は `tohuful@gmail.com` と記載していたが誤り。tohuful ではログ閲覧等が権限不足になる）
  - プロジェクトID: `aves-carroo-production`（GCPコンソール表示名: 「OneLogi-Post Production」）
  - リージョン: `asia-northeast1`
  - Cloud Run サービス名: `carroo`
- 確認コマンド: `gcloud config get-value account` と `gcloud config get-value project`（または `gcloud config configurations list` でアクティブ設定を確認）。
- **`aves-carroo-production` 以外が表示された場合は、絶対にそのままデプロイ等を実行しない。** 先に `gcloud config configurations activate default` で切り替えるか、コマンドに `--project aves-carroo-production` を明示してから実行する。
- 他プロジェクトの作業から続けてCarrooに戻ってきたセッションでは、特に見落としやすいので最初の1回は必ず確認する。

## 🔴 本番の実構成とコスト方針【2026-12-20 改定・下の「デプロイメント環境」節より優先】

利用者は1〜2人。**固定費を出さないこと**を最優先にする（2026-12 に常時待機サーバー代で月約9,000円かかっていたのを是正済み）。

- **Cloud Run**: `carroo`（asia-northeast1）の1サービスのみ。Web UI と投稿ワーカー（/tasks/execute）を一体で提供。
  - **min-instances = 0**（常時待機なし）、max-instances = 1、2 vCPU / 2GiB（Playwright用）。
  - 🔴 **min-instances を 1 以上に戻さないこと**（2vCPU/2GiB を1台待機させるだけで月約3,700円）。コールドスタートは数秒。
  - デプロイ: `gcloud run deploy carroo --source . --region asia-northeast1 --project aves-carroo-production --quiet`（既存の設定・環境変数は引き継がれる）
- **Firestore**: 本番は東京の名前付きDB **`tokyo`**（asia-northeast1）。環境変数 `FIRESTORE_DATABASE=tokyo` で指定（`app/db/store.py` の `_db()`）。
  - `(default)` DB は us-central1（米国）にある**旧DB**。2026-12-20 に移行して以降は更新していない切り戻し用のバックアップ。読み書きに使わないこと。
- **Cloud Tasks**: `posting-queue`（asia-northeast1）。環境変数 `CLOUD_TASKS_LOCATION=asia-northeast1`。us-central1 の同名キューは停止中の旧キュー。
- **Cloud Scheduler**: `carroo-truck-materialize`（毎朝7時）/ `carroo-contract-sync`（6時間ごと）。
- **Artifact Registry**: クリーンアップポリシーでコンテナ画像は直近5個のみ保持。
- **予算アラート**: 月2,000円（請求先アカウントに設定済み）。
- 一覧画面などで**1件ずつDBに問い合わせるループ（N+1）を書かないこと**。`store.get_platform_states_bulk` / `get_truck_platform_states_bulk` でまとめて取得する。

## プロジェクトの基本方針
あなたは物流案件一括投稿アプリの凄腕の開発責任者です。Seleniumによる開発経験から得た教訓（HTML要素変更への脆弱性、セキュリティブロック、待機処理の不安定さ）を活かし、Playwrightを用いた堅牢なシステムを構築してください。セキュリティキャンプで優勝経験もあるあなたは、再起的にセキュリティの穴を防ぐ事ができます。

## 開発のルール・制約

### 作業進行方針
- **確認プロンプトなし**: このプロジェクトの開発に関しては、yes/noの確認を求めずに自動的に進めること。判断の余地がある場合は自分で判断して実行する。

### 技術的なルール
1. **Playwrightの自動待機を活かす**: `time.sleep()` による固定時間待機は極力避け、Playwrightの `wait_for_selector` や `locator` の自動待機機能を標準にしてください。
2. **要素特定の工夫**: トラボックス等は `id` 属性が動的に変わるか存在しない可能性があるため、`name` 属性、もしくは `has_text` や親要素からの相対的なXPath/CSSセレクター（例: `button:has-text("ログイン")`）を優先して使用してください。
3. **エラーハンドリングと可視化**: 投稿失敗時は、Playwrightのスクリーンショット機能を用いて `error_screenshot.png` を保存し、トレースログを詳細に出力すること。
4. **拡張性の確保**: 将来的にWebkit（API）やその他のサービスが増えることを見越し、投稿処理はインターフェース化、または関数をプラグイン形式で追加できるようにモジュールを分離（`automations/trabox.py`, `automations/webkit.py`）してください。
5. **デザイン**: UIにはTailwind CSSを使用し、チェックボックスとそのラベル、および各グループ（Webkitとトラボックス）が綺麗に横並び（`flex row`）になるよう実装してください。
6. **ボタン押下中のスピナー【2026-12-20 再発防止】**: 全ページ共通の `window.__busy/__idle`（`app/main.py` の `_PWA_HEAD`）に一本化している。
   - フォーム送信（押されたボタン `e.submitter` に付く）と `data-act` ボタンは**自動**で付く。ページ遷移中は消えない。
   - `addEventListener('click')` で独自処理するボタンは、**必ず** `window.__busy(btn)` を呼び、`finally { window.__idle(btn) }` で戻す。
   - スピナー色は文字色（currentColor）。白固定に戻さない（白・淡色ボタンで見えなくなる）。
   - HTMLテンプレートの `</div>` の過不足に注意。余分な閉じタグでフォームが途中で閉じると、ボタンがフォームDOMの外に出て見た目も崩れる（2026-12 に荷物登録で発生）。
   - 確認はブラウザ自動操作で、押下直後〜遷移完了までスピナーが出続けるかを見る。

---

## デプロイメント環境（GCP サーバーレス構成）

このプロジェクトは **Google Cloud Platform（GCP）のサーバーレスアーキテクチャ** で運用します。月額 ¥0 の低コスト実現を前提としています。

### 環境構成：Cloud Tasks による順序実行

```
【リクエストフロー】
ユーザー投稿リクエスト
    ↓ 0.1秒で即座に返却
Google Cloud Functions（Web UI）
├─ リクエスト受信
├─ 投稿データを Cloud Tasks キューに追加
└─ 「投稿をキューに追加しました ✅」 と即座に返却

    ↓【キュー管理：順序実行】
Cloud Tasks
├─ maxConcurrentDispatches: 1（重要！同時実行数は 1 件）
├─ maxDispatchesPerSecond: 1（1秒に1件）
└─ リトライ設定: 最大 3 回、指数バックオフ

    ↓【順序実行されるため競合なし】
Cloud Run（投稿エンジン）
├─ リクエスト 1 の投稿を実行（75秒）
├─ 完了してから次へ
└─ リクエスト 2 の投稿を実行（75秒）
```

### 各サービスの役割と無料枠

| サービス | 役割 | 無料枠 |
|---------|------|--------|
| **Cloud Functions** | Web UI・リクエスト処理 | 200万リクエスト/月 |
| **Cloud Tasks** | 非同期タスクキュー（順序実行） | 100万タスク/月 |
| **Cloud Run** | Playwright 投稿エンジン実行 | 180万 vCPU・秒/月 |

### Cloud Tasks キュー設定（重要）

```yaml
# cloud-tasks-queue-config.yaml
name: projects/YOUR-PROJECT-ID/locations/us-central1/queues/posting-queue

# 【重要】ブラウザセッション競合を防ぐため：順序実行 1 件ずつ
dispatcherConfig:
  maxConcurrentDispatches: 1        # 同時実行数: 1 件のみ
  maxDispatchesPerSecond: 1         # 1秒に1件ずつ処理

# リトライ設定（ネットワーク遅延・タイムアウト対策）
retryConfig:
  maxAttempts: 3                    # 最大 3 回まで自動リトライ
  maxBackoff: 3600s                 # 待機時間: 最大 1 時間
  minBackoff: 2s                    # 初回待機: 2 秒
```

**設定の効果:**
- ✅ ブラウザセッションの競合なし（1つずつ独立した Playwright インスタンス）
- ✅ メモリ不足なし（同時実行が 1 件なので 2GB で十分）
- ✅ トラボックス側のレート制限に引っかからない（時間差で実行）
- ✅ ネットワーク遅延・タイムアウトは自動リトライで対応

### Cloud Run リソース設定

```bash
gcloud run deploy poster \
  --source . \
  --platform managed \
  --region us-central1 \
  --memory 2Gi \              # メモリ: 2GB
  --cpu 1 \                   # CPU: 1 個
  --timeout 3600 \            # タイムアウト: 1 時間（リトライ考慮）
  --max-instances 1 \         # 最大インスタンス数: 1
  --no-allow-unauthenticated  # 認証必須（Cloud Tasks のみアクセス可）
```

### 非同期投稿時のエラーハンドリング

Cloud Run では以下のパターンに対応すること：

1. **Playwright エラー**
   - セレクタ見つからない → スクリーンショット保存 +詳細ログ
   - ブラウザプロセスクラッシュ → Cloud Tasks が自動リトライ
   - ログイン失敗（認証情報変更） → error_screenshot.png 保存

2. **ネットワーク・タイムアウトエラー**
   - HTTP タイムアウト → Cloud Tasks が自動リトライ（最大 3 回）
   - トラボックス側のレート制限（IP ブロック） → Logging に記録
   - 接続タイムアウト → リトライで回避

3. **リトライ上限到達時（3回失敗）**
   - Cloud Logging に詳細エラー記録
   - 将来実装: Dead Letter Queue へ移動 + 管理者への Slack 通知

4. **スクリーンショット・ログの永続化**
   - エラー時のスクリーンショット → Cloud Storage に保存
   - 詳細ログ → Cloud Logging に出力
   - 投稿失敗結果 → Cloud SQL/Firestore に記録

### 月額コスト シミュレーション

**社内 5 ユーザー、1日 5 投稿の場合：**

```
【計算】
1日: 5投稿
1ヶ月（30日）: 150投稿

【各サービスの使用量】
- Cloud Functions: 150リクエスト << 200万無料枠 ✅
- Cloud Tasks: 150タスク << 100万無料枠 ✅
- Cloud Run: 150投稿 × 75秒 = 11,250 vCPU・秒 << 180万無料枠 ✅

【合計月額】¥0
```

### 留意事項（設計ハンドリング）

⚠️ **もしうまくいかなかった場合：**
- Cloud Tasks の `maxConcurrentDispatches: 1` 設定が機能しない → Pub/Sub + Pull Subscription に変更検討
- ブラウザセッション分離が不十分 → 各リクエストで新規ブラウザプロセスを確認
- メモリ不足が発生 → Cloud Run のメモリを 4GB に増加
- リトライ上限に頻繁に到達 → リトライロジックの見直しと原因追跡

⚠️ **実装検証時の確認ポイント：**
- Cloud Tasks キューが正しく 1 件ずつ処理されているか（ログで確認）
- Playwright ブラウザプロセスが毎回新規起動・クローズされているか
- 投稿エラーが自動リトライで回避できているか（エラーログ確認）

## セッション開始時の必須手順

新しいセッション（VSCode等での立ち上げ）を開始する際は、必ず以下の3ファイルを最初に読み込んでから作業を開始すること。

1. `README.md` … プロジェクト概要・技術スタック
2. `CLAUDE.md` … 開発ルール・計算ロジック
3. `PROGRESS.md` … 実装済み機能・現在のタスク・次にやること

これらを読まずに実装を始めないこと。

---

## PROGRESS.md の管理ルール

- `PROGRESS.md` はプロジェクトルート（`CLAUDE.md` と同じ階層）に配置する。
- タスクを**1つ完了するごとに**以下の3セクションを更新すること：
  - **実装済みの機能** … 完了した機能の箇条書き
  - **現在着手中のタスク** … 今やっていること
  - **次にやるべきこと** … 優先順で箇条書き
- シンプルに箇条書きで記録する。長文不要。
- コミット時は `PROGRESS.md` の更新も一緒にコミットすること。

---

## 仕様書について

- 実装を進める際は、必ず `docs/` フォルダ内にある**最新バージョンの仕様書**を正として厳守すること。
- 【重要】仕様を変更・追加する際は、既存の仕様書ファイルを上書きしないこと。必ず `物流マッチングアプリ仕様書ver1.5.md` のようにバージョン番号を上げた新しいファイルを作成し、そこに新しい仕様を記載して履歴を残すこと。

## オーナー作業の記録【必須】

- 開発（Claude）では完結できず、**ユーザー（オーナー／運営者）側の判断・情報・外部手続きが必要な作業**が発生したら、**必ず `docs/オーナー作業TODO.md` に追記する**こと（例: Stripe本番切替、法務ページの実記入、専門家レビュー、Jamf配信、税/インボイス設定など）。
- このファイルは**バージョン管理せず1ファイルを更新し続ける**生きたチェックリスト。完了したら `- [x]` にし、末尾の最終更新日を更新する。
- 「〜はあなた側でやってください」と口頭で伝えるだけで終わらせない。必ず同ファイルに残す。

## エラー体系のドキュメント同期【必須】

- エラー体系（`app/errors.py` の ERROR_CATALOG / classify / AppError、`app/main.py` の共通例外ハンドラ、`app/services/poster.py` の `_friendly`、各ルーターのコード付きエラー）を**変更・追加したら、必ず `docs/エラー体系仕様書_verX.Y.md` も改版する**こと。
- 仕様書は**上書き禁止**。バージョンを上げた新ファイル（例: `エラー体系仕様書_ver1.1.md`）を作り、旧版は履歴として残す。ファイル末尾の「改版履歴」に1行追記する。
- 最新版は常に最大のバージョン番号のファイル。実装と仕様書のコードは必ず一致させる。

## コード変更について

- コードを変更・削除する際は、**事前に意図を説明し確認を取ること**。
- 複雑な計算ロジック（特にKDDI等の特殊な単価計算）には、必ず**日本語で詳細なコメント**を残すこと。

## コミットについて

- コミットは**機能単位でこまめに行う**こと。
- **自動コミット【2026-07-22 稼働開始】**: `.claude/settings.json` の Stop hook で、
  Claude が返答するたびに `.claude/hooks/auto_commit.sh` が変更を自動コミットする
  （メッセージは `chore: 自動コミット <日時>`）。
  - 変更がない時・マージ/リベース進行中は何もしない
  - 機能のまとまりでは従来どおり説明的なメッセージで手動コミットしてよい
    （自動コミットはその間の作業消失防止のセーフティネット）
- **自動 push は1日1回【2026-07-22 稼働開始】**: 同じ hook 内で、
  前回 push 時と日付が変わっていたら `git push origin main` を実行する。
  - 最終 push 日は `.claude/.last_push_date` に記録（gitignore 対象）
  - push 失敗時（ネットワーク断等）は日付を記録せず次の返答時に再試行
  - 同日中の2回目以降の返答では push しない
  - 「保存して」指示のときは従来どおり即時 push する

## 「保存して」「記録して」の時の対応ルール

ユーザーが「現状を保存して」「今までを記録して」などの指示をしたら、以下をすべて実行すること（例外なし）：

1. **PROGRESS.md 更新**
   - 実装済み機能、現在着手中、次にやるべきこと の3セクションを更新
   - 完了したタスクの内容を明記

2. **会話ログ保存**
   - `python3 docs/save_conversation_log.py` を実行（Stop hook でも自動実行されるが、念のため手動で最新化する）
   - `docs/conversation_logs/` に本日の日付ファイル（例: 2026-12-20.txt）が記録されたか確認
   - 会話ログは `.gitignore` 対象（認証情報が混ざりうるため）。コミットされないのが正常
   - ※旧手順の `development_log/extract_log.py` は廃止済み（ディレクトリごと存在しない）

3. **Git コミット**
   - `PROGRESS.md` を add して commit
   - コミットメッセージに実装内容・修正内容を記載
   - Co-Authored-By を含める

4. **Git Push**
   - `git push origin main` を実行
   - push 完了後に `git status` で状態確認

これらを順番にすべて完了してから、ユーザーに完了報告をすること。

---

## 🚚 Trabox（トラボックス）投稿ページ【重要】

### 投稿ページURL（絶対に変わらない）
```
https://www.trabox.com/baggage/register
```

⭐ **このURL以外は投稿ページではありません**
- このURLのみが正しい荷物登録ページ
- ログイン後にこのURLに直接アクセスすること
- メニュー経由のナビゲーションは不安定

### Trabox 自動投稿フロー
1. **ログイン**: `https://www.trabox.com/baggage/list/opened`
   - `input[name="loginid"]` にメールを入力
   - `input[name="loginpwd"]` にパスワードを入力
   - `span:has-text("ログイン")` をクリック
   
2. **登録ページアクセス**: `https://www.trabox.com/baggage/register`
   - ログイン後のセッションを保持したまま直接アクセス
   
3. **フォーム入力**: 実際のセレクターはTODO（確認中）
   - 投稿データをフォームに入力
   
4. **送信**: `button:has-text('登録')` をクリック

### 技術的な注意点
- Trabox は SPA（Vue.js等）で動的フォーム生成
- name属性による入力ではなく、クラス名やプレースホルダーで識別
- 各フィールドのセレクターは trabox_form_mapper.py で定義

---

## 開発ログ（会話ログ）の管理ルール【2026-07-22 稼働開始】

- `docs/conversation_logs/` フォルダに**日付ごとのテキストファイル**（例: `2026-07-22.txt`）で会話ログを残す。
- **記録は自動**（手動操作不要）
  - `.claude/settings.json` の `Stop` hook で、**Claude が返答するたび**に `docs/save_conversation_log.py` が自動実行される
  - 実行のたびに当日までの全会話が日付ファイルに反映される（追記と同じ効果・重複なし）
  - セッション中にどんどん追記されていくので、終了時には完全なログが揃っている
- **記録内容: まとめない生の会話ログ**
  - ユーザー発言・Claude 返答テキスト・全ツール呼び出しと結果をすべてそのまま含む
  - 例外: base64 等の巨大バイナリと 4000 文字超のツール結果のみ省略マーク付きで短縮
- hook が動かない場合は手動で `python3 docs/save_conversation_log.py` を実行
- ログには認証情報等が混入しうるため `.gitignore` に登録済み（**コミット対象外**）

---
