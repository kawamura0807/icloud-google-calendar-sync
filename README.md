# カレンダー同期（個人 Google・iCloud）

Mac mini 上で動かす個人用のカレンダー同期ツール。
個人の Google カレンダーと iCloud カレンダーの間で、それぞれの本来の予定を相手のカレンダーへ複製する。

| 元 → 先 | 複製する予定 | 中身 |
|---|---|---|
| 個人 Google → iCloud | 全件 | タイトル・説明・場所つき |
| iCloud → 個人 Google | 全件 | タイトル・説明・場所つき |

- 会社の Google アカウントは同期しない（読みも書きもしない）
- 個人 Google は Gmail からの予定の自動登録を受けるために使う。Gmail が登録した予定も iCloud へ複製される
- 参加者・会議リンク・添付・通知はコピーしない
- 元予定の作成・変更・削除に追従する（5分ごとの定期実行を想定）
- コピーは一方向。予定を直すときは元の予定を直す（コピーを直しても次回の同期で元に戻る）

`config.toml`（カレンダーIDや Apple ID を含む）・鍵・トークンはリポジトリに入れない（`.gitignore` 済み）。

## 構成

- 言語: Python 3.12（[uv](https://docs.astral.sh/uv/) で仮想環境を管理）
- 主な依存: google-api-python-client / google-auth-oauthlib（Google）、caldav / icalendar / recurring-ical-events（iCloud）、keyring（macOS キーチェーン）

```
src/calendar_sync/
  model.py       予定モデルと「印」の定義
  planner.py     同期計画（作成・更新・削除）を立てる純粋ロジックと安全装置
  google_cal.py  Google Calendar API の読み書き
  icloud_cal.py  iCloud（CalDAV）の読み書き
  config.py      config.toml の読み込み
  secrets.py     キーチェーンの読み書き
  report.py      計画の表示
  cli.py         コマンド入口
tests/           単体テスト（ネットワークに触れない）
examples/        デモ用の設定とデータ（実在のアカウントは含まない。テスト用に Google を2つ置いている）
launchd/         定期実行用 LaunchAgent のテンプレート
config.example.toml  設定の雛形（コピーして config.toml を作る。config.toml はコミットしない）
```

## 実行方法

```sh
uv sync                                   # 依存のインストール
uv run pytest                             # 単体テスト

# 実カレンダーを読んで計画だけ出す（dry-run。書き込まない）
uv run calendar-sync sync
uv run calendar-sync sync --show-titles   # 元予定のタイトルも表示（画面確認用）

# 書き込み（dry-run の結果を確認してから。config.toml の [safety] allow_write = true も必要）
uv run calendar-sync sync --apply
```

終了コード: 0 = 正常 / 1 = 一部カレンダーの読み取り失敗・書き込み失敗 / 2 = 設定・ガードによる中止 / 3 = 削除件数の安全上限で中止

## 仕組み

### コピーの「印」

| 側 | 印 |
|---|---|
| Google | `extendedProperties.private` に `calsyncManaged=1`・`calsyncSrcCal`・`calsyncSrcId`・`calsyncTarget` |
| iCloud | VEVENT に `X-CALSYNC-MANAGED:1`・`X-CALSYNC-SRC-CAL`・`X-CALSYNC-SRC-ID`・`X-CALSYNC-TARGET`、かつ UID が `calsync-` で始まる |

- 印が少しでもある予定は複製元にしない（ループ防止）
- 印が完全にそろった予定だけを更新・削除の対象にする（誤削除防止）。印が中途半端な予定は警告を出して触らない
- 書き込み直前に予定を取り直し、印を再確認してから更新・削除する
- 元予定のIDはハッシュ化して印に書く

### 複製ルール（`[[routes]]`）

`config.toml` に元 → 先の組ごとに書く。今の設定は両方向とも `mode = "full"`（全件・詳細つき）。

- `mode`: `busy`（「予定あり」だけ）/ `full`（タイトル・説明・場所も）/ `off`（複製しない）
- `colors = ["11"]`: Google の予定の色IDで絞る（元が Google のときだけ）
- `title_tag = "#家族"`: タイトルにこの文字を含む予定だけ複製する（コピーのタイトルからは外す）

あとで「家族に見せる予定を絞りたい」となったら、`google-personal → icloud` のルールにこれらを足す。

### 複製しない予定

キャンセル済み、自分が辞退した招待、Google の「勤務場所」「誕生日」。

空き時間（予定なし）扱いの予定は、詳細つき（`mode = "full"`）のときだけ「予定なし」のまま複製する（`busy` では複製しない）。

### 安全装置

- 既定は dry-run。`--apply` に加えて `config.toml` の `allow_write = true` がそろったときだけ書き込む
- 読み取りに失敗したカレンダーがあれば、そのカレンダー由来のコピーは消さない
- 1回の削除がカレンダーあたり 20 件を超える、または既存コピーの半分を超えると中止（`[safety]` で調整）
- 実行が重なったら後の方をスキップ（ロックファイル `state/calendar-sync.lock`）
- `--apply` 時のログには元予定のタイトルを出さない

## セットアップ手順

パスワード・トークン・クライアントシークレットは、このリポジトリ・ログ・チャットに書かないでください。すべて macOS キーチェーン（サービス名 `calendar-sync`）に保存します。

### 1. Google Cloud でサービスアカウントを作る

**個人の Google アカウント**でログインして作業します（会社の Workspace 側には作りません）。
OAuth（利用者として許可する方式）は、公開サイトのない個人アプリだと「テスト」のままになり 7 日で認可が切れるため、サービスアカウントを使います。

1. [Google Cloud Console](https://console.cloud.google.com/) で新しいプロジェクトを作る（例: `calendar-sync`）
2. 「API とサービス」→「ライブラリ」で **Google Calendar API** を有効にする
3. 「IAM と管理」→「サービス アカウント」→「サービス アカウントを作成」（名前は例: `calendar-sync`。ロールは付けない）
4. 作ったサービスアカウントの「鍵」タブ →「キーを追加」→「新しい鍵を作成」→ **JSON** でダウンロードする

### 2. 鍵をキーチェーンへ取り込む

```sh
uv run calendar-sync auth import-google-service-account google-personal ~/Downloads/<プロジェクトID>-XXXX.json
rm ~/Downloads/<プロジェクトID>-XXXX.json   # 取り込んだら元ファイルは削除
```

（リポジトリ内に置かないこと。鍵は期限のない合鍵なので、漏れたら Cloud Console でその鍵を削除する）

### 3. 個人のカレンダーをサービスアカウントに共有する

Google カレンダー →「設定」→ 対象カレンダー →「共有する相手」→「ユーザーやグループを追加」で、
手順 2 で表示されたサービスアカウントのアドレス（`...@<プロジェクトID>.iam.gserviceaccount.com`）を追加し、
権限を **「すべての予定の詳細の変更や表示ができます」** にする（「共有の管理」は付けない）。

config.toml の Google カレンダーは `auth = "service_account"` とし、`calendar_id` に共有元のカレンダーID（メインカレンダーなら Gmail アドレス）を書く。`"primary"` はサービスアカウント自身の空のカレンダーを指すので使えない。

（OAuth 方式を使う場合は `auth = "oauth"`（既定）にし、`auth import-google-client <クライアントJSON>` と `auth google google-personal` で許可する）

### 4. iCloud のアプリ用パスワードを発行し、キーチェーンへ保存する

1. [Apple アカウント](https://account.apple.com/) にサインイン →「サインインとセキュリティ」→「App 用パスワード」で新しく発行する（名前の例: `calendar-sync`）
2. ターミナルで次を実行し、表示されたプロンプトにアプリ用パスワードを貼り付ける（コマンドに直接書かないので、シェル履歴に残りません）

```sh
security add-generic-password -U -s calendar-sync -a icloud-app-password:icloud -w
```

### 5. 設定ファイルを作る

```sh
cp config.example.toml config.toml
# config.toml の username を自分の Apple ID に書き換える
```

以降は、`list-calendars` で対象カレンダーを確認 → dry-run で計画を確認 → 書き込みと launchd 登録、の順に進めます。

### 6. 対象カレンダーを確かめる

```sh
uv run calendar-sync list-calendars          # 各アカウントのカレンダー名・ID・URL を表示
```

表示された値で `config.toml` の `calendar_id`（Google）と `calendar_name` または `calendar_url`（iCloud）を設定します。
`key` はコピーの印に書き込まれるため、運用開始後は変えないでください。

### 7. dry-run で確認する

```sh
uv run calendar-sync sync --show-titles
```

作成・更新・削除の予定一覧が出ます。初回はキーチェーンへのアクセス許可ダイアログが出ることがあります。launchd から無人で動かすため「常に許可」を選んでください。

### 8. 書き込みと launchd 登録

1. `config.toml` の `[safety] allow_write = true` にする
2. 手動で 1 回書き込み、両方のカレンダーを目で確認する: `uv run calendar-sync sync --apply`
3. もう一度 `uv run calendar-sync sync` を実行し、計画が「合計 0 件」になること（ループしていないこと）を確認する
4. launchd に登録する

```sh
REPO="$(pwd)"
sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" launchd/local.calendar-sync.plist.template \
  > ~/Library/LaunchAgents/local.calendar-sync.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/local.calendar-sync.plist
tail -f ~/Library/Logs/calendar-sync.log
```

停止するとき:

```sh
launchctl bootout "gui/$(id -u)/local.calendar-sync"
```

LaunchAgent はログイン中のユーザーで動きます。Mac mini を再起動したあとにログインしていないと同期は止まります。

### 認証情報を作り直すとき

- Google: Cloud Console で新しい鍵を作り、手順 2 を再実行（キーチェーンの値は上書きされる）。古い鍵は Cloud Console で削除する
- iCloud: Apple アカウントで古いアプリ用パスワードを取り消し、手順 4 を再実行
- 削除: キーチェーンアクセス.app で「calendar-sync」を検索して削除

## 既知の制約・リスク

- **見える範囲**: 個人 Google の予定はすべて、詳細つきで iCloud のカレンダー（家族と共有している場合は家族）に出る。Gmail が自動登録した予定（予約・航空券など）や、説明欄の会議URL・メモもそのまま出る
- **iCloud の反映遅延**: iCloud 側の変更が CalDAV に現れるまで、また iPhone 等に配信されるまで数分かかることがある。追従は「5分＋α」遅れることがある
- **iCloud のX-プロパティ**: Apple の端末でコピーを編集すると X- プロパティが落ちる可能性がある。その場合 UID の印だけが残り「印が不完全」として以後は触らなくなる（消えないコピーとして残る。警告に件数が出るので、手で消す）
- **Apple 端末の既定の通知**: iPhone/Mac のカレンダー設定で「デフォルトの通知」を有効にしていると、端末側がコピーに通知を付けて表示することがある（サーバーのデータには通知を入れていない）
- **内容の比較**: 詳細つきコピーは元予定と文字列を比べて更新する。Google 側が説明文の改行や HTML を書き換えて保存した場合、毎回「内容の変更」として更新し続ける可能性がある（dry-run を2回続けて、2回目が 0 件になることで確認する）
- **コピーを手で編集・削除した場合**: 編集は次回の同期で元に戻し、削除は元予定が残っていれば作り直す
- **元予定を対象期間外に移した場合**: 期間内のコピーは削除され、移動先が期間に入った時点で作り直される
- **キーチェーンのアクセス許可**: Python を更新すると実行ファイルが変わり、再度アクセス許可ダイアログが出て無人実行が止まることがある
- **Google の通知**: 通知（リマインダー）は API を使う利用者ごとの値なので、サービスアカウントが作ったコピーには、カレンダーの持ち主の「既定の通知」が付く（2026-12-16 確認: 終日のコピーに Google カレンダーの終日予定の既定通知が付いた）。iCloud の元予定と二重に通知されることがあるので、気になる場合は Google カレンダー側の既定の通知を見直す
- **Gmail から自動で作られた予定**: Google カレンダーの「メールの予定のプライバシー」が「自分のみ」だと、サービスアカウントから見えず同期されない。「非公開」にすると、変更権限のある共有先（サービスアカウント）から見える
- **Google の共有の解除**: カレンダーの共有からサービスアカウントを外すと、ログに読み取り失敗が出て同期が止まる（その回は削除をしない）。OAuth 方式（`auth = "oauth"`）で「テスト」のアプリを使う場合は 7 日で認可が切れる
