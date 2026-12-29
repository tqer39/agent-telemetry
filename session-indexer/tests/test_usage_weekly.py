import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from agent_telemetry.weekly import build, main, owner, render_text


class WeeklyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(owner.cache_clear)
        self.root = Path(self.temp.name).resolve()
        self.claude = self.root / "claude"
        self.codex = self.root / "codex"
        self.now = datetime.now(UTC)

    def write(self, path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    def claude_row(self, message="m1", session="s1", cwd="/missing/place", days_ago=1, **usage):
        counts = {"input_tokens": 5, "output_tokens": 10, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 20}
        return {
            "type": "assistant",
            "sessionId": session,
            "cwd": cwd,
            "timestamp": (self.now - timedelta(days=days_ago)).isoformat(),
            "message": {"id": message, "model": "claude-test", "content": "SECRET PROMPT", "usage": counts | usage},
        }

    def codex_rows(self, cwd="/missing/place", remote=None, session="c1"):
        at = (self.now - timedelta(days=1)).isoformat()
        usage = {"input_tokens": 100, "cached_input_tokens": 70, "cache_write_input_tokens": 10, "output_tokens": 7}
        return [
            {"type": "session_meta", "timestamp": at, "payload": {"id": session, "cwd": cwd, "git": {"repository_url": remote}}},
            {"type": "turn_context", "timestamp": at, "payload": {"model": "gpt-test"}},
            {"type": "token_usage_record", "timestamp": at, "payload": {"response_id": "r1", "usage": usage}},
            {"type": "event_msg", "timestamp": at, "payload": {"type": "token_count", "info": {"total_token_usage": usage}}},
        ]

    def build(self, **options):
        return build(self.claude, self.codex, now=self.now, **options)

    def git_repo(self, name):
        repo = self.root / name
        repo.mkdir(parents=True)
        # Under a Git hook, an inherited GIT_DIR would make these commands modify the calling repository.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        for args in (["init", "-q"], ["remote", "add", "origin", f"https://example.com/team/{name}.git"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True, env=env)  # noqa: S603, S607
        return repo

    def test_repeated_lines_and_copies_in_resumed_sessions_count_once(self):
        self.write(self.claude / "p/s1.jsonl", [self.claude_row(output_tokens=1), self.claude_row(), self.claude_row()])
        self.write(self.claude / "p/s2.jsonl", [self.claude_row(session="s2"), self.claude_row("m2", session="s2")])
        current = self.build()["total"]["current"]
        self.assertEqual(current, {"input": 10, "cache_write": 40, "cache_read": 200, "output": 20, "total": 270, "responses": 2})

    def test_codex_kinds_are_disjoint_and_cumulative_events_are_not_added(self):
        self.write(self.codex / "sessions/a.jsonl", self.codex_rows())
        self.write(self.codex / "archived_sessions/a.jsonl", self.codex_rows())
        data = self.build()
        self.assertEqual(
            data["total"]["current"], {"input": 20, "cache_write": 10, "cache_read": 70, "output": 7, "total": 107, "responses": 1}
        )
        self.assertEqual([(m["provider"], m["model"]) for m in data["models"]], [("codex", "gpt-test")])

    def test_codex_forks_count_responses_once_but_keep_cumulative_sessions_apart(self):
        for name in ("c1", "c2"):
            self.write(self.codex / f"sessions/{name}.jsonl", self.codex_rows(session=name))
        data = self.build()
        self.assertEqual((data["total"]["current"]["responses"], data["diagnostics"].get("estimated_responses")), (1, None))
        for name in ("c1", "c2"):
            rows = [r for r in self.codex_rows(session=name) if r["type"] != "token_usage_record"]
            self.write(self.codex / f"sessions/{name}.jsonl", rows)
        data = self.build()
        self.assertEqual((data["total"]["current"]["total"], data["diagnostics"]["estimated_responses"]), (214, 2))
        self.assertIn("推定した応答", render_text(data))

    def test_periods_are_rolling_and_older_usage_is_ignored(self):
        rows = [self.claude_row(f"m{d}", days_ago=d) for d in (1, 6.9, 7.1, 13.9, 14.1)]
        for row, output in zip(rows, (1, 2, 4, 8, 16), strict=True):
            row["message"]["usage"]["output_tokens"] = output
        self.write(self.claude / "p/s1.jsonl", rows)
        total = self.build()["total"]
        self.assertEqual((total["current"]["output"], total["previous"]["output"], total["difference"]["output"]), (3, 12, -9))

    def test_owner_groups_worktrees_bots_and_unknown(self):
        repo = self.git_repo("app")
        (self.root / "app-worktrees").mkdir()
        (repo / "sub").mkdir()
        expected = "example.com/team/app"
        for cwd in (repo, repo / "sub", repo / "gone", repo / ".claude/worktrees/gone/src", self.root / "app-worktrees/gone"):
            self.assertEqual(owner(str(cwd)), expected, cwd)
        self.assertEqual(owner("/home/x/.orca/bots/helper"), "bot:helper")
        self.assertEqual(owner("/home/x/.orca/bots/helper/tmp", "https://example.com/team/app.git"), "bot:helper")
        self.assertEqual(owner(str(self.root / "gone"), "git@example.com:team/app.git"), expected)
        self.assertEqual(owner(str(self.root / "gone")), "不明")
        self.assertEqual(owner(None), "不明")

    def test_worktree_sibling_wins_over_an_enclosing_repository(self):
        self.git_repo("outer")
        self.git_repo("outer/app")
        (self.root / "outer/app-worktrees").mkdir()
        self.assertEqual(owner(str(self.root / "outer/app-worktrees/gone")), "example.com/team/outer/app")
        nested = self.git_repo("outer/app-worktrees/live/nested")
        self.assertEqual(owner(str(nested / "gone")), "example.com/team/outer/app-worktrees/live/nested")

    def test_unknown_usage_stays_in_the_totals(self):
        repo = self.git_repo("app")
        rows = [self.claude_row(cwd=str(repo / "gone"))]
        self.write(self.claude / "p/s1.jsonl", rows)
        self.write(self.claude / "p/s2.jsonl", [self.claude_row("m2", session="s2", cwd=str(self.root / "gone"))])
        data = self.build()
        self.assertEqual({r["repository"] for r in data["repositories"]}, {"example.com/team/app", "不明"})
        for table in ("repositories", "models", "breakdown"):
            self.assertEqual(sum(r["current"]["total"] for r in data[table]), data["total"]["current"]["total"])

    def test_largest_contexts_and_no_content_in_output(self):
        self.write(self.claude / "p/s1.jsonl", [self.claude_row(), self.claude_row("m2", cache_read_input_tokens=975)])
        self.write(self.claude / "p/s2.jsonl", [self.claude_row("m3", session="s2")])
        data = self.build(top=1)
        [session] = data["largest_contexts"]
        self.assertEqual((session["session_id"], session["peak_context"], session["average_context"]), ("s1", 1000, 562))
        for output in (json.dumps(data), render_text(data)):
            self.assertNotIn("SECRET", output)

    def test_missing_logs_are_reported(self):
        data = self.build()
        self.assertEqual(data["diagnostics"], {"missing_claude_logs": 1, "missing_codex_logs": 1})
        self.assertIn("missing_claude_logs", render_text(data))

    def test_cli_json(self):
        self.write(self.claude / "projects/p/s1.jsonl", [self.claude_row()])
        output = io.StringIO()
        env = {"CLAUDE_CONFIG_DIR": str(self.claude), "CODEX_HOME": str(self.codex)}
        with patch.dict(os.environ, env), contextlib.redirect_stdout(output):
            main(["--json", "--days", "3"])
        data = json.loads(output.getvalue())
        self.assertEqual((data["days"], data["total"]["current"]["responses"]), (3, 1))


if __name__ == "__main__":
    unittest.main()
