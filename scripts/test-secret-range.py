"""Run the CI range selector against synthetic commit graphs."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class RangeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        scripts = self.root / "scripts"
        scripts.mkdir()
        self.script = scripts / "secret-range.sh"
        self.script.write_bytes(Path(__file__).with_name(self.script.name).read_bytes())
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.git("init", "-q")
        self.git("config", "user.name", "Example")
        self.git("config", "user.email", "sample@example.org")
        self.base, self.first, self.tip = [self.commit() for _ in range(3)]
        self.git("update-ref", "refs/remotes/origin/main", self.base)

    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self.root, env=self.env, text=True,
        ).strip()

    def commit(self):
        self.git("commit", "-qm", "test: synthetic change", "--allow-empty")
        return self.git("rev-parse", "HEAD")

    def commits(self, base, ref="refs/heads/topic", event="push", tip=None):
        env = dict(self.env, BASE=base, TIP=tip or self.tip, DEFAULT_BRANCH="main",
                   GITHUB_EVENT_NAME=event, GITHUB_REF=ref)
        selected = subprocess.check_output(
            ["sh", self.script, self.base], env=env, text=True,
        ).strip()
        return self.git("rev-list", selected).splitlines() if selected else []

    def test_second_push_and_edited_pr(self):
        self.assertEqual(self.commits(self.first), [self.tip, self.first])
        self.assertEqual(self.commits(self.first, event="pull_request"), [self.tip])
        self.assertEqual(self.commits(self.first, "refs/heads/main"), [self.tip])

    def test_missing_before_and_empty_ranges(self):
        self.assertEqual(self.commits("f" * 40, "refs/heads/main"), [self.tip, self.first])
        self.assertEqual(self.commits(self.first, tip=self.base), [])
        self.assertEqual(self.commits(self.first, "refs/tags/example"), [])


if __name__ == "__main__":
    unittest.main()
