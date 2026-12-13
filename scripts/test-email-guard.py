"""Synthetic local policy tests. No remote access or real account required."""
import hashlib
import io
import os
import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
spec = importlib.util.spec_from_file_location("guard", Path(__file__).with_name("email-guard.py"))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class GuardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        config = patch.object(guard, "CONFIG", self.root)
        config.start()
        self.addCleanup(config.stop)
        self.address = "synthetic-sample" + "@gmail.com"
        self.digest = hashlib.sha256(self.address.encode()).hexdigest()
        approved = patch.dict(guard.scanner, APPROVED_EMAIL_SHA256=self.digest)
        approved.start()
        self.addCleanup(approved.stop)
        self.ident = f"Example <{self.address}> 123 +0000"

    def test_effective(self):
        with patch.object(guard, "git", return_value=self.ident) as git:
            guard.Policy().effective()
            self.assertEqual(git.call_count, 2)
        for bad in [self.ident.replace(self.address, "other" + "@gmail.com"),
                    self.ident.replace(self.address, "bot" + "@users.noreply.github.com")]:
            for pair in [(bad, self.ident), (self.ident, bad)]:
                with patch.object(guard, "git", side_effect=pair), self.assertRaises(SystemExit):
                    guard.Policy().effective()
        (self.root / "denied-email.sha256").write_text(self.digest)
        with self.assertRaisesRegex(SystemExit, "unapproved-email"):
            guard.Policy().identity("author", self.ident)

    def test_words(self):
        (self.root / "deny-words").write_text("Blue [bird]\n")
        policy = guard.Policy()
        text = "preBLUE [bird]post"
        policy.message("blue b")
        with self.assertRaisesRegex(SystemExit, "^COMMIT_EDITMSG:2:private-word$"):
            policy.message("subject\n" + text)
        with self.assertRaisesRegex(SystemExit, "^author:1:private-word$"):
            policy.identity("author", self.ident.replace("Example", text))

    def test_whole_words(self):
        (self.root / "deny-words-whole").write_text("qzx\nred.dot\n")
        policy = guard.Policy()
        policy.message("aqzx qzx1 qzx_more redXdot")
        for text in ("(QzX)", "pre-qzx", "RED.dot!"):
            with self.assertRaisesRegex(SystemExit, "^COMMIT_EDITMSG:1:private-word-whole$"):
                policy.message(text)

    def test_diff(self):
        def git(*args):
            subprocess.run(["git", *args], cwd=self.root, check=True)
        git("init", "-q")
        (self.root / "deny-words").write_text("sample-phrase")
        (self.root / "internal-domain.sha256").write_text(hashlib.sha256(b"example.test").hexdigest())
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        for path, data, expected in [
            ("app.example.test", "ok", r"\[path\]:1:internal-domain"),
            ("note", "ok\n+++ SAMPLE-PHRASE", "note:2:private-word"),
            ("note", "app.example.test", "note:1:internal-domain"),
        ]:
            (self.root / path).write_text(data)
            git("add", path)
            with self.assertRaisesRegex(SystemExit, expected):
                guard.Policy().additions(["diff", "--cached"])
            git("rm", "-q", "--cached", path)

    def test_only_added_lines(self):
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        def git(*args):
            return subprocess.check_output(["git", *args]).decode().strip()
        git("init", "-q")
        Path("deny-words").write_text("sample-phrase")
        Path("deny-words-whole").write_text("qzx")
        note = Path("sample-phrase.txt")
        note.write_text("sample-phrase\nqzx\nold\n")
        git("add", str(note))
        base = git("write-tree")
        note.write_text("sample-phrase\nclean\n")
        git("add", str(note))
        note.write_text("qzx\n")
        policy = guard.Policy()
        policy.additions(["diff", "--cached", base])
        tree = git("write-tree")
        policy.additions(["diff-tree", "-r", base, tree])
        git("add", str(note))
        with self.assertRaisesRegex(SystemExit, "private-word-whole"):
            policy.additions(["diff", "--cached", tree])
        with self.assertRaisesRegex(SystemExit, "private-word-whole"):
            policy.additions(["diff-tree", "-r", tree, git("write-tree")])

    def test_timezone_is_advisory(self):
        guard.suggest_utc.cache_clear()
        self.addCleanup(guard.suggest_utc.cache_clear)
        other = self.ident.replace("+0000", "-0500")
        with patch("sys.stderr", new_callable=io.StringIO) as output, \
                patch.object(guard.Policy, "additions"):
            with patch.object(guard, "git", return_value=self.ident):
                guard.Policy().effective()
            self.assertEqual(output.getvalue(), "")
            for a, c in [(other, self.ident), (self.ident, other)]:
                raw = f"author {a}\ncommitter {c}\n\nmessage"
                with patch.object(guard, "git", return_value=raw):
                    guard.Policy().commit("abc")
            with patch.object(guard, "git", return_value=other):
                guard.Policy().effective()
            self.assertEqual(output.getvalue(), "Optional: set TZ=UTC for future commits.\n")

    def test_push(self):
        zero = "0" * 40
        with patch.object(guard, "Policy") as policy, patch.object(guard, "check_range") as check:
            guard.pre_push("origin", [f"(delete) {zero} refs/heads/topic abc"])
            policy.assert_not_called()
            with patch.object(guard, "trusted_base", return_value="base"):
                guard.pre_push("origin", [f"local {'a'*40} refs/heads/topic {zero}",
                                          f"local {'b'*40} refs/heads/next old"])
            self.assertEqual([c.args[1:] for c in check.call_args_list],
                             [("a"*40, "base", "origin", zero), ("b"*40, "base", "origin", "old")])

    def test_trailers(self):
        bad = "blocked@example.invalid"
        (self.root / "denied-email.sha256").write_text(hashlib.sha256(bad.encode()).hexdigest())
        policy = guard.Policy()
        for key in ("Co-Authored-By", "Signed-off-by"):
            for email in (self.address, "noreply" + "@anthropic.com", "noreply" + "@github.com",
                          "dependabot[bot]" + "@users.noreply.github.com", "x" + bad):
                policy.message(f"{key}: Example <{email}>")
            with self.assertRaisesRegex(SystemExit, "^COMMIT_EDITMSG:2:denied-email$"):
                policy.message(f"subject\n{key.lower()}: Example <{bad.upper()}>")

    def test_binary_and_deleted_paths(self):
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        def git(*args):
            return subprocess.check_output(["git", *args]).decode().strip()
        git("init", "-q")
        Path("deny-words").write_text("sample-phrase")
        Path("internal-domain.sha256").write_text(hashlib.sha256(b"example.test").hexdigest())
        Path("app.example.test").write_text("ok")
        git("add", "app.example.test")
        base = git("write-tree")
        git("rm", "-q", "--cached", "app.example.test")
        for content in (b"sample-phrase\n\xff", b"sample-phrase\n\0"):
            Path("binary").write_bytes(content)
            git("add", "binary")
            guard.Policy().additions(["diff", "--cached", base])

    def test_publish(self):
        with patch.object(guard, "git", side_effect=["", "refs/heads/topic", "tip"] * 2), \
                patch.object(guard, "local_staging", return_value="private"), \
                patch.object(guard, "trusted_base", return_value="base"), \
                patch.object(guard, "remote_tip", side_effect=["other", "tip"]), \
                patch.object(guard, "Policy"), patch.object(guard, "check_range") as check, \
                patch("builtins.print") as output:
            with self.assertRaisesRegex(SystemExit, "tip-mismatch"):
                guard.publish()
            check.assert_not_called()
            output.assert_not_called()
            guard.publish()
            check.assert_called_once()
            output.assert_called_once_with("git push origin tip:refs/heads/topic")


class GitCLI(unittest.TestCase):
    """Only local disposable repos. Feed the pre-push protocol without a push."""
    bad = "blocked@example.invalid"
    word = "synthetic-needle"
    good = "synthetic-sample" + "@gmail.com"
    zero = "0" * 40

    def cmd(self, *args, data="", error=None, cwd=None, **env):
        result = subprocess.run(args, input=data, text=True, capture_output=True,
                                cwd=cwd or self.repo, env={**self.env, **env})
        if error:
            output = (result.stdout + result.stderr).lower()
            for sample in (self.bad, self.word, "example.test"):
                if sample in output:
                    self.fail("sensitive fixture echoed")
            if not result.returncode or error.lower() not in output:
                self.fail(f"expected rejection by {error}, got status {result.returncode}")
            if error == "expected-bare-repository" and (
                    result.stdout or result.stderr.strip() != "staging:1:expected-bare-repository"):
                self.fail("unexpected diagnostic from bare repository probe")
        elif result.returncode:
            self.fail(f"{Path(args[0]).name} {args[1]} exited {result.returncode}")
        return result.stdout.strip()

    def git(self, *args, **kwargs):
        return self.cmd("git", *args, **kwargs)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self.env = dict(PATH=os.environ["PATH"], HOME=str(self.home), TZ="UTC",
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0")
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Example")
        self.git("config", "user.email", self.good)
        config = self.home / ".config/secret-scan"
        config.mkdir(parents=True)
        (config / "deny-words").write_text(self.word)
        for name, value in [("denied-email", self.bad), ("internal-domain", "example.test")]:
            (config / (name + ".sha256")).write_text(hashlib.sha256(value.encode()).hexdigest())
        scripts = self.repo / "scripts"
        scripts.mkdir()
        source = Path(__file__).resolve().parent
        for filename in ("email-guard.py", "publish.sh"):
            shutil.copy(source / filename, scripts)
        # Substitute the approved digest only in this disposable fixture.
        scanner = (source / "check-secrets.py").read_text().replace(
            guard.scanner["APPROVED_EMAIL_SHA256"], hashlib.sha256(self.good.encode()).hexdigest())
        (scripts / "check-secrets.py").write_text(scanner)
        for name in (".gitleaks.toml", ".gitleaks-approved", "scripts/privacy.toml"):
            shutil.copy(source.parent / name, self.repo / name)
        (self.repo / "legacy").write_text("old")
        self.git("add", ".")
        self.git("commit", "-qm", "legacy", GIT_AUTHOR_EMAIL="colleague@example.invalid")
        self.base = self.git("rev-parse", "HEAD")
        self.origin = self.home / "origin"
        self.git("clone", "-q", "--bare", ".", self.origin)
        self.git("remote", "add", "origin", self.origin)
        self.git("fetch", "-q", "origin")
        self.git("remote", "set-head", "origin", "-a")
        self.staging = self.home / "staging"
        for name in ("staging", "public"):
            directory = self.home / name
            self.git("init", "-q", "--bare", directory)
            directory.chmod(0o700)
            self.git("remote", "add", name, directory)
        for hook, action in [("pre-commit", "staged"), ("commit-msg", 'message "$1"'),
                             ("pre-push", 'push "$1"')]:
            path = self.repo / ".git/hooks" / hook
            path.write_text("#!/bin/sh\nexec python3 -I scripts/email-guard.py " + action + "\n")
            path.chmod(0o700)

    def update(self, tip, error=None, remote="origin", old=None):
        row = f"HEAD {tip} refs/heads/topic {old or self.zero}\n"
        self.cmd(".git/hooks/pre-push", remote, str(self.home / remote), data=row, error=error)

    def test_commit_overrides(self):
        commit = ["commit", "--allow-empty", "-qm", "clean"]
        for key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
            self.git(*commit, error="unapproved-email", **{key: self.bad})
        self.git("-c", "user.email=" + self.bad, *commit, error="unapproved-email")
        self.git(*commit, "--author", f"Example <{self.bad}>", error="unapproved-email")
        self.git(*commit, "-m", f"Signed-off-by: Example <{self.bad}>", error="denied-email")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.git(*commit, "-m", "Co-Authored-By: Bot <noreply" + "@anthropic.com>")

    def test_rewritten_history(self):
        (self.repo / "new").write_text("clean\n")
        self.git("add", "new")
        bad = self.git("commit-tree", self.git("write-tree"), "-p", self.base,
                       "-m", "sample", GIT_AUTHOR_EMAIL=self.bad)
        self.update(bad, "unapproved-email")
        mail = self.git("format-patch", "-1", "--stdout", bad)
        self.git("restore", "--staged", "--worktree", "new")
        self.git("am", "-q", data=mail + "\n")
        self.update(self.git("rev-parse", "HEAD"), "unapproved-email")
        self.git("branch", "topic")
        self.git("switch", "-qc", "other", self.base)
        self.git("commit", "--allow-empty", "-qm", "divergent")
        other = self.git("rev-parse", "HEAD")
        self.git("rebase", "-q", "other", "topic")
        rewritten = self.git("rev-parse", "HEAD")
        self.update(rewritten, "unapproved-email", old=bad)
        self.git("replace", rewritten, other)
        self.update(rewritten, "unapproved-email")
        self.assertEqual(os.environ["GIT_NO_REPLACE_OBJECTS"], "1")

    def test_range_and_tip(self):
        self.git("commit", "--allow-empty", "-qm", "clean")
        tip = self.git("rev-parse", "HEAD")
        for path in (".gitleaks.toml", "scripts/privacy.toml", ".gitleaks-approved"):
            (self.repo / path).unlink()
        bad = self.git("commit-tree", "HEAD^{tree}", "-p", tip, "-m", self.word)
        descendant = self.git("commit-tree", "HEAD^{tree}", "-p", bad, "-m", "clean")
        for dest in ("staging", "public", "origin"):
            self.update(tip, remote=dest)
            self.update(descendant, "private-word", dest, bad if dest == "origin" else None)
        self.git("update-ref", "refs/remotes/origin/main", tip)
        self.update(tip, "stale-baseline")
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.update(tip, "missing-baseline")

    def test_remote_default(self):
        self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        self.update(self.base, "git remote set-head origin -a")
        self.git("branch", "develop", cwd=self.origin)
        self.git("symbolic-ref", "HEAD", "refs/heads/develop", cwd=self.origin)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.update(self.base, "stale-baseline")
        self.git("fetch", "-q", "origin")
        self.git("remote", "set-head", "origin", "-a")
        self.update(self.base)

    def test_other_people_and_mixed_roles(self):
        colleague = "colleague@example.invalid"
        external = self.git("commit-tree", "HEAD^{tree}", "-p", self.base, "-m", "clean",
                            GIT_AUTHOR_EMAIL=colleague, GIT_COMMITTER_EMAIL="robot@example.invalid")
        self.update(external)
        for a, c in ((self.bad, colleague), (colleague, self.bad)):
            mixed = self.git("commit-tree", "HEAD^{tree}", "-p", external, "-m", "clean",
                             GIT_AUTHOR_EMAIL=a, GIT_COMMITTER_EMAIL=c)
            self.update(mixed, "unapproved-email")
        tainted = self.git("commit-tree", "HEAD^{tree}", "-p", self.base, "-m", self.word,
                           GIT_AUTHOR_EMAIL=colleague, GIT_COMMITTER_EMAIL=colleague)
        self.update(tainted, "private-word")

    def test_destination_tracking_only(self):
        bad = self.git("commit-tree", "HEAD^{tree}", "-p", self.base, "-m", "history",
                       GIT_AUTHOR_EMAIL=self.bad)
        self.git("update-ref", "refs/remotes/origin/other", bad)
        self.update(bad)
        self.update(bad, "unapproved-email", remote="staging")
        self.update(bad, "unapproved-email", remote="public")
        self.update(bad, old=bad)
    def test_empty_destination_content_union(self):
        self.git("commit", "--allow-empty", "-qm", "clean")
        tip = self.git("rev-parse", "HEAD")
        previous = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, previous)
        actual, union, scans = guard.ranges(tip, self.base, "public", self.zero)
        self.assertEqual(actual, {tip, self.base})
        self.assertEqual(union, actual)
        self.assertEqual(scans, [(tip,)])

    def test_tags(self):
        for name, message, error, env in [
            ("bad", "clean", "unapproved-email", dict(GIT_COMMITTER_EMAIL=self.bad)),
            ("word", self.word, "private-word", {}),
            ("domain", "app.example.test", "internal-domain", {}),
            ("clean", "clean", None, {}),
        ]:
            self.git("tag", "-a", name, "-m", message, **env)
            self.git("tag", "-a", "outer-" + name, "-m", "outer", name)
            self.update(self.git("rev-parse", "outer-" + name), error)

    def reject_staging(self, directory):
        directory.chmod(0o700)
        self.git("remote", "set-url", "staging", directory)
        self.cmd(str(self.repo / "scripts/publish.sh"), error="expected-bare-repository")

    def test_publish_probe_failure(self):
        # A real bare repository whose local config cannot be parsed by rev-parse.
        (self.staging / "config").write_text("[invalid\n")
        self.reject_staging(self.staging)

    def test_publish_non_repository(self):
        empty = self.home / "empty"
        empty.mkdir()
        self.reject_staging(empty)

    def test_publish_non_bare(self):
        # --git-dir must see a valid repository with core.bare=false.
        directory = self.repo / ".git"
        self.assertEqual(self.git("--git-dir", directory, "rev-parse", "--is-bare-repository"), "false")
        self.reject_staging(directory)

    def test_publish_cli(self):
        script = self.repo / "scripts/publish.sh"
        self.git("fetch", "-q", str(self.repo), "main:refs/heads/main", cwd=self.staging)
        self.assertIn(self.base, self.cmd(str(script), cwd=self.home))
        self.staging.chmod(0o755)
        self.cmd(str(script), error="expected-private-directory")
        self.origin.chmod(0o700)
        self.git("remote", "set-url", "staging", self.origin)
        self.cmd(str(script), error="same-as-origin")
        self.repo.chmod(0o700)
        self.git("remote", "set-url", "staging", self.repo)
        self.cmd(str(script), error="expected-bare-repository")
        self.git("remote", "set-url", "staging", self.home / "absent")
        self.cmd(str(script), error="scan-failed")
        (self.repo / "dirty").touch()
        self.cmd(str(script), error="dirty")


if __name__ == "__main__":
    unittest.main()
