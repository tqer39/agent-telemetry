"""Compare token usage by repository and model with the preceding period (counts only, no content)."""

import argparse
import json
import os
import unicodedata
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from .efficiency import remote_name, repository
from .logs import READ_ERRORS, ZstdUnavailableError, candidates
from .report import DIAGNOSTIC_LABELS
from .usage import FIELDS, read_session

UNKNOWN = "不明"
KINDS = ("input", "cache_write", "cache_read", "output")
KIND_LABELS = {"input": "入力", "cache_write": "キャッシュ書込", "cache_read": "キャッシュ読取", "output": "出力"}


@lru_cache(maxsize=2048)
def owner(cwd, recorded_remote=None):
    """Name the bot or repository a working directory belongs to, even after its worktree was removed."""
    if cwd:
        path = Path(cwd)
        parts = path.parts
        for i in range(len(parts) - 2):
            if parts[i : i + 2] == (".orca", "bots"):
                return f"bot:{parts[i + 2]}"
        # A removed worktree still sits below its repository, or in a sibling "<repo>-worktrees" directory.
        # The nearest match wins, so an unrelated repository that encloses both is only the last resort.
        for p in (path, *path.parents):
            root = p.with_name(p.name.removesuffix("-worktrees")) if p.name.endswith("-worktrees") and not (p / ".git").exists() else p
            if (root / ".git").exists():
                found = repository(str(root))
                if not found["key"].startswith("cwd:"):
                    return found["label"]
    # The local origin comes first because a recorded URL can predate a repository rename.
    return remote_name(recorded_remote) or UNKNOWN


def split(counts):
    """`input` from usage.tokens() includes cached tokens; make the four kinds disjoint."""
    fresh = max(0, counts["input"] - counts["cache_read"] - counts["cache_write"])
    return {"input": fresh, "cache_write": counts["cache_write"], "cache_read": counts["cache_read"], "output": counts["output"]}


def collect(claude_root, codex_root, since, diagnostics):
    """Return one record per model response written in files touched after `since`."""
    responses = {}
    for provider, roots in (
        ("claude", [Path(claude_root)]),
        ("codex", [Path(codex_root) / "sessions", Path(codex_root) / "archived_sessions"]),
    ):
        if not any(root.is_dir() for root in roots):
            diagnostics[f"missing_{provider}_logs"] += 1
        for root in roots:
            for alternatives in candidates(root, diagnostics):
                for path in alternatives:
                    try:
                        if path.stat().st_mtime < since.timestamp():
                            break
                        # Tool traces are not needed here, so keep none of them.
                        states = read_session(path, provider, diagnostics, lambda dt: False)
                    except ZstdUnavailableError:
                        diagnostics["zstd_unavailable_files"] += 1
                        continue
                    except READ_ERRORS:
                        diagnostics["unreadable_files"] += 1
                        continue
                    for _, _, records, trace in states:
                        for key, _, sid, dt, model, counts, evidence in records:
                            if dt is None:
                                diagnostics["usage_without_timestamp"] += 1
                                continue
                            # Resumed and forked sessions copy earlier responses under a new session id.
                            # Old cumulative Codex counters have no response id, so they stay separate per session.
                            estimated = evidence["format"] == "codex_cumulative_delta"
                            key = key if estimated else (provider, key[2])
                            old = responses.get(key)
                            if old:
                                old["counts"] = {k: max(old["counts"][k], counts[k]) for k in FIELDS}
                                old["at"] = min(old["at"], dt)
                                continue
                            responses[key] = {
                                "provider": provider,
                                "session_id": sid,
                                "at": dt,
                                "model": model,
                                "counts": counts,
                                "estimated": estimated,
                                "owner": (trace["cwd"], trace["recorded_remote"]),
                            }
                    break
    return list(responses.values())


def build(claude_root, codex_root, days=7, top=10, now=None):
    now = now or datetime.now(UTC)
    middle = now - timedelta(days=days)
    start = middle - timedelta(days=days)
    diagnostics = defaultdict(int)

    def bucket():
        return {period: dict.fromkeys((*KINDS, "total", "responses"), 0) for period in ("current", "previous")}

    total = bucket()
    repositories, models, breakdown = defaultdict(bucket), defaultdict(bucket), defaultdict(bucket)
    sessions = {}
    for r in collect(claude_root, codex_root, start, diagnostics):
        if not start <= r["at"] < now:
            continue
        counts = split(r["counts"])
        amount = sum(counts.values())
        if not amount:
            continue
        diagnostics["estimated_responses"] += r["estimated"]
        period = "current" if r["at"] >= middle else "previous"
        name = owner(*r["owner"])
        model = (r["provider"], r["model"])
        for target in (total, repositories[(name,)], models[model], breakdown[(name, *model)]):
            for kind in KINDS:
                target[period][kind] += counts[kind]
            target[period]["total"] += amount
            target[period]["responses"] += 1
        if period == "current":
            context = amount - counts["output"]
            s = sessions.setdefault(
                (r["provider"], r["session_id"]),
                {
                    "provider": r["provider"],
                    "session_id": r["session_id"],
                    "repository": name,
                    "peak_context": 0,
                    "context_sum": 0,
                    "responses": 0,
                    "total": 0,
                },
            )
            s["peak_context"] = max(s["peak_context"], context)
            s["context_sum"] += context
            s["responses"] += 1
            s["total"] += amount
    for s in sessions.values():
        s["average_context"] = round(s.pop("context_sum") / s["responses"])

    def rows(groups, names):
        found = [dict(zip(names, key, strict=True), **change(value)) for key, value in groups.items()]
        return sorted(found, key=lambda r: (-r["current"]["total"], -r["previous"]["total"], [r[n] for n in names]))

    return {
        "days": days,
        "previous_start": start.isoformat(),
        "start": middle.isoformat(),
        "end": now.isoformat(),
        "total": change(total),
        "repositories": rows(repositories, ("repository",)),
        "models": rows(models, ("provider", "model")),
        "breakdown": rows(breakdown, ("repository", "provider", "model")),
        "largest_contexts": sorted(sessions.values(), key=lambda s: (-s["peak_context"], s["session_id"]))[:top],
        "diagnostics": {k: v for k, v in diagnostics.items() if v},
    }


def change(value):
    return dict(value, difference={k: value["current"][k] - value["previous"][k] for k in value["current"]})


def table(header, rows):
    """Align by display width; the last column is free text and stays unpadded."""

    def width(text):
        return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)

    cells = [header, *([f"{v:,}" if isinstance(v, int) else str(v) for v in row] for row in rows)]
    widths = [max(width(row[i]) for row in cells) for i in range(len(header) - 1)]
    return ["  ".join([*(" " * (w - width(c)) + c for w, c in zip(widths, row, strict=False)), row[-1]]) for row in cells]


def render_text(data):
    def local(value):
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M")

    def ratio(row):
        before = row["previous"]["total"]
        return f"{row['difference']['total'] / before:+.0%}" if before else "-"

    def usage(name, rows):
        header = ["合計", "前期間との差", "増減率", *KIND_LABELS.values(), "応答数", name]
        return table(
            header,
            [
                [
                    r["current"]["total"],
                    f"{r['difference']['total']:+,}",
                    ratio(r),
                    *(r["current"][k] for k in (*KINDS, "responses")),
                    label,
                ]
                for label, r in rows
            ],
        )

    total = data["total"]
    lines = [
        f"トークンの使い道: {local(data['start'])} 〜 {local(data['end'])}（直近 {data['days']} 日と、その前の {data['days']} 日の比較）"
    ]
    lines += ["", "■ 種類別"]
    lines += table(
        ["今回", "前期間", "差", "種類"],
        [
            [total["current"][k], total["previous"][k], f"{total['difference'][k]:+,}", label]
            for k, label in [*KIND_LABELS.items(), ("total", "合計")]
        ],
    )
    lines += ["", "■ リポジトリ・ボット別", *usage("リポジトリ", [(r["repository"], r) for r in data["repositories"]])]
    lines += ["", "■ モデル別", *usage("モデル", [(f"{r['provider']} {r['model']}", r) for r in data["models"]])]
    lines += ["", "■ 文脈が大きくなったセッション（1 応答あたりの入力とキャッシュの合計）"]
    lines += table(
        ["最大", "平均", "応答数", "合計", "セッション / リポジトリ"],
        [
            [s["peak_context"], s["average_context"], s["responses"], s["total"], f"{s['provider']} {s['session_id']}  {s['repository']}"]
            for s in data["largest_contexts"]
        ],
    )
    if data["diagnostics"]:
        lines += [
            "",
            "記録の注意点: " + " / ".join(f"{DIAGNOSTIC_LABELS.get(k, k)}: {v}" for k, v in sorted(data["diagnostics"].items())),
        ]
    return "\n".join(lines)


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("1以上を指定してください")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(prog="report", description="トークンの使い道をリポジトリ・種類・モデル別に集計し、前の期間と比べる")
    parser.add_argument("--days", type=positive, default=7, help="集計する日数（現在時刻までの 24 時間単位、既定7）")
    parser.add_argument("--top", type=positive, default=10, help="文脈が大きいセッションの表示数（既定10）")
    parser.add_argument("--json", action="store_true", help="表の代わりにJSONを出力")
    args = parser.parse_args(argv)
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser() / "projects"
    codex = Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
    data = build(claude, codex, args.days, args.top)
    print(json.dumps(data, ensure_ascii=False, indent=2) if args.json else render_text(data))


if __name__ == "__main__":
    main()
