"""Exercise the actual staged and commit-range scanner with synthetic messages."""

import hashlib
import json
import os
import runpy
import secrets
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class SecretScanTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        home = self.root / ".git" / "home"
        self.env["HOME"] = str(home)
        self.policy = home / ".config/secret-scan/internal-domain.sha256"
        (self.root / "scripts").mkdir()
        for name in (".gitleaks.toml", ".gitleaks-approved", "scripts/privacy.toml"):
            (self.root / name).write_bytes((ROOT / name).read_bytes())
        self.git("init", "-q")
        self.git("add", ".")
        self.git("config", "user.name", "Example")
        self.git("config", "user.email", "someone@example.org")
        self.git("commit", "-qm", "test: initial commit")
        self.git("config", "user.email", "sample[bot]" + "@github.com")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.root, env=self.env, check=True)

    def scan(self, *args):
        return subprocess.run(
            [sys.executable, "-I", ROOT / "scripts/check-secrets.py", *args],
            cwd=self.root, env=self.env, capture_output=True, text=True,
        )

    def enable_local_policy(self):
        self.policy.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(b"example-internal.test").hexdigest()
        self.policy.write_text(f"# Synthetic policy\n\n{digest}\n")

    def stage(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n")
        self.git("add", name)

    def test_staged_policy_and_exact_approval(self):
        ip = "192.168." + "41.58"
        digest = hashlib.sha256(ip.encode()).hexdigest()
        self.stage(".gitleaks-approved", f"private-ip sample.txt {digest}")
        self.stage("sample.txt", "host_" + ip)
        (self.root / ".gitleaks.toml").write_text("not valid toml")
        (self.root / "scripts/privacy.toml").write_text("not valid toml")
        (self.root / ".gitleaks-approved").write_text("")
        self.assertEqual(self.scan().returncode, 0)
        self.stage("other.txt", ip)
        (self.root / ".gitleaks-approved").write_text(f"private-ip other.txt {digest}\n")
        result = self.scan()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("other.txt:1: private-ip", result.stderr)
        self.assertNotIn("sample.txt", result.stderr)

    def test_optional_local_policy(self):
        self.stage("hosts.txt", "machine.example-internal.test")
        self.assertEqual(self.scan().returncode, 0)
        self.policy.parent.mkdir(parents=True)
        self.policy.write_bytes(b"")
        self.assertEqual(self.scan().returncode, 0)
        self.policy.unlink()
        self.policy.mkdir()
        self.assertEqual(self.scan().returncode, 0)

    def test_invalid_policy_is_private_and_ignored_in_ci(self):
        self.enable_local_policy()
        invalid = "ABCDEF" * 10 + "ABCD"
        with self.policy.open("a") as policy:
            policy.write(invalid + "\n")
        self.stage("hosts.txt", "machine.example-internal.test")
        result = self.scan()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Invalid local domain policy", result.stderr)
        self.assertNotIn(invalid, result.stdout + result.stderr)
        self.git("commit", "-qm", "test: synthetic host")
        self.assertEqual(self.scan("HEAD^..HEAD").returncode, 0)

    def test_domains_only_on_added_lines_in_local_mode(self):
        self.enable_local_policy()
        suffix = "example-internal.test"
        self.stage("hosts file.txt", "old." + suffix)
        self.git("commit", "-qm", "test: existing hostname")
        self.stage("hosts file.txt", "old." + suffix + "\nnot-" + suffix + "\n" + suffix + ".org")
        self.assertEqual(self.scan().returncode, 0)
        self.git("commit", "-qm", "test: unrelated hostnames")
        self.stage("hosts file.txt", "old." + suffix + "\nhttps://a.B." + suffix.upper() +
                   ":443/\n++ " + suffix + ".")
        result = self.scan()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.splitlines(), [
            "hosts file.txt:2: internal-domain", "hosts file.txt:3: internal-domain",
        ])
        self.assertNotIn(suffix, (result.stdout + result.stderr).lower())
        self.git("commit", "-qm", "test: synthetic hostnames")
        self.assertEqual(self.scan("HEAD^..HEAD").returncode, 0)

    def test_private_data_in_otherwise_excluded_paths(self):
        for name in ("image.svg", "node_modules/sample.txt", "nested/gitleaks.toml"):
            self.stage(name, "\n".join([
                "internal.example-internal.test",
                "machine.example-internal.test",
                "host_192.168." + "42.19",
                "C:" + "\\Users" + "\\Sample\\file",
                "/uSer" + "s/Person/work",
                "/ho" + "me/Person/work",
                json.dumps(dict(role="user", content="Synthetic request", isSidechain=False)),
                json.dumps(dict(type="session_meta", payload=dict(id="sample", is_error=False))),
                "> Assistant: Synthetic false reply",
            ]))
        self.enable_local_policy()
        result = self.scan()
        self.assertNotEqual(result.returncode, 0)
        for rule, count in (("internal-domain", 6), ("private-ip", 3), ("home-path", 9),
                            ("session-transcript", 3), ("session-record", 3),
                            ("session-envelope", 3)):
            self.assertEqual(result.stderr.count(": " + rule + "\n"), count, rule)
        self.git("commit", "-qm", "test: synthetic paths")
        history = self.scan("HEAD^..HEAD")
        self.assertNotEqual(history.returncode, 0)
        self.assertNotIn("internal-domain", history.stderr)
        self.assertEqual(history.stderr.count(": private-ip"), 3)
        for rule in ("session-record", "session-transcript", "session-envelope"):
            self.assertEqual(history.stderr.count(": " + rule), 3, rule)

    def test_session_metadata_is_independent_of_order_and_wrapping(self):
        examples = [
            dict(parentUuid=None, isSidechain=False, type="progress", sessionId="example"),
            dict(payload=dict(client_authored=False), type="session_meta"),
            [dict(session_id="sample")],
            dict(sessionId="example"),
            dict(parentUuid=None),
            dict(content="Synthetic false result", role="tool"),
            dict(session_meta=dict(is_error=False)),
        ]
        for index, record in enumerate(examples):
            self.stage(f"{index}.jsonl", json.dumps(record))
        self.stage("meta.json", json.dumps([examples[1]], indent=2))
        staged = self.scan()
        self.git("commit", "-qm", "test: synthetic metadata")
        for result in (staged, self.scan("HEAD^..HEAD")):
            self.assertNotEqual(result.returncode, 0)
            for index in range(len(examples)):
                self.assertIn(f"{index}.jsonl:JSON: session-object", result.stderr)
            self.assertIn("meta.json:JSON: session-object", result.stderr)

    def both_scans(self):
        staged = self.scan()
        self.git("commit", "-qm", "test: synthetic fixtures")
        return staged, self.scan("HEAD^..HEAD")

    def test_false_flags_do_not_hide_conversation_text(self):
        marker = "Synthetic private text"
        records = [
            dict(type="user", isSidechain=False, message=dict(role="user", content=marker)),
            dict(type="response_item", payload=dict(type="message", role="assistant",
                 client_authored=False, content=[dict(type="output_text", text=marker)])),
            dict(type="user", message=dict(role="user", content=[
                dict(type="tool_result", is_error=False, content=marker)])),
        ]
        self.stage("pi.jsonl", json.dumps(dict(type="message", message=dict(
            role="toolResult", is_error=False, content=[dict(type="text", text=marker)]))))
        self.stage("flags.jsonl", "\n".join(map(json.dumps, records)))
        for result in self.both_scans():
            self.assertNotEqual(result.returncode, 0)
            for line in range(1, 4):
                self.assertIn(f"flags.jsonl:{line}: session-record", result.stderr)
            self.assertIn("pi.jsonl:JSON: session-object", result.stderr)
            self.assertNotIn(marker, result.stdout + result.stderr)

    def test_session_fields_and_values_ignore_case_and_order(self):
        examples = [
            dict(parentUuid=None, isSidechain=False, sessionId="sample", type="progress"),
            dict(session_id="sample", content="sample"),
            dict(payload=dict(cwd="/work"), type="SESSION_META"),
            dict(type="session_meta", payload=dict(id="sample")),
            dict(ROLE="HuMaN", text="sample"),
            dict(TYPE="Agent_Message", message="sample"),
            dict(SESSIONID="sample"),
            dict(SESSION_ID="sample"),
            dict(SESSION_META=True),
        ]
        for index, record in enumerate(examples):
            self.stage(f"{index}.json", json.dumps(record, indent=2))
        self.stage("events.jsonl", "\n".join(map(json.dumps, examples[:4])))
        for result in self.both_scans():
            self.assertNotEqual(result.returncode, 0)
            for index in range(len(examples)):
                self.assertIn(f"{index}.json:JSON: session-object", result.stderr)
            for line in range(1, 5):
                self.assertIn(f"events.jsonl:{line}: session-envelope", result.stderr)

    def test_quoted_unfinished_and_multiline_conversation(self):
        self.stage("dialog.txt", '\n'.join([
            'User: "Can you fix this?"', "User: Yesterday I deployed to prod,",
            "User:", "Synthetic question", "Assistant: 'Synthetic answer'",
        ]))
        for result in self.both_scans():
            self.assertNotEqual(result.returncode, 0)
            for line in (1, 2, 3, 5):
                self.assertIn(f"dialog.txt:{line}: session-transcript", result.stderr)
            self.assertNotIn("deployed", result.stdout + result.stderr)

    def test_address_punctuation_and_local_mounts(self):
        self.stage("hosts.txt", "\n".join([
            "Server 192.168." + "1.10.", "10." + "0.0.1..10." + "0.0.9",
            "file:///" + "Users/Sample", "//" + "Users/Sample",
            "/mnt/c/" + "Users/Sample",
        ]))
        for result in self.both_scans():
            self.assertNotEqual(result.returncode, 0)
            for line in (1, 2):
                self.assertIn(f"hosts.txt:{line}: private-ip", result.stderr)
            for line in (3, 4, 5):
                self.assertIn(f"hosts.txt:{line}: home-path", result.stderr)

    def test_non_sensitive_examples(self):
        self.stage("examples.txt", "\n".join([
            "https://example.org/" + "home/profile", "/ho" + "me/.", "/ho" + "me/..",
            "1.3.6.1.4." + "10." + "12.34.56.7", "1.10." + "12.34.56", "1.2.3.4",
            "user: x,", 'User: "value",', "user: root", "user: 1000:1000", "user: {",
        ]))
        self.assertEqual(self.scan().returncode, 0)

    def test_wrapped_and_multiline_messages(self):
        record = dict(content="Synthetic request", extra=True, role="user")
        lines = [prefix + json.dumps(record) for prefix in
                 ('"messages": [', "data: ", "const x = ", "> ")]
        lines[0] += "]"
        lines.extend(["**User:** Synthetic request", "> User: Synthetic request",
                      "- User: Synthetic request", "Assistant\uff1aSynthetic reply"])
        self.stage("examples.log", "\n".join(lines))
        self.stage("pretty.json", json.dumps({"messages": [record]}, indent=2))
        self.git("commit", "-qm", "test: wrapped messages")
        result = self.scan("HEAD^..HEAD")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr.count(": session-record"), 4)
        self.assertEqual(result.stderr.count(": session-transcript"), 4)
        self.assertIn("pretty.json:JSON: session-object", result.stderr)

    def test_ignore_file_rejected_even_when_empty(self):
        self.stage(".gitleaksignore", "")
        self.assertIn(".gitleaksignore", self.scan().stderr)
        self.git("commit", "-qm", "test: ignore file")
        self.assertIn(".gitleaksignore", self.scan("HEAD^..HEAD").stderr)

    def test_untracked_ignore_cannot_suppress_a_secret(self):
        token = "gh" + "p_" + secrets.token_hex(18)
        self.stage("probe.txt", token)
        (self.root / ".gitleaksignore").write_text(":probe.txt:github-pat:1\n")
        result = self.scan()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("github-pat", result.stderr)
        self.assertNotIn(token, result.stderr + result.stdout)

    def test_empty_scanner_reports(self):
        for report in ("", "null"):
            tool = self.root / "gitleaks"
            tool.write_text(f"#!/bin/sh\necho '{report}'\n")
            tool.chmod(0o755)
            self.env["PATH"] = str(self.root) + os.pathsep + os.environ["PATH"]
            self.assertEqual(self.scan().returncode, 0)

    def test_missing_tool_and_empty_range(self):
        self.env["PATH"] = ""
        self.assertIn("Install Gitleaks", self.scan().stderr)
        self.assertEqual(self.scan("").returncode, 0)
        self.env["PATH"] = os.environ["PATH"]
        self.assertEqual(self.scan("HEAD..HEAD").returncode, 0)

    def test_approved_personal_email_is_quiet_in_both_modes(self):
        # Exercise the real Git identities without publishing the approved address.
        email = "approved@example.org"
        self.git("config", "user.email", email)
        self.git("commit", "-qm", "test: approved identity", "--allow-empty")
        digest = hashlib.sha256(email.encode()).hexdigest()
        check = runpy.run_path(str(ROOT / "scripts/check-secrets.py"))["check_email"]
        with patch.dict(check.__globals__, APPROVED_EMAIL_SHA256=digest), \
                patch.dict(os.environ, GIT_DIR=str(self.root / ".git")), \
                patch("builtins.print") as output:
            check(None)
            check("HEAD^..HEAD")
            output.assert_not_called()

    def test_external_email_only_blocks_local_commits(self):
        self.git("config", "user.email", "someone@example.org")
        local = self.scan()
        self.assertNotEqual(local.returncode, 0)
        self.assertIn("user.email", local.stderr)
        self.git("commit", "-qm", "test: outside contribution", "--allow-empty")
        ci = self.scan("HEAD^..HEAD")
        self.assertEqual(ci.returncode, 0)
        self.assertEqual(ci.stdout.count("::warning::"), 1)
        self.assertNotIn("someone", ci.stdout + ci.stderr)

    def test_jsonl_session_records(self):
        self.git("config", "user.email", "sample[bot]" + "@github.com")
        sample = "Synthetic message"
        records = [
            dict(sessionId="example", type="user", message=dict(role="user", content=sample)),
            dict(type="response_item", payload=dict(
                type="message", role="assistant",
                content=[dict(type="output_text", text=sample)],
            )),
            dict(type="session_meta", payload=dict(id="example", cwd="/work")),
        ]
        (self.root / "sample.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records)
        )
        self.git("add", "sample.jsonl")
        staged = self.scan()
        self.git("commit", "-qm", "test: synthetic session")
        ci = self.scan("HEAD^..HEAD")
        for result in (staged, ci):
            self.assertNotEqual(result.returncode, 0)
            for line in (1, 2, 3):
                self.assertIn(f"sample.jsonl:{line}:", result.stderr)
            self.assertNotIn(sample, result.stdout + result.stderr)

    def test_session_fragments_still_block_with_external_email(self):
        self.git("config", "user.email", "sample[bot]" + "@github.com")
        sample = "Synthetic conversation text"
        records = [
            json.dumps({"role": "user", "content": sample}),
            json.dumps({"type": "assistant", "message": {"content": sample}}),
            json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "message": sample}}),
            json.dumps([{"content": sample, "role": "user"}]),
            "Assistant: " + sample,
        ]
        (self.root / "notes.txt").write_text("\n".join(records) + "\n")
        self.git("add", "notes.txt")
        staged = self.scan()
        self.git("config", "user.email", "someone@example.org")
        self.git("commit", "-qm", "test: synthetic messages")
        self.git("rm", "-q", "notes.txt")
        self.git("commit", "-qm", "test: remove messages")
        ci = self.scan("HEAD~2..HEAD")
        self.assertIn("::warning::", ci.stdout)
        for result in (staged, ci):
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stderr.count("session-record"), 4)
            self.assertIn("session-transcript", result.stderr)
            self.assertNotIn(sample, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
