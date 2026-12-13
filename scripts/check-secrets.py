"""Check the index before commit, or every commit in a CI revision range."""

import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"


def git(*args):
    return subprocess.check_output(["git", *args], text=True, stderr=subprocess.DEVNULL)


# Match the approved personal address without publishing it in the policy.
APPROVED_EMAIL_SHA256 = "a7ff502f68b28c6e93503cae0b53053ef4f7c09741b3f4fd078bfef9e7e558a2"


GITHUB_PRIVATE_LABEL = "no" + "reply"


def github_private_email(email):
    local, _, domain = email.lower().rpartition("@")
    if not local or "@" in local or any(c.isspace() for c in local):
        return False
    return domain == "users." + GITHUB_PRIVATE_LABEL + ".github.com" or (
        domain == "github.com" and (local == GITHUB_PRIVATE_LABEL or local.endswith("[bot]"))
    )


def approved_email(email):
    digest = hashlib.sha256(email.lower().encode()).hexdigest()
    return github_private_email(email) or digest == APPROVED_EMAIL_SHA256


def check_email(revisions):
    if not revisions:
        email = git("config", "--default", "", "--get", "user.email").strip()
        if not approved_email(email):
            sys.exit("Local user.email is not approved. Configure a GitHub private email address.")
        return

    # External contributors can choose their own identity. Warn once per range.
    for row in git("log", "--format=%ae%x00%ce", revisions).splitlines():
        if not all(approved_email(email) for email in row.split("\0")):
            print("::warning::A commit uses a personal email. Consider GitHub private email.")
            break


def rev_args(revisions):
    return revisions if isinstance(revisions, tuple) else (revisions,)


def policy(path, revisions):
    if revisions:
        tip = rev_args(revisions)[0].rsplit("..", 1)[-1] or "HEAD"
        tip = git("rev-parse", "--verify", "--end-of-options", tip + "^{commit}").strip()
    else:
        tip = ""
    return subprocess.check_output(["git", "show", tip + ":" + path], stderr=subprocess.DEVNULL)


def changes(revisions):
    args = (["log", "--format=", "--full-history", "--diff-merges=first-parent", *rev_args(revisions)]
            if revisions else ["diff", "--cached"])
    raw = subprocess.check_output(
        ["git", *args, "--raw", "--no-abbrev", "--no-renames", "--diff-filter=ACMT", "-z"],
        stderr=subprocess.DEVNULL,
    )
    fields = iter(raw.split(b"\0")[:-1])
    for header, name in zip(fields, fields):
        yield header.split()[3], os.fsdecode(name)


def messages(value):
    if isinstance(value, list):
        for child in value:
            yield from messages(child)
    elif isinstance(value, dict):
        fields = {k.lower(): v for k, v in value.items()}
        role = fields.get("role")
        kind = fields.get("type")
        role = role.lower() if isinstance(role, str) else ""
        kind = kind.lower() if isinstance(kind, str) else ""
        envelope = (fields.keys() & {"sessionid", "session_id", "parentuuid", "session_meta"}
                    or kind == "session_meta")
        message = (role in ("user", "assistant", "human")
                   or kind in ("user", "assistant", "user_message", "agent_message"))
        if (envelope or {"role", "content"} <= fields.keys()
                or (message and fields.keys() & {"message", "content", "text"})):
            yield json.dumps(value, sort_keys=True, separators=(",", ":"))
            return
        for child in value.values():
            yield from messages(child)


SESSION_FIELD = re.compile(rb'"(?:role|type|session_meta|session_?id|parentuuid)"', re.I)


def structured_hits(revisions):
    # Inspect Git objects, including files whose suffix is unrelated to JSON.
    # Gitleaks handles individual lines. Decode multiline objects independently
    # of key order, including JSON embedded in a log or a code example.
    decoder = json.JSONDecoder()
    with subprocess.Popen(["git", "cat-file", "--batch"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as cat:
        for oid, path in changes(revisions):
            if Path(path).name.lower() == ".gitleaksignore":
                sys.exit("Remove .gitleaksignore. Only reviewed fingerprints are supported.")
            cat.stdin.write(oid + b"\n")
            cat.stdin.flush()
            _, kind, size = cat.stdout.readline().split()
            if kind != b"blob":
                sys.exit("Cannot inspect a non-file change.")
            if int(size) > 32 * 1024 * 1024:
                sys.exit("File too large for structured scanning (32 MiB limit).")
            data = cat.stdout.read(int(size) + 1)
            if b"\0" in data or b"{" not in data:
                continue
            if not SESSION_FIELD.search(data) and b"\\u" not in data:
                continue
            text = data.decode("utf-8", errors="replace")
            end = 0
            for start in re.finditer(r'\{[ \t\r\n]*"', text):
                if start.start() < end:
                    continue
                try:
                    obj, end = decoder.raw_decode(text, start.start())
                except json.JSONDecodeError:
                    continue
                for message in messages(obj):
                    yield path, "session-object", message, "JSON"
        cat.stdin.close()
        if cat.wait():
            sys.exit("Could not inspect Git objects.")


def speaker_field(value):
    # Only exempt complete field initializers and known YAML user forms.
    return re.fullmatch(
        r'(?:user|User|assistant|Assistant|human|Human):\s*'
        r'(?:\{|(?:[\w.]+|"(?:[^"\\]|\\.)*"),)'
        r'|user:\s*(?:root|\d+:\d+)',
        value.strip(),
    )


def gitleaks(directory, revisions, config):
    # Gitleaks also looks for .gitleaksignore under its source directory.
    # Use an empty work tree with the original repository and index.
    env = dict(os.environ, GIT_DIR=git("rev-parse", "--absolute-git-dir").strip(),
               GIT_WORK_TREE=directory,
               GIT_INDEX_FILE=str(Path(git("rev-parse", "--git-path", "index").strip()).absolute()))
    Path(directory, "rules.toml").write_bytes(policy(config, revisions))
    args = [
        "gitleaks", "git", "--config", "rules.toml", "--ignore-gitleaks-allow",
        "--gitleaks-ignore-path=" + os.devnull, "--no-banner", "--log-level", "error",
        "--report-format", "json", "--report-path", "-", "--exit-code", "0",
    ]
    if revisions:
        args.append("--log-opts=--full-history --no-renames --diff-merges=first-parent "
                    + " ".join(rev_args(revisions)))
    else:
        args.append("--staged")
    result = subprocess.run(args, capture_output=True, cwd=directory, env=env)
    if result.returncode or result.stderr:
        sys.exit("Gitleaks scan failed. Check the configuration and install Gitleaks 8.30.1.")
    for hit in json.loads(result.stdout.strip() or b"[]") or []:
        if hit["RuleID"] == "session-transcript" and speaker_field(hit["Secret"]):
            continue
        yield hit["File"], hit["RuleID"], hit["Secret"], hit["StartLine"]


def findings(revisions):
    yield from structured_hits(revisions)
    with tempfile.TemporaryDirectory() as directory:
        for config in (".gitleaks.toml", "scripts/privacy.toml"):
            yield from gitleaks(directory, revisions, config)


HOSTNAME = re.compile(rb"(?<![a-z0-9_-])[a-z0-9_-]+(?:\.[a-z0-9_-]+)+", re.I)
HUNK = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def local_domain_policy():
    path = Path.home() / ".config/secret-scan/internal-domain.sha256"
    try:
        lines = path.read_bytes().splitlines()
    except OSError:
        return set()
    digests = set()
    for line in lines:
        if not line or line.startswith(b"#"):
            continue
        if not re.fullmatch(rb"[0-9a-f]{64}", line):
            sys.exit("Invalid local domain policy. Expected one lowercase SHA-256 per line.")
        digests.add(line.decode("ascii"))
    return digests


def internal_host(line, digests):
    for match in HOSTNAME.finditer(line):
        suffix = b".".join(match.group().lower().rsplit(b".", 2)[-2:])
        if hashlib.sha256(suffix).hexdigest() in digests:
            return True
    return False


def domain_hits():
    digests = local_domain_policy()
    if not digests:
        return
    # Zero context makes the new-side hunk count the number of added lines.
    # Consume those lines before looking for headers, even for added "+++" text.
    with subprocess.Popen(
        ["git", "diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
         "-p", "--unified=0", "--inter-hunk-context=0", "--dst-prefix=b/", "--"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as diff:
        remaining = 0
        path = None
        for line in diff.stdout:
            if remaining and line.startswith(b"+"):
                if internal_host(line[1:], digests):
                    yield path, number
                number += 1
                remaining -= 1
            elif line.startswith(b"+++ "):
                name = line[4:].rstrip(b"\t\n")
                path = name[2:] if name.startswith(b"b/") else name
                path = path.decode("utf-8", errors="replace")
            elif line.startswith(b"@@ "):
                hunk = HUNK.match(line)
                if not hunk or path is None:
                    sys.exit("Cannot parse added lines.")
                number = int(hunk[1])
                remaining = int(hunk[2] or 1)
        if diff.wait() or remaining:
            sys.exit("Cannot inspect added lines.")


def scan(revisions):
    if revisions is not None and (not revisions or not git("rev-list", "-1", *rev_args(revisions))):
        return 0
    if not shutil.which("gitleaks"):
        sys.exit("Install Gitleaks 8.30.1 on PATH (brew install gitleaks) and retry.")
    if not isinstance(revisions, tuple):
        check_email(revisions)
    approved = set(policy(".gitleaks-approved", revisions).decode().splitlines())
    failed = False
    if revisions is None:
        for path, number in domain_hits():
            print(f"{path}:{number}: internal-domain", file=sys.stderr)
            failed = True
    for path, rule, secret, line in findings(revisions):
        digest = hashlib.sha256(secret.encode()).hexdigest()
        if f"{rule} {path} {digest}" not in approved:
            print(f"{path}:{line}: {rule}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    if len(sys.argv) > 2:
        sys.exit("usage: check-secrets.py [revision-range]")
    try:
        sys.exit(scan(sys.argv[1] if len(sys.argv) == 2 else None))
    except (OSError, ValueError, KeyError, RecursionError, subprocess.CalledProcessError):
        sys.exit("Secret scan failed. Check Git identity, revision range and scanner setup.")
