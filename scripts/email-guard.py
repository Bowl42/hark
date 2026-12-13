"""Local policy shared by Git hooks and the read-only publication check."""
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import stat
import subprocess
import sys

os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
scanner = runpy.run_path(str(Path(__file__).with_name("check-secrets.py")))
git = scanner["git"]
CONFIG = Path.home() / ".config/secret-scan"


def lines(name):
    try:
        return (CONFIG / name).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []


def reject(path, number, rule):
    raise SystemExit(f"{path}:{number}:{rule}")


@lru_cache(maxsize=1)
def suggest_utc():
    # Share one reminder across both identities and all refs in this invocation.
    print("Optional: set TZ=UTC for future commits.", file=sys.stderr)


class Policy:
    def __init__(self):
        self.words = [w.casefold() for w in lines("deny-words") if w]
        self.whole = [re.compile(r"(?<!\w)" + re.escape(w) + r"(?!\w)", re.I)
                      for w in lines("deny-words-whole") if w]
        self.denied = set()
        self.domains = set()
        for name, target in (("denied-email", self.denied), ("internal-domain", self.domains)):
            for n, value in enumerate(lines(name + ".sha256"), 1):
                if value and not value.startswith("#"):
                    if not re.fullmatch("[0-9a-f]{64}", value):
                        reject(name, n, "invalid-digest")
                    target.add(value)

        self.known = self.denied | {scanner["APPROVED_EMAIL_SHA256"]}
        self.local_pairs = set()
        try:
            table = json.loads((CONFIG / "identities.json").read_text())
        except FileNotFoundError:
            return
        self.known.update(table.get("other_self_email_sha256", []))
        for account, pairs in table["accounts"].items():
            for pair in pairs:
                digest = pair["email_sha256"]
                self.known.add(digest)
                if account == table["default"]:
                    self.local_pairs.add((pair["name"], digest))
        if not self.local_pairs:
            reject("identity", 1, "invalid-table")

    def check(self, path, number, text):
        folded = text.casefold()
        if any(word in folded for word in self.words):
            reject(path, number, "private-word")
        if any(pattern.search(text) for pattern in self.whole):
            reject(path, number, "private-word-whole")
        self.check_domain(path, number, text)

    def check_domain(self, path, number, text):
        if scanner["internal_host"](text.encode(), self.domains):
            reject(path, number, "internal-domain")

    def message(self, text):
        for n, line in enumerate(text.splitlines(), 1):
            self.check("COMMIT_EDITMSG", n, line)
            if re.match(r"^\s*(?:Co-Authored-By|Signed-off-by)\s*:", line, re.I):
                for address in re.findall(r"[^<>\s,;:]+@[^<>\s,;:]+", line.partition(":")[2]):
                    if hashlib.sha256(address.lower().encode()).hexdigest() in self.denied:
                        reject("COMMIT_EDITMSG", n, "denied-email")

    def email(self, role, number, address):
        address = address.lower()
        digest = hashlib.sha256(address.encode()).hexdigest()
        if (digest in self.denied or not address.endswith("@gmail.com")
                or digest != scanner["APPROVED_EMAIL_SHA256"]):
            reject(role, number, "unapproved-email")

    def identity(self, role, value, *, effective=False, check_role=True):
        match = re.fullmatch(r"(.*) <([^<>]+)> -?\d+ ([+-]\d{4})", value)
        if not match:
            reject(role, 1, "invalid-identity")
        name, address, zone = match.groups()
        if not effective:
            self.check(role, 1, name)
        else:
            self.check_domain(role, 1, name)
        digest = hashlib.sha256(address.lower().encode()).hexdigest()
        if effective or (check_role and digest in self.known):
            self.email(role, 1, address)
            if self.local_pairs and (name, digest) not in self.local_pairs:
                reject(role, 1, "unapproved-email")
        if zone != "+0000":
            suggest_utc()

    def effective(self):
        for role in ("AUTHOR", "COMMITTER"):
            self.identity(role, git("var", "GIT_" + role + "_IDENT").rstrip("\n"), effective=True)

    def commit(self, oid, check_role=True):
        headers, message = git("cat-file", "commit", oid).split("\n\n", 1)
        for role in ("author", "committer"):
            values = [line[len(role)+1:] for line in headers.splitlines()
                      if line.startswith(role + " ")]
            if len(values) != 1:
                reject(role, 1, "invalid-identity")
            self.identity(role, values[0], check_role=check_role)
        self.message(message)
        self.additions(["diff-tree", "--root", "--no-commit-id", "-r",
                        "--diff-merges=first-parent", oid])

    def additions(self, args):
        flags = ["--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
                 "--diff-filter=ACMT"]
        def read(*options):
            return subprocess.check_output(["git", "--literal-pathspecs", *args, *flags,
                                            *options], stderr=subprocess.DEVNULL)

        names = read("--name-only", "-z", "--").split(b"\0")[:-1]
        raw = read("--raw", "--no-abbrev", "-z", "--").split(b"\0")[:-1]
        if names != raw[1::2] or len(raw) != len(names) * 2:
            reject("diff", 1, "inconsistent-index")
        for name, header in zip(names, raw[::2]):
            path = name.decode(errors="replace")
            self.check_domain("[path]", 1, path)
            oid = header.split()[3].decode("ascii")
            if int(git("cat-file", "-s", oid)) > 32 * 1024 * 1024:
                reject("[path]", 1, "oversized-blob")
            blob = subprocess.check_output(["git", "cat-file", "blob", oid],
                                           stderr=subprocess.DEVNULL)
            if b"\0" in blob:
                continue
            try:
                blob.decode("utf-8")
            except UnicodeDecodeError:
                continue
            hide = (any(w in path.casefold() for w in self.words)
                    or any(rx.search(path) for rx in self.whole) or not path.isprintable())
            safe_path = "[path]" if hide else path
            patch = read("-p", "--unified=0", "--inter-hunk-context=0", "--", os.fsdecode(name))
            remaining = 0
            for line in patch.split(b"\n"):
                if remaining and line.startswith(b"+"):
                    self.check(safe_path, number, line[1:].decode())
                    remaining -= 1
                    number += 1
                elif line.startswith(b"@@ "):
                    hunk = scanner["HUNK"].match(line)
                    if not hunk or remaining:
                        reject("diff", 1, "invalid-hunk")
                    number = int(hunk[1])
                    remaining = int(hunk[2] or 1)
            if remaining:
                reject("diff", 1, "incomplete-scan")


def remote_tip(remote, ref):
    rows = git("ls-remote", "--refs", "--", remote, ref).splitlines()
    for row in rows:
        oid, name = row.split("\t")
        if name == ref:
            return oid
    return None


def trusted_base():
    prefix = "refs/remotes/origin/"
    hint = "fetch origin, then git remote set-head origin -a"
    try:
        ref = git("symbolic-ref", "--quiet", "--no-recurse", prefix + "HEAD").strip()
    except subprocess.CalledProcessError:
        reject("origin/HEAD", 1, "missing-default (" + hint + ")")
    if not ref.startswith(prefix) or ref == prefix + "HEAD":
        reject("origin/HEAD", 1, "invalid-default (" + hint + ")")
    branch = "refs/heads/" + ref[len(prefix):]
    try:
        local = git("rev-parse", "--verify", ref + "^{commit}").strip()
    except subprocess.CalledProcessError:
        reject("origin/HEAD", 1, "missing-baseline (" + hint + ")")
    try:
        rows = git("ls-remote", "--symref", "--", "origin", "HEAD", branch).splitlines()
    except subprocess.CalledProcessError:
        reject("origin/HEAD", 1, "cannot-verify-baseline (" + hint + ")")
    expected = {"ref: " + branch + "\tHEAD", local + "\tHEAD", local + "\t" + branch}
    if not expected.issubset(rows):
        reject("origin/HEAD", 1, "stale-baseline (" + hint + ")")
    return local


def peel(policy, tip):
    seen = set()
    while tip not in seen and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", tip):
        seen.add(tip)
        kind = git("cat-file", "-t", tip).strip()
        if kind == "commit":
            return tip
        if kind != "tag":
            break
        headers, message = git("cat-file", "tag", tip).split("\n\n", 1)
        fields = {}
        for line in headers.splitlines():
            key, value = line.split(" ", 1)
            if key in fields:
                reject("tag", 1, "duplicate-header")
            fields[key] = value
        policy.identity("tagger", fields["tagger"])
        policy.check("tag", 1, fields["tag"])
        policy.message(message)
        tip = fields["object"]
    reject("tag", 1, "invalid-target")


def ranges(tip, base, remote, old):
    # Only a named destination can supply tracking exclusions. A raw URL
    # or an empty destination gets the complete reachable history.
    content = (base + ".." + tip,)
    if old is None:
        actual = content
    elif old.strip("0"):
        if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", old):
            reject("history", 1, "invalid-old")
        previous = git("rev-parse", "--verify", old + "^{commit}").strip()
        actual = (previous + ".." + tip,)
    else:
        exclude = set()
        if remote in git("remote").splitlines():
            prefix = "refs/remotes/" + remote + "/"
            for line in git("for-each-ref", "--format=%(refname) %(objectname)", prefix).splitlines():
                ref, oid = line.split()
                if ref.startswith(prefix):
                    exclude.add("^" + oid)
        actual = (tip, *sorted(exclude))
    outgoing = set(git("rev-list", *actual).splitlines())
    default = set(git("rev-list", *content).splitlines())
    scans = [content] if default else []
    if outgoing - default:
        scans = [actual] if default <= outgoing else [content, actual]
    return outgoing, default | outgoing, scans


def check_range(policy, tip, base, remote=None, old=None):
    if git("rev-parse", "--is-shallow-repository").strip() != "false":
        reject("history", 1, "shallow-repository")
    outgoing, commits, scans = ranges(peel(policy, tip), base, remote, old)
    for oid in sorted(commits):
        policy.commit(oid, check_role=oid in outgoing)
    for revisions in scans:
        if scanner["scan"](revisions):
            raise SystemExit(1)


def pre_push(remote, updates):
    base = None
    for line in updates:
        _, tip, ref, old = line.split()
        if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", tip):
            reject("history", 1, "invalid-tip")
        if not tip.strip("0"):
            continue
        if base is None:
            base = trusted_base()
        policy = Policy()
        policy.check_domain("[ref]", 1, ref)
        check_range(policy, tip, base, remote, old)


def local_staging():
    urls = git("remote", "get-url", "--all", "staging").splitlines()
    push = git("remote", "get-url", "--push", "--all", "staging").splitlines()
    if len(urls) != 1 or urls != push:
        reject("staging", 1, "ambiguous-url")
    if not urls[0]:
        reject("staging", 1, "empty-url")
    directory = Path(urls[0]).resolve(strict=True)
    if not directory.is_dir() or stat.S_IMODE(directory.stat().st_mode) != 0o700:
        reject("staging", 1, "expected-private-directory")
    for mode in ([], ["--push"]):
        for url in git("remote", "get-url", *mode, "--all", "origin").splitlines():
            if url.startswith("file://"):
                from urllib.parse import unquote, urlsplit
                url = unquote(urlsplit(url).path)
            if Path(url).resolve() == directory:
                reject("staging", 1, "same-as-origin")
    env = os.environ.copy()
    for key in git("rev-parse", "--local-env-vars").splitlines():
        env.pop(key, None)
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        bare = subprocess.run(["git", "--git-dir", str(directory), "rev-parse",
                               "--is-bare-repository"], env=env, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        reject("staging", 1, "expected-bare-repository")
    if bare.returncode or bare.stdout.strip() != b"true" or bare.stderr:
        reject("staging", 1, "expected-bare-repository")
    return str(directory)


def publish():
    if git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
        reject("worktree", 1, "dirty")
    ref = git("symbolic-ref", "HEAD").strip()
    tip = git("rev-parse", "HEAD").strip()
    if remote_tip(local_staging(), ref) != tip:
        reject("staging", 1, "tip-mismatch")
    policy = Policy()
    policy.effective()
    policy.check_domain("[ref]", 1, ref)
    check_range(policy, tip, trusted_base())
    print("git push origin " + shlex.quote(tip + ":" + ref))


def main(args):
    if args == ["staged"]:
        policy = Policy()
        policy.effective()
        policy.additions(["diff", "--cached"])
    elif len(args) == 2 and args[0] == "message":
        Policy().message(Path(args[1]).read_text())
    elif len(args) == 2 and args[0] == "push":
        pre_push(args[1], sys.stdin)
    elif args == ["publish"]:
        publish()
    else:
        reject("guard", 1, "invalid-arguments")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, OSError, TypeError, AttributeError, subprocess.CalledProcessError, KeyError, RecursionError):
        reject("guard", 1, "scan-failed")
