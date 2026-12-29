# agent-telemetry

Local observability for **Claude Code / Claude Desktop** and **Codex CLI / Codex Desktop** in one Grafana.

Two independent data paths, so a gap in one is covered by the other:

| Path | Source | What you get | Works for Desktop apps |
| --- | --- | --- | --- |
| OTLP | the apps' built-in OpenTelemetry export | cost, token, API latency, tool events, traces | Yes, via `~/.claude/settings.json` and `~/.codex/config.toml` (Desktop apps never read `~/.zshrc`) |
| Transcripts | `~/.claude/projects/**/*.jsonl`, `~/.codex/sessions/**/*.jsonl` | per-session duration, tokens, cache hit ratio, tool calls / failures, repeated commands, retries after failure | Yes, both apps write these files |

```text
Claude Desktop / Code ─┐ OTLP                      ┌─ Prometheus ─┐
Codex  Desktop / CLI ──┴─> otel-collector ─────────┼─ Loki ───────┼─> Grafana :3000
~/.claude/projects ─┐                              └─ Tempo ──────┘
~/.codex/sessions ──┴─> session-indexer :9464 ──> Prometheus (scrape)
```

Transcripts are **summarized, never shipped**: source code, prompts and secrets in them stay on disk.

## Quick start

```bash
mise run setup
cp .env.example .env            # set GF_SECURITY_ADMIN_PASSWORD
mise run up                     # docker compose up -d --build
mise run client:check           # dry run of the Desktop/CLI settings change
mise run client:apply           # write them (backups are created)
# fully quit and reopen Claude Desktop and Codex Desktop
open http://127.0.0.1:3000      # dashboards in the "Agent Telemetry" folder
```

No Docker? `mise run report` reads the transcripts directly and shows where tokens went in the last 7 days,
compared with the 7 days before: by repository (or Orca bot), kind (input, cache write, cache read, output) and model,
plus the sessions whose context grew largest. Use `--days N`, `--top N` or `--json` to change the output.
See the [detailed guide](docs/local-usage.ja.md#週次の集計mise-run-report) for the counting rules.
`uv run --project session-indexer session-indexer report` still prints the per-session table.

Loki and Tempo are built locally from their upstream images with a static BusyBox
`wget` for readiness checks. Their non-root users and entrypoints are inherited.
After updating a Dockerfile, run `mise run up` (or `docker compose up -d --build`)
to rebuild the images; `docker compose pull` alone does not update them.
Use `bash scripts/test-storage-health.sh` to test both probes in an isolated stack
(Docker Compose 2.24.4 or later). The test removes only its own containers, volumes, and built images.

## Verify what actually arrives (do this once)

Desktop apps may send fewer signals than the CLIs. Do not assume; check:

1. Set `DEBUG_VERBOSITY=detailed` in `.env`, `docker compose up -d otel-collector`.
2. `mise run verify`, then run one small task in each Desktop app.
3. Note which of metrics / logs / traces appear per app; set verbosity back to `basic` and run `docker compose up -d otel-collector` again (the running container keeps the old value).

Anything missing on the OTLP path is still covered by the **Agent Sessions** dashboard (transcript path).

## Dashboards

| Dashboard | Source |
| --- | --- |
| Agent Sessions (Claude + Codex) | session-indexer (new) |
| Claude Code / Codex CLI / Comparison / Overview | OTLP (from llm-cli-telemetry) |
| Tokens and Cost (optional, UID `token-cost`) | OTLP |

### Optional dashboards (Orca users)

Token usage, cost and cache-hit panels from Overview, Comparison and Claude Code live in a
separate **Tokens and Cost** dashboard (`grafana/dashboards-optional/token-cost.json`).
Retries, commits, PRs, latency and logs stay in the original dashboards.
It is on by default. If Orca already shows your token usage and cost, turn it off in `.env`:

```bash
COMPOSE_FILE=compose.yaml:compose.orca.yaml   # Docker Compose 2.24.4 or later
```

Then run `mise run up`. `compose.orca.yaml` only stops mounting the optional provisioning file,
so Grafana removes that dashboard. Collection (collector, session-indexer, Prometheus) is unchanged,
and Agent Sessions keeps its per-session token columns. Remove the line and run `mise run up` to bring it back.

Changes for existing users:

- Overview, Comparison and Claude Code keep their UIDs, stars and remaining panel IDs, but their token,
  cost and cache panels moved to `token-cost`. Links to those panels (`viewPanel=`) no longer work.
- Edits saved from the Grafana UI to these three dashboards are overwritten by the provisioned files.
- The Gemini CLI panels inherited from llm-cli-telemetry were removed.

### Retention and scan window

Two `.env` settings decide how far back you can look, and they work differently:

- `PROMETHEUS_RETENTION` (default `90d`) is how long Prometheus keeps **every** sample, not only tokens:
  active time, tool failures, retries and the OTLP metrics as well. Older samples are deleted,
  and raising the value later does not bring them back.
- `LOOKBACK_DAYS` (default `14`) is not storage. session-indexer only reads transcript files modified
  within this many days and drops older ones from its output, so shortening it removes older sessions
  from the current Agent Sessions list and totals at the next scan. Raising it again brings them back
  while the JSONL files are still on disk.

Keep `PROMETHEUS_RETENTION` at least as long as the longest period you want to chart here, and
`LOOKBACK_DAYS` at least as long as the period you want Agent Sessions to list. Seeing token usage in
another tool such as Orca does not replace either: this stack cannot read that tool's history.
Shorten them only to save disk, and only to periods you no longer need in this Grafana.

## Metrics from session-indexer

All gauges carry `tool`, `session_id`, `project` (`project` = repo name from Codex git metadata, else the cwd basename; Claude worktrees under `<repo>/.claude/worktrees/` map to `<repo>`).

`agent_session_{start_time_seconds,wall_seconds,active_seconds,tokens{type},cache_hit_ratio,tool_calls,tool_failures,shell_commands,repeated_commands,retries_after_failure,parse_errors}`, `agent_session_info{model}`, `agent_indexer_*`.

- **active_seconds**: sum of gaps between events, ignoring gaps longer than `IDLE_GAP_SECONDS` (default 300). Wall time includes idle time and is misleading for interactive sessions.
- **retries_after_failure**: a shell command re-run while its previous run had failed. The main "stuck in a loop" signal.
- Codex `input_tokens` excludes cached tokens (OpenAI reports cached inside input; it is split out here so the ratio is comparable with Claude).
- Codex subagent threads (`parent_thread_id`) are merged into their parent session, like Claude subagents. Empty subagent stubs are skipped.
- Codex Desktop runs tools through `exec`/`js` wrappers; `tool_calls` counts the executed items (commands, MCP calls, file changes) reported as `item_completed`, not the wrappers.

The transcript formats are undocumented. If numbers look wrong after an app update, inspect the structure without exposing content:

```bash
uv run --project session-indexer session-indexer schema ~/.codex/sessions/2026/10/29/rollout-....jsonl
```

## Offline usage reports

An additional local CLI generates a self-contained HTML/JSON usage report and deterministic improvement candidates:

```bash
mise run usage:report -- --timezone Asia/Tokyo
uv run --locked --project session-indexer agent-telemetry --json --output report.json
uv run --locked --project session-indexer agent-telemetry --analyze --from-report report.json
```

Reports exclude transcript bodies, tool arguments and result text. They include private metadata such as
session IDs, repository names, local paths and timestamps; review them before sharing.
No LLM, API key or external service is used. `mise run report` covers the weekly summary.
Plaintext and gzip work on the pinned Python 3.13; Zstandard requires a Python build with
`compression.zstd` (3.14+). Unsupported compressed files are counted and skipped.
The optional `mise run usage:hook-config` prints advisory hook configuration without installing it.
The [detailed guide](docs/local-usage.ja.md) covers metrics, limitations and preserving existing hooks.

## Security

- Every port is bound to `127.0.0.1`. Grafana has no default password and anonymous access is off.
- Trace redaction retains numeric token counts, HTTP status, and retry diagnostics while excluding tool content.
- Transcript dirs are mounted read-only into a read-only, non-root, capability-free container.
- `log_user_prompt = false` for Codex; Claude Code redacts prompts unless `OTEL_LOG_USER_PROMPTS=1`.

## Credits

Based on [Mizune/llm-cli-telemetry](https://github.com/Mizune/llm-cli-telemetry) (MIT, commit `6d224e8`): Loki/Tempo configs, datasources, recording rule and four dashboards. See `docs/THIRD_PARTY_LICENSE-llm-cli-telemetry`.

Japanese: [docs/README.ja.md](docs/README.ja.md)

## Development standards

This repository uses the `python-uv` profile of dev-standards for `session-indexer`.
Run `mise run standards:prepare` before working and `mise run standards:verify`
followed by `mise run standards:finish` before finishing. `mise run check` runs the
configuration checks, existing Lefthook checks, Ruff, pytest, and package build.
The previous combined test task is available as `mise run indexer:test`.

Check the applied dev-standards version with:

```bash
mise run standards:version
```

This reads `.standards/lock.json`, independently of the launcher CLI version.
`standards:prepare` also prints the applied version and bundle hash after checking configuration.
`dev-standards version` reports the CLI executable's own version.

Edit project settings in `.standards/mise.project.toml`,
`.standards/tasks.project.toml`, and the other `.standards/*.local` sources.
Save and review a plan with
`./.standards/cache/dev-standards plan --output .standards/plans/update.json`,
then apply it with `./.standards/cache/dev-standards apply --plan .standards/plans/update.json`.
`docs/decisions/0001-language.md` records why Python is retained.
Existing Compose operations and client settings tasks keep their names.
The original CI workflow remains alongside the generated Dev Standards workflow.

The configured local maintenance host distributes updates through verified, automatically merged PRs.
A fresh clone does not create or enable a maintenance schedule.

The Renovate hook invokes mise's pinned Node/npx directly, so a different system
Node cannot load native RE2 modules from the wrong ABI. RE2 fallback is a failed
check. The hook keeps a separate npm cache per Node ABI (`node-abi-<ABI>` under npm's configured cache),
so the first run after a Node major update downloads Renovate again. Its pinned
Renovate version remains tracked by the custom manager in `renovate.json5`.

On a new checkout, build/install the dev-standards version recorded in `.standards/lock.json`,
then run `dev-standards sync` to populate the ignored CLI cache before using the standards tasks.
