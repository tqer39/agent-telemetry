# agent-telemetry 📊

**Claude Code / Claude Desktop** と **Codex CLI / Codex Desktop** の利用状況を、1つの Grafana でローカルに観測するための構成です。

データの取り込み経路を2本用意しているので、片方に欠けがあってももう片方で補えます。

| 経路 | 取得元 | 得られるもの | Desktop アプリ |
| --- | --- | --- | --- |
| OTLP | 各アプリに組み込みの OpenTelemetry 出力 | コスト、トークン、API レイテンシ、ツールのイベント、トレース | 対応。`~/.claude/settings.json` と `~/.codex/config.toml` で設定する（Desktop アプリは `~/.zshrc` を読まないため） |
| 会話記録（Transcript） | `~/.claude/projects/**/*.jsonl` と `~/.codex/sessions/**/*.jsonl` | セッションごとの所要時間、トークン数、キャッシュ率、ツール呼び出し数と失敗数、同じコマンドの反復回数、失敗後の再実行回数 | 対応。どちらのアプリもこのファイルを書き出す |

```mermaid
flowchart LR
  CD[Claude Desktop / Code] -- OTLP --> OC[otel-collector]
  XD[Codex Desktop / CLI] -- OTLP --> OC
  OC --> P[Prometheus]
  OC --> L[Loki]
  OC --> T[Tempo]
  J1[~/.claude/projects<br/>（JSONL）] --> SI[session-indexer<br/>（:9464）]
  J2[~/.codex/sessions<br/>（JSONL）] --> SI
  SI -- scrape --> P
  P --> G[Grafana<br/>（127.0.0.1:3000）]
  L --> G
  T --> G
```

会話記録は **集計した数値だけを送り、中身はどこにも送りません**。ソースコード、プロンプト、シークレットはディスク上に残ったままです。

## 🚀 使い方

```bash
mise run setup
cp .env.example .env            # GF_SECURITY_ADMIN_PASSWORD を設定する
mise run up                     # docker compose up -d --build
mise run client:check           # Desktop と CLI の設定変更内容を確認（ドライラン、ファイルは変更しない）
mise run client:apply           # 設定を書き込む（バックアップを自動で作成）
# Claude Desktop と Codex Desktop を完全に終了してから、起動し直す
open http://127.0.0.1:3000      # 「Agent Telemetry」フォルダにダッシュボードがある
```

Docker を使わない場合は `mise run report` を実行してください。会話記録を直接読み、直近 7 日のトークンの使い道を、その前の 7 日と比べて表示します。
リポジトリ（または Orca のボット）、種類（入力・キャッシュ書き込み・キャッシュ読み取り・出力）、モデルごとの合計と、文脈が大きくなったセッションの上位が出ます。
`--days N`、`--top N`、`--json` で出力を変えられます。数え方は[詳しい説明](local-usage.ja.md#週次の集計mise-run-report)を参照してください。
セッションごとの集計表は `uv run --project session-indexer session-indexer report` で出力できます。

Loki と Tempo は、readiness 検査用の静的 BusyBox `wget` を上流イメージに追加してローカルでビルドします。
非 root ユーザーとエントリーポイントは上流の設定を引き継ぎます。
Dockerfile の更新後は `mise run up`（または `docker compose up -d --build`）で再ビルドしてください。
`docker compose pull` だけでは、ビルド済みイメージは更新されません。
`bash scripts/test-storage-health.sh` で、独立したスタック上の正常応答と HTTP エラーを検査できます
（Docker Compose 2.24.4 以降）。検査後に削除するのは、その検査専用のコンテナ・ボリューム・ビルドしたイメージだけです。

## ✅ 実際にデータが届いているか確認する（最初に1回）

Desktop アプリは CLI より送るデータの種類が少ない可能性があります。思い込まずに確認してください。

1. `.env` で `DEBUG_VERBOSITY=detailed` に設定し、`docker compose up -d otel-collector` を実行する。
2. `mise run verify` を実行した状態で、各 Desktop アプリで小さなタスクを1つずつ実行する。
3. アプリごとに、メトリクス・ログ・トレースのどれが届いたかを記録する。終わったら `basic` に戻し、もう一度 `docker compose up -d otel-collector` を実行する（実行中のコンテナは古い値のまま動き続けるため）。

OTLP 経路で届かないデータがあっても、**Agent Sessions** ダッシュボード（会話記録の経路）で補えます。

## 📈 ダッシュボード

| ダッシュボード | 取得元 |
| --- | --- |
| Agent Sessions（Claude + Codex） | session-indexer（今回新規に作成） |
| Claude Code / Codex CLI / Comparison / Overview | OTLP（llm-cli-telemetry から流用） |
| トークンとコスト（任意、UID `token-cost`） | OTLP |

### 任意のダッシュボード（Orca を使う場合）

Overview・Comparison・Claude Code にあったトークン使用量・コスト・キャッシュヒット率のパネルは、
別の **トークンとコスト** ダッシュボード（`grafana/dashboards-optional/token-cost.json`）にまとめています。
手戻り・コミット・PR・処理時間・ログのパネルは元のダッシュボードに残しています。
既定では表示されます。Orca でトークン使用量とコストを見ているなら、`.env` に次の行を書くと外せます。

```bash
COMPOSE_FILE=compose.yaml:compose.orca.yaml   # Docker Compose 2.24.4 以降が必要
```

書いたら `mise run up` を実行します。`compose.orca.yaml` は任意ダッシュボードの provisioning ファイルをマウントしないので、
Grafana がそのダッシュボードを削除します。データの収集（collector・session-indexer・Prometheus）は変わらず、
Agent Sessions のセッション別トークン数も残ります。戻すときは行を消して `mise run up` を実行します。

既存の利用者への影響:

- Overview・Comparison・Claude Code の UID、スター、残ったパネルの ID は変わりません。ただし、トークン・コスト・キャッシュの
  パネルは `token-cost` に移ったので、それらのパネルへのリンク（`viewPanel=`）は使えなくなります。
- この3つのダッシュボードを Grafana の画面から保存して変更していた場合、その変更は provisioning のファイルで上書きされます。
- llm-cli-telemetry から引き継いだ Gemini CLI 用のパネルは削除しました。

### 保持期間と走査の期間

どこまで過去を見られるかは `.env` の 2 つの設定で決まります。2 つは役割が違います。

- `PROMETHEUS_RETENTION`（既定 `90d`）は、Prometheus が**すべての**サンプルを残す期間です。トークンだけでなく、
  実作業時間・ツール失敗・再実行や OTLP のメトリクスも対象です。期間を過ぎたサンプルは削除され、
  あとで値を長くしても戻りません。
- `LOOKBACK_DAYS`（既定 `14`）は保存期間ではありません。session-indexer は、更新日時がこの日数以内の会話記録だけを読み、
  それより古いものは出力から外します。短くすると、次の走査で古いセッションが Agent Sessions の今の一覧と集計から消えます。
  JSONL ファイルが残っていれば、値を長く戻すと再び表示されます。

`PROMETHEUS_RETENTION` は、この Grafana でグラフを見たい最も長い期間以上に、`LOOKBACK_DAYS` は Agent Sessions に
一覧を出したい期間以上にしておきます。Orca などほかのツールでトークン使用量を見ていても、どちらの代わりにもなりません。
このスタックはそのツールの履歴を読めないためです。短くするのはディスクを節約したいときだけにして、
この Grafana で見る必要がなくなった期間までにとどめてください。

## 📏 session-indexer が出すメトリクス

すべてのゲージに `tool`、`session_id`、`project` のラベルが付きます。`project` は、Codex で git 情報からリポジトリ名が分かればその名前、それ以外は作業ディレクトリ（cwd）の末尾の名前です。Claude のワークツリー（`<repo>/.claude/worktrees/<名前>`）は `<repo>` にまとめます。

- **active_seconds**：イベント間の時間を合計したもの。ただし `IDLE_GAP_SECONDS`（既定 300 秒）を超える間隔は放置時間とみなして除外します。開始から終了までの時間（wall）は放置時間を含むので、対話型のセッションでは実態とずれます。
- **retries_after_failure**：直前の実行が失敗したコマンドを、同じ内容でもう一度実行した回数。**ループに陥っていることを示す最重要シグナル**です。
- **Codex の input_tokens**：キャッシュ分を除いた値です。OpenAI はキャッシュ分を input に含めて報告するため、ここでは分離して Claude と比較できる形にしています。
- **Codex のサブエージェント**：`parent_thread_id` を持つスレッドは親セッションに合算します（Claude のサブエージェントと同じ扱い）。中身のない空のサブエージェントファイルは除外します。
- **Codex Desktop の tool_calls**：Desktop はツールを `exec` / `js` で包んで呼ぶため、包みの呼び出しではなく、`item_completed` として記録される実際の実行（コマンド、MCP 呼び出し、ファイル変更）を数えます。

会話記録のファイル形式は公開仕様がありません。アプリの更新後に数値がおかしくなったら、次のコマンドで構造を確認してください。キー名と型だけを表示し、中身は表示しません。

```bash
uv run --project session-indexer session-indexer schema ~/.codex/sessions/2026/10/29/rollout-....jsonl
```

## ローカルの利用量・改善候補レポート

週次の集計（`mise run report`）に加え、外部サービスを使わずにHTML/JSONレポートと改善候補を生成できます。

```bash
mise run usage:report -- --timezone Asia/Tokyo
uv run --locked --project session-indexer agent-telemetry --json --output report.json
uv run --locked --project session-indexer agent-telemetry --analyze --from-report report.json
```

会話本文、ツール引数、結果本文は出力しません。セッションID・リポジトリ名・作業パス・日時は含むため、
共有前に内容を確認してください。LLM・APIキーは不要です。固定Python 3.13では非圧縮・gzipを読み取り、
Zstandardは `compression.zstd` が利用できる3.14以降で対応します。未対応のファイルは件数を表示して除外します。
`mise run usage:hook-config` は任意の助言hookの設定を出力するだけで、自動登録しません。
指標の定義、制約、既存hookを保持した設定方法は[詳細ガイド](local-usage.ja.md)を参照してください。

## 🔒 セキュリティ

トレースでは数値のトークン数・HTTP ステータス・リトライ診断を保持し、ツール本文は除去します。

- すべてのポートを `127.0.0.1` にのみ公開しています。Grafana には初期パスワードがなく、匿名アクセスも無効です。
- 会話記録のディレクトリは読み取り専用でマウントしています。マウント先のコンテナ自体も、読み取り専用・非 root・権限（capability）なしで動かしています。
- Codex は `log_user_prompt = false` にしています。Claude Code は `OTEL_LOG_USER_PROMPTS=1` を設定しない限りプロンプトを伏せて送ります。

## 🙏 クレジット

[Mizune/llm-cli-telemetry](https://github.com/Mizune/llm-cli-telemetry)（MIT、コミット `6d224e8`）をベースにしています。Loki と Tempo の設定、データソース定義、記録ルール、ダッシュボード4種を流用しました。ライセンスは `docs/THIRD_PARTY_LICENSE-llm-cli-telemetry` を参照してください。

## 共通開発ルール

`session-indexer` に dev-standards の `python-uv` プロファイルを適用しています。
作業開始時に `mise run standards:prepare`、終了前に `mise run standards:verify` と
`mise run standards:finish` を実行します。`mise run check` は設定整合性、既存の
Lefthook、Ruff、pytest、パッケージビルドを検査します。
従来のテストと lint をまとめたタスクは `mise run indexer:test` として保持しています。

適用されている dev-standards の版は、次のコマンドで確認できます。

```bash
mise run standards:version
```

起動用 CLI 自身の版に依存せず、`.standards/lock.json` の採用版を表示します。
`standards:prepare` も、設定検査の後に適用版とバンドルのハッシュを表示します。
`dev-standards version` は CLI 実行ファイル自身の版を表示します。

設定は `.standards/mise.project.toml`、`.standards/tasks.project.toml` と
`.standards/*.local` の正本を編集します。
`./.standards/cache/dev-standards plan --output .standards/plans/update.json` で計画を保存・確認し、
`./.standards/cache/dev-standards apply --plan .standards/plans/update.json` で適用します。
Python を継続採用する理由は `docs/decisions/0001-language.md` に記録しています。
既存の Compose 操作とクライアント設定タスクの名前は維持しています。
既存 CI と生成された Dev Standards workflow は併存します。

設定済みのローカル保守ホストが、検証済み PR の自動マージを通じて更新を配布します。
新規 clone だけでは保守の定期実行は作成・有効化されません。

Renovate の hook は mise で固定した Node/npx を直接起動し、システムの別版 Node が
異なる ABI の RE2 を読み込むことを防ぎます。RE2 のフォールバックは検査失敗として扱います。
npm のキャッシュは Node の ABI ごとに分けるので（npm に設定されたキャッシュの下の `node-abi-<ABI>`）、Node のメジャー更新後の初回は
Renovate を取得し直します。
Renovate の固定版は `renovate.json5` の custom manager で引き続き更新対象にしています。

新規 checkout では、`.standards/lock.json` に記録された版の dev-standards CLI をビルド・インストールし、
`dev-standards sync` で Git 管理外の CLI キャッシュを配置してから共通タスクを実行します。
