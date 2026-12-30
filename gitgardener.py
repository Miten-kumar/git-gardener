#!/usr/bin/env python3
"""Git Gardener: check the health of a Git repository and clean it up safely."""

from __future__ import annotations

import sys

SETUP = "https://github.com/Miten-kumar/git-gardener#install-python-and-git"
if sys.version_info < (3, 10):                            # say so before anything newer is used
    sys.exit(f"Git Gardener needs Python 3.10 or newer, and this is {sys.version.split()[0]}.\nHow to install it: {SETUP}")

import argparse
import contextlib
import copy
import csv
import difflib
import fnmatch
import hashlib
import html
import io
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sysconfig
import tempfile
import threading
import time
import webbrowser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

DEFAULT_PROTECTED = ["main", "master", "develop"]
DEFAULT_STALE_DAYS = 30
DEFAULT_DEAD_DAYS = 90
DEFAULT_MIN_HEALTH = 70
WORKERS = 8
MAX_BASE_COMMITS = 20_000
MAX_BRANCH_COMMITS = 500
PR_LIMIT = 1000
NETWORK_TIMEOUT = 120
OLDEST_GIT = (2, 38)                                      # the first with `git merge-tree --write-tree`

STATUS = {
    # status: (icon, title, ANSI colour)
    "protected": ("🌳", "Main tree (protected)", "36"),
    "active": ("🌿", "Growing (active)", "32"),
    "attention": ("🌻", "Needs attention", "33"),
    "merged": ("🍂", "Ready to prune (merged)", "35"),
    "stale": ("🥀", "Dry branches (stale, not merged)", "31"),
    "dead": ("🪵", "Dead branches (abandoned, not merged)", "31"),
    "gone": ("🍁", "Fallen leaves (deleted on the remote, not merged)", "31"),
}


class GardenerError(Exception):
    """A problem the user can fix; shown without a traceback."""


# --------------------------------------------------------------------------- git


def check_git() -> None:
    try:
        text = subprocess.run(["git", "--version"], capture_output=True, encoding="utf-8", errors="replace").stdout
    except OSError:
        raise GardenerError(f"Git is not installed, or this terminal cannot find it.\nHow to install it: {SETUP}\n"
                            "If you installed it just now, open a new terminal.")
    found = re.search(r"(\d+)\.(\d+)[\w.]*", text)
    if found and (int(found[1]), int(found[2])) < OLDEST_GIT:
        raise GardenerError(f"Git {'.'.join(map(str, OLDEST_GIT))} or newer is needed, and this is {found[0]}.\nHow to update it: {SETUP}")


class Git:
    def __init__(self, path: str):
        self.path = path
        self.env = {**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
        top = self.run("rev-parse", "--git-common-dir", check=False)
        if top.returncode:
            raise GardenerError(f"'{path}' is not a Git repository.")
        self.common_dir = Path(path, top.stdout.strip()).resolve()

    def with_env(self, **env) -> "Git":
        other = copy.copy(self)
        other.env = {**self.env, **env}
        return other

    def run(self, *args, check=True, stdin=None, env=None, timeout=None):
        try:
            proc = subprocess.run(
                ["git", "-C", self.path, *args],
                input=stdin, capture_output=True, encoding="utf-8", errors="replace",
                env={**self.env, **(env or {})}, timeout=timeout,
            )
        except FileNotFoundError:
            raise GardenerError("Git is not installed, or not on PATH.")
        except subprocess.TimeoutExpired:
            proc = subprocess.CompletedProcess(args, 124, "", f"timed out after {timeout}s")
        if check and proc.returncode:
            raise GardenerError(f"git {args[0]} failed: {proc.stderr.strip()}")
        return proc

    def out(self, *args, **kwargs) -> str:
        return self.run(*args, **kwargs).stdout.strip()

    def sha(self, ref: str) -> str | None:
        return self.out("rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False) or None

    def config_all(self, key: str) -> list[str]:
        return self.out("config", "--get-all", key, check=False).splitlines()


# ------------------------------------------------------------------------- model


@dataclass
class Branch:
    ref: str
    name: str                      # without the remote's name
    sha: str
    last_commit: int
    author: str
    remote: str | None = None      # None for a local branch
    upstream_remote: str = ""
    upstream_name: str = ""
    label: str = ""
    upstream_ahead: int = 0
    upstream_behind: int = 0
    last_activity: int = 0
    age_days: int = 0              # since the last activity, not just the last commit
    is_stale: bool = False
    protected: str = ""            # why it is protected; empty when it is not
    base: str = ""                 # the base branch it is compared with
    ahead: int = 0
    behind: int = 0
    facts: dict = field(default_factory=dict, repr=False)     # from Comparer
    how: str = ""                  # merged, squash-merged, rebase-merged, cherry-picked, ...
    landed: str = ""               # the same, with the base branch named
    landed_remotely: bool = False
    is_new: bool = False
    gone: bool = False
    local_only: bool = False
    parent_gone: str = ""
    superseded: bool = False       # a remote copy that is only an older state of the local branch
    outdated: bool = False         # the remote has a newer commit that was not fetched
    duplicates: list[str] = field(default_factory=list)
    unmerged: int = 0
    unpushed: int = 0
    pr: dict | None = None
    pr_known: bool = False
    pr_covers: bool = False        # its merged PR included this exact commit
    status: str = "active"
    states: list[str] = field(default_factory=list)
    signals: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)   # why deleting needs approval
    recommendation: str = "review"
    why: str = ""

    @property
    def health(self) -> float:
        if self.status == "protected":
            return 0.5 if "diverged" in self.states else 1
        return {"active": 1, "attention": 0.5}.get(self.status, 0)

    def as_dict(self) -> dict:
        def date(when: int) -> str:
            return datetime.fromtimestamp(when).astimezone().isoformat()
        return {
            "branch": self.label, "name": self.name, "ref": self.ref, "remote": self.remote,
            "status": self.status, "states": self.states, "sha": self.sha, "author": self.author,
            "last_commit": date(self.last_commit), "last_activity": date(self.last_activity),
            "age_days": self.age_days, "stale": self.is_stale, "gone": self.gone,
            "protected_reason": self.protected, "merged_how": self.landed,
            "base": self.base, "ahead": self.ahead, "behind": self.behind,
            "upstream_ahead": self.upstream_ahead, "upstream_behind": self.upstream_behind,
            "conflict_files": self.facts.get("conflicts", []), "duplicates": self.duplicates,
            "unmerged_commits": self.unmerged, "unpushed_commits": self.unpushed,
            "equivalent_commits": self.facts.get("equivalent", 0),
            "pr": self.pr, "signals": self.signals,
            "recommendation": self.recommendation, "why": self.why, "health": self.health, "superseded": self.superseded,
            "upstream": f"{self.upstream_remote}/{self.upstream_name}" if self.upstream_name else "",
            "needs_approval": bool(self.risks), "approval_reasons": self.risks,
            "command": "" if self.protected else shlex.join(["git", *delete_command(self)]),
        }


@dataclass
class Garden:
    repo: str
    bases: list[str]
    stale_days: int
    branches: list[Branch]
    warnings: list[str]
    dead_days: int = DEFAULT_DEAD_DAYS
    head: dict = field(default_factory=dict)
    heads: dict = field(default_factory=dict)        # branches on each remote that answered
    checkup: dict = field(default_factory=dict)


# ---------------------------------------------------------------------- scanning


def list_refs(git: Git, remotes: list[str]) -> list[Branch]:
    fields = ["refname", "objectname", "committerdate:unix", "authorname", "symref",
              "upstream:remotename", "upstream:remoteref", "upstream:track,nobracket"]
    fmt = "%00".join(f"%({f})" for f in fields)
    branches = []
    for line in git.out("for-each-ref", f"--format={fmt}", "refs/heads", "refs/remotes").split("\n"):
        if not line:
            continue
        ref, sha, date, author, symref, up_remote, up_ref, track = line.split("\0")
        if symref:                 # e.g. origin/HEAD, which only points at another branch
            continue
        if ref.startswith("refs/heads/"):
            remote, name = None, ref[len("refs/heads/"):]
        else:
            rest = ref[len("refs/remotes/"):]
            # Remote names may contain slashes, so take the longest one that fits.
            matches = [r for r in remotes if rest.startswith(r + "/")]
            # Without a match, its remote was removed and this reference is a leftover.
            remote = max(matches, key=len) if matches else rest.split("/")[0]
            name = rest[len(remote) + 1:]
        branches.append(Branch(
            ref=ref, name=name, sha=sha, last_commit=int(date or 0), author=author, remote=remote,
            upstream_remote=up_remote, upstream_name=up_ref.removeprefix("refs/heads/"),
            upstream_ahead=int((re.search(r"ahead (\d+)", track) or [0, 0])[1]),
            upstream_behind=int((re.search(r"behind (\d+)", track) or [0, 0])[1]),
        ))
    labels = Counter(short_label(b) for b in branches)
    for b in branches:
        b.label = short_label(b) if labels[short_label(b)] == 1 else b.ref
    return branches


def short_label(b: Branch) -> str:
    return f"{b.remote}/{b.name}" if b.remote else b.name


def live_heads(git: Git, remotes: list[str], warnings: list[str], fetch=True) -> dict[str, dict[str, str]]:
    """Refresh each remote and return the branches that exist there now, with their commits.

    With `fetch` off, the remote is only asked for its list and nothing here changes.

    Nothing is pruned: a tracking ref can be the last copy of somebody's work, so
    it is reported as 'gone' and removed only when the user chooses it.
    """
    heads = {}
    for remote in remotes:
        fetched = git.run("fetch", "--quiet", "--no-prune", remote, check=False, timeout=NETWORK_TIMEOUT) if fetch else None
        listed = git.run("ls-remote", "--heads", remote, check=False, timeout=NETWORK_TIMEOUT)
        failed = next((p for p in (fetched, listed) if p and p.returncode), None)
        if failed:
            error = failed.stderr.strip().splitlines()
            warnings.append(f"Could not refresh remote '{remote}', so its data may be old"
                            + (f": {error[-1]}" if error else "."))
        if listed.returncode == 0:
            heads[remote] = {line.split("\t", 1)[1].removeprefix("refs/heads/"): line.split("\t", 1)[0]
                             for line in listed.stdout.splitlines() if "\t" in line}
    return heads


OPEN_PRS = """query($owner: String!, $name: String!, $endCursor: String) {
  repository(owner: $owner, name: $name) { pullRequests(states: OPEN, first: 50, after: $endCursor) {
    pageInfo { hasNextPage endCursor }
    nodes { number state isDraft isCrossRepository headRefName headRefOid baseRefName url updatedAt mergeable
      reviewDecision commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
      reviewThreads(first: 100) { nodes { isResolved } } } } } }"""
PR_FIELDS = "number,state,isDraft,headRefName,headRefOid,baseRefName,url,isCrossRepository,updatedAt"


def load_prs(git: Git, warnings: list[str]) -> dict[str, list[dict]] | None:
    """Pull requests by branch name, or None when GitHub could not be asked."""
    if not shutil.which("gh"):
        warnings.append("Pull requests were not checked: GitHub CLI (gh) is not installed.")
        return None

    def gh(*args: str) -> str:
        try:
            proc = subprocess.run(["gh", *args], cwd=git.path, capture_output=True, encoding="utf-8", errors="replace",
                                  timeout=NETWORK_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise GardenerError(str(error))
        if proc.returncode:
            raise GardenerError((proc.stderr.strip().splitlines() or ["unknown error"])[0])
        return proc.stdout

    found: dict[int, dict] = {}
    try:
        listed = json.loads(gh("pr", "list", "--state", "all", "--limit", str(PR_LIMIT), "--json", PR_FIELDS))
        found = {pr["number"]: pr for pr in listed}
    except (GardenerError, ValueError) as error:
        warnings.append(f"Pull requests were not checked: {error}")
        return None
    if len(found) >= PR_LIMIT:
        warnings.append(f"Closed pull requests older than the newest {PR_LIMIT} were not checked.")
    # Reviews, checks and comments matter only while a PR is open. This also finds open PRs beyond the limit.
    if len(found) >= PR_LIMIT or any(pr["state"] == "OPEN" for pr in found.values()):
        try:
            text = gh("api", "graphql", "--paginate", "-F", "owner={owner}", "-F", "name={repo}", "-f", f"query={OPEN_PRS}")
            decoder, at = json.JSONDecoder(), 0
            while at < len(text):                         # one JSON document per page
                page, at = decoder.raw_decode(text, at)
                while at < len(text) and text[at].isspace():
                    at += 1
                for pr in page["data"]["repository"]["pullRequests"]["nodes"]:
                    last = pr.pop("commits")["nodes"]
                    rollup = last[0]["commit"]["statusCheckRollup"] if last else None
                    pr["checks"] = rollup["state"] if rollup else None
                    pr["unresolved"] = sum(not t["isResolved"] for t in pr.pop("reviewThreads")["nodes"])
                    found[pr["number"]] = pr
        except (GardenerError, ValueError, KeyError, TypeError) as error:
            warnings.append(f"Reviews, checks and comments of open pull requests could not be read: {error}")
    by_head: dict[str, list[dict]] = {}
    for pr in found.values():
        if not pr["isCrossRepository"]:    # a fork's branch may share a name with ours
            by_head.setdefault(pr["headRefName"], []).append(pr)
    return by_head


def choose_pr(prs: list[dict], sha: str) -> dict | None:
    """A branch name can be reused: prefer an open PR, then one for this commit, then the newest."""
    return max(prs, default=None,
               key=lambda p: (p["state"] == "OPEN", p["headRefOid"] == sha, p["number"]))


def find_bases(git: Git, branches: list[Branch], remotes: list[str], wanted: list[str]) -> list[str]:
    names = {b.name for b in branches}
    if wanted:
        missing = [w for w in wanted if w not in names]
        if missing:
            raise GardenerError(f"Base branch not found: {', '.join(missing)}")
        return wanted
    found = []
    for remote in remotes:
        head = git.out("symbolic-ref", "--quiet", f"refs/remotes/{remote}/HEAD", check=False)
        found.append(head.removeprefix(f"refs/remotes/{remote}/"))
    found += DEFAULT_PROTECTED
    found = [n for n in dict.fromkeys(found) if n in names]
    if not found:
        raise GardenerError("No main branch found. Name it with --base, for example: --base trunk")
    return found


# -------------------------------------------------------------- comparing patches


# Fixed options, so that both sides of a comparison are written the same way whatever the user's settings.
DIFF = ["--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--full-index", "--submodule=short",
        "--diff-algorithm=myers", "-U3", "--inter-hunk-context=0", "--src-prefix=a/", "--dst-prefix=b/"]


def patches(git: Git, *args: str, stdin: str | None = None):
    """Yield (commit, fingerprint) for every patch that a `git log -p` or `git diff` prints.

    Git's own patch-id and `git cherry` ignore whitespace, so code that differs only in its indentation
    looks identical to them. These fingerprints keep every character of the change. They leave out only
    line numbers, because those move when a commit is rebased.
    """
    proc = subprocess.Popen(["git", "-C", git.path, *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE, env=git.env)
    commit, digest, found, in_hunk, index = "", hashlib.sha1(), False, False, b""
    with proc:
        if stdin is not None:                             # Git reads the whole list before it prints anything
            with contextlib.suppress(BrokenPipeError), proc.stdin:
                proc.stdin.write(stdin.encode())
        for raw in proc.stdout:
            line = raw.rstrip(b"\n")
            if line[:1] == b"\x01":                       # the header written by LOG_FORMAT
                if commit:
                    yield commit, digest.hexdigest() if found else ""
                commit, digest, found, in_hunk = line[1:].decode(), hashlib.sha1(), False, False
                continue
            if line.startswith(b"diff --git "):
                found, in_hunk = True, False
            elif in_hunk and line[:1] in (b" ", b"+", b"-", b"\\"):
                pass
            elif line.startswith(b"@@"):
                in_hunk, line = True, b"@@"
            elif line.startswith(b"index "):
                index = line
                continue
            elif line.startswith(b"Binary files "):
                line = index                              # the object ids are all that identifies a binary change
            elif not line:
                continue
            digest.update(line + b"\n")
    if proc.returncode:                                   # half an answer must never count as proof
        raise GardenerError(f"git {args[0]} stopped early")
    if found or commit:
        yield commit, digest.hexdigest() if found else ""


LOG_FORMAT = "--format=%x01%H %P"            # a commit and its parents


def touched(git: Git, *args: str) -> list[tuple[str, str]]:
    """List (commit, files) for a `git log` or `git diff`: a digest of which files each change adds, edits or
    deletes, and "" when it touches none.

    Equal patches always touch the same files. Reading only the file names is many times faster than reading
    the patches, so this finds the few changes that are worth a fingerprint."""
    found, commit, names = [], "", []

    def close() -> None:
        if commit or names:
            found.append((commit, hashlib.sha1("\n".join(names).encode()).hexdigest() if names else ""))

    for line in git.out(args[0], "--name-status", "--no-renames", "--no-color", *args[1:]).split("\n"):
        if line[:1] == "\x01":
            close()
            commit, names = line[1:], []
        elif line:
            names.append(line)
    close()
    return found


def change_mark(git: Git, fork: str, sha: str) -> str:
    """The fingerprint of everything that changed between two commits, taken together."""
    return next((mark for _, mark in patches(git, "diff", *DIFF, fork, sha)), "")


NO_FACTS = {"how": "", "into": None, "equivalent": 0, "conflicts": [], "orphan": False, "empty": False, "files": "",
            "merges": False, "fork": ""}


class Comparer:
    """Works out how a commit relates to the base branches. Results are kept per commit, because a
    local branch and its remote copy usually point at the same one."""

    def __init__(self, git: Git, bases: list[Branch], scratch: str, warnings: list[str]):
        # New objects, and an index of the history that makes these questions much faster, go to a scratch
        # folder. Scanning must not write to the repository.
        self.git, self.warnings = git.with_env(
            GIT_OBJECT_DIRECTORY=scratch, GIT_ALTERNATE_OBJECT_DIRECTORIES=str(git.common_dir / "objects")), warnings
        self.git.run("commit-graph", "write", "--reachable", "--no-progress", check=False)
        self.bases = sorted(bases, key=lambda b: b.remote is None)     # remote copies are the stronger proof
        self.known: dict[str, dict] = {}
        self.forks: dict[tuple[str, str], str] = {}
        self.trees = {b.sha: self.git.out("rev-parse", b.sha + "^{tree}") for b in self.bases}
        self.indexes: dict[str, dict[str, list[str]]] = {}               # per base: files touched -> commits
        self.marks: dict[str, str] = {}
        self.marking = threading.Lock()
        self.distances = self._distances()

    def _distances(self) -> dict[str, list[tuple[int, int]]]:
        """Ahead and behind counts of every branch against every base, from one walk of the history."""
        atoms = "".join(f"%00%(ahead-behind:{b.sha})" for b in self.bases)
        proc = self.git.run("for-each-ref", f"--format=%(objectname){atoms}", "refs/heads", "refs/remotes",
                            check=False)
        if proc.returncode:                               # Git older than 2.41
            return {}
        found = {}
        for line in proc.stdout.splitlines():
            sha, *pairs = line.split("\0")
            if all(pairs):
                found[sha] = [tuple(map(int, pair.split())) for pair in pairs]
        return found

    def distance(self, sha: str) -> list[tuple[int, int]]:
        if sha not in self.distances:
            self.distances[sha] = [tuple(map(int, self.git.out(
                "rev-list", "--left-right", "--count", f"{sha}...{base.sha}").split())) for base in self.bases]
        return self.distances[sha]

    def fork_point(self, sha: str, base: Branch) -> str:
        key = (base.sha, sha)
        if key not in self.forks:
            self.forks[key] = self.git.out("merge-base", *key, check=False).split("\n")[0]
        return self.forks[key]

    def prepare(self, shas: set[str]) -> None:
        """Index the base commits that are new since the oldest branch forked off, by the files they touch."""
        waiting = [s for s in shas if all(ahead for ahead, _ in self.distance(s))]
        with ThreadPoolExecutor(WORKERS) as pool:
            for base in {b.sha: b for b in self.bases}.values():
                forks = {f for f in pool.map(lambda s: self.fork_point(s, base), waiting) if f} - {base.sha}
                self.indexes[base.sha] = index = {}
                if not forks:
                    continue
                oldest = self.git.out("merge-base", "--octopus", *sorted(forks), check=False).split("\n")[0]
                span = [base.sha] + (["^" + oldest] if oldest else [])
                total = int(self.git.out("rev-list", "--count", "--no-merges", *span))
                if total > MAX_BASE_COMMITS:
                    self.warnings.append(
                        f"{base.label} has {total:,} commits since the oldest branch, so only the newest "
                        f"{MAX_BASE_COMMITS:,} were checked for squash and rebase merges.")
                try:
                    for commit, files in touched(self.git, "log", "--no-merges", f"--max-count={MAX_BASE_COMMITS}",
                                                 LOG_FORMAT, *span):
                        if files:
                            index.setdefault(files, []).append(commit.split()[0])
                except GardenerError as error:
                    self.warnings.append(f"The history of {base.label} could not be read, so some squash "
                                         f"and rebase merges may be missed: {error}")

    def fingerprint(self, commits: list[str]) -> None:
        """Read the patches of these commits, unless that was done before."""
        missing = [c for c in commits if c not in self.marks]
        if missing:
            self.marks.update((commit.split()[0], mark) for commit, mark in patches(
                self.git, "log", "-p", "--no-walk=unsorted", "--stdin", LOG_FORMAT, *DIFF, stdin="\n".join(missing) + "\n"))

    def applied(self, base: Branch, fork: str, files: str, mark: str) -> str:
        """The base commit that made the same change after the fork, or ''.

        A match from before the fork does not count: the branch started from a base that had that change
        already, so making it again is new work."""
        alike = self.indexes.get(base.sha, {}).get(files, [])
        with self.marking:                                # many branches ask about the same few commits
            self.fingerprint(alike)
        for commit in alike:
            if self.marks[commit] == mark and self.git.run("merge-base", "--is-ancestor", commit, fork, check=False).returncode:
                return commit
        return ""

    def compare(self, sha: str) -> dict:
        if sha not in self.known:
            try:
                self.known[sha] = self._compare(sha)
            except GardenerError as error:                # without proof the branch counts as not merged
                base, (ahead, behind) = self.bases[0], self.distance(sha)[0]
                self.known[sha] = {**NO_FACTS, "base": base, "ahead": ahead, "behind": behind}
                self.warnings.append(f"Commit {sha[:10]} could not be compared, so it counts as not merged: {error}")
        return self.known[sha]

    def _compare(self, sha: str) -> dict:
        distances = self.distance(sha)
        # Compare with the base this branch is closest to, such as develop instead of main. When a base has
        # a local and a remote copy, use the newer one: an outdated copy would hide that the branch is behind.
        newest: dict[str, int] = {}
        for i, base in enumerate(self.bases):
            best = newest.setdefault(base.name, i)
            if (distances[i][0], -distances[i][1]) < (distances[best][0], -distances[best][1]):
                newest[base.name] = i
        near = min(newest.values(), key=lambda i: (distances[i], i))
        base, (ahead, behind) = self.bases[near], distances[near]
        facts = {**NO_FACTS, "base": base, "ahead": ahead, "behind": behind}
        for other, (extra, _) in zip(self.bases, distances):
            if not extra:
                return {**facts, "how": "merged", "into": other, "base": other, "ahead": 0,
                        "behind": distances[self.bases.index(other)][1]}

        seen = set()
        for other, (extra, missing) in zip(self.bases, distances):
            if other.sha in seen:
                continue
            seen.add(other.sha)
            fork = self.fork_point(sha, other)
            if not fork:
                facts["orphan"] = facts["orphan"] or other is base
                continue
            files = next((files for _, files in touched(self.git, "diff", fork, sha)), "")
            if other.sha == base.sha:
                facts.update(fork=fork, files=files, empty=not files)
            if not files or not missing:               # no net change, or nothing new to match it with
                continue
            index = self.indexes.get(other.sha, {})
            if extra <= MAX_BRANCH_COMMITS:
                found = touched(self.git, "log", LOG_FORMAT, f"{other.sha}..{sha}")
                # A merge commit can hold work of its own, so then only the combined change is proof.
                merges = any(len(commit.split()) > 2 for commit, _ in found)
                commits = [(commit.split()[0], names) for commit, names in found if names and len(commit.split()) <= 2]
                alike = [(commit, names) for commit, names in commits if names in index]
                self.fingerprint([commit for commit, _ in alike])
                equal = [same for same in (self.applied(other, fork, names, self.marks[commit])
                                           for commit, names in alike) if same]
                if other.sha == base.sha:
                    facts.update(equivalent=len(equal), merges=merges)
                if commits and len(equal) == len(commits) and not merges:
                    return {**facts, "how": self.name_match(sha, equal), "into": other}
            if files in index and self.applied(other, fork, files, change_mark(self.git, fork, sha)):
                return {**facts, "how": "squash-merged", "into": other}
        if facts["behind"] and not facts["orphan"]:
            merged_tree, facts["conflicts"] = self.try_merge(base.sha, sha)
            if merged_tree and not facts["empty"] and merged_tree == self.trees[base.sha]:
                facts.update(how="already included", into=base)
        return facts

    def name_match(self, sha: str, equal: list[str]) -> str:
        """All commits are in the base under other ids. Say how they most likely got there."""
        messages = [self.git.out("show", "-s", "--format=%B", commit) for commit in equal]
        if any("(cherry picked from commit " in message for message in messages):
            return "cherry-picked"
        if len(equal) == 1 and self.git.out("show", "-s", "--format=%s", sha) != messages[0].split("\n")[0]:
            return "squash-merged"                        # one commit under a new title, as GitHub writes it
        return "rebase-merged"

    def try_merge(self, base: str, sha: str) -> tuple[str, list[str]]:
        """Merge in memory. Returns the resulting tree when it is clean, or else the files in conflict."""
        proc = self.git.run("merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", base, sha,
                            check=False)
        tree, *files = proc.stdout.rstrip("\0").split("\0")
        if proc.returncode == 0:
            return tree, []
        return "", sorted(set(filter(None, files))) if proc.returncode == 1 else []


# ---------------------------------------------------------------------- scanning


def read_reflog(git: Git, name: str) -> list[tuple[int, str]]:
    """A local branch's own history of moves, oldest first, as (time, message)."""
    path = git.common_dir / "logs" / "refs" / "heads" / name
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return []
    entries = []
    for line in lines:
        who, tab, message = line.partition("\t")
        stamp = who.rsplit(" ", 2)
        if len(stamp) == 3 and stamp[1].isdigit():
            entries.append((int(stamp[1]), message))
    return entries


def branches_in_use(git: Git) -> dict[str, str]:
    """Branches that a worktree has open, including ones hidden by a rebase or bisect."""
    used = {line[len("branch "):]: "checked out now" for line in
            git.out("worktree", "list", "--porcelain").splitlines() if line.startswith("branch ")}
    for folder in [git.common_dir, *(git.common_dir / "worktrees").glob("*")]:
        for file, why in (("rebase-merge/head-name", "being rebased now"), ("rebase-apply/head-name", "being rebased now"),
                          ("BISECT_START", "being bisected now")):
            try:
                name = (folder / file).read_text(encoding="utf-8").strip()
            except OSError:
                continue
            used.setdefault(name if name.startswith("refs/heads/") else f"refs/heads/{name}", why)
    return used


def read_head(git: Git) -> dict:
    """Describe HEAD. When it is detached, new commits belong to no branch and are easy to lose."""
    branch = git.out("symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    sha = git.sha("HEAD") or ""
    if branch or not sha:
        return {"detached": False, "branch": branch, "sha": sha, "loose_commits": 0, "message": ""}
    folder = Path(git.out("rev-parse", "--absolute-git-dir"))
    busy = ("a rebase" if (folder / "rebase-merge").exists() or (folder / "rebase-apply").exists()
            else "a bisect" if (folder / "BISECT_LOG").exists() else "")
    loose = int(git.out("rev-list", "--count", "HEAD", "--not", "--branches", "--remotes", "--tags"))
    message = f"HEAD is detached at {sha[:10]}: no branch is checked out"
    message += f", because {busy} is in progress. Finish or abort it first." if busy else "."
    if loose:
        message += (f" {plural(loose, 'commit')} here {'is' if loose == 1 else 'are'} on no branch and can be lost."
                    " To keep them, run: git switch -c my-work")
    elif not busy:
        message += " New commits made here would belong to no branch. To return, run: git switch BRANCH"
    return {"detached": True, "branch": "", "sha": sha, "loose_commits": loose, "message": message}


def setting(git: Git, key: str, default: int, given: int | None) -> int:
    if given is not None:
        return given
    values = git.config_all(f"gardener.{key}")
    try:
        number = int(values[-1]) if values else default
    except ValueError:
        number = 0
    if number < 1:
        raise GardenerError(f"gardener.{key} must be a number of days, not '{values[-1]}'.")
    return number


def scan(git: Git, *, bases=(), protect=(), stale_days=None, dead_days=None, fetch=True, use_prs=True,
         progress=lambda stage, **info: None) -> Garden:
    warnings: list[str] = []
    stale_days = setting(git, "staleDays", DEFAULT_STALE_DAYS, stale_days)
    dead_days = max(stale_days, setting(git, "deadDays", DEFAULT_DEAD_DAYS, dead_days))

    remotes = git.out("remote").splitlines()
    progress("fetch")
    heads = live_heads(git, remotes, warnings, fetch != "look") if fetch else {}
    branches = list_refs(git, remotes)
    if not branches:
        raise GardenerError("This repository has no branches yet.")
    base_names = find_bases(git, branches, remotes, list(bases) or git.config_all("gardener.base"))
    patterns = DEFAULT_PROTECTED + git.config_all("gardener.protect") + list(protect)
    progress("branches", bases=base_names, branches=branches)
    pr_remote = "origin" if "origin" in remotes else (remotes[0] if remotes else None)

    used = branches_in_use(git)
    tracking = {(b.remote, b.name) for b in branches if b.remote}
    names = {b.name for b in branches}
    for b in branches:
        b.outdated = bool(b.remote) and heads.get(b.remote, {}).get(b.name, b.sha) != b.sha
    known = {(b.remote, b.name) for b in branches}
    unseen = sum(b.outdated for b in branches) + sum((r, n) not in known for r, found in heads.items() for n in found)
    if unseen:
        warnings.append(f"{plural(unseen, 'remote branch')} changed since your last fetch. Fetch to see the newest state.")

    def exists_remotely(remote: str, name: str) -> bool:
        return remote in remotes and (name in heads[remote] if remote in heads else (remote, name) in tracking)

    base_branches = [b for b in branches if b.name in base_names
                     and (not b.remote or exists_remotely(b.remote, b.name))]
    live = "\n".join("^" + sha for sha in {b.sha for b in branches if b.remote and exists_remotely(b.remote, b.name)})
    not_in_bases = "\n".join("^" + sha for sha in {b.sha for b in base_branches})
    now = time.time()

    def count(git: Git, sha: str, exclude: str) -> int:
        return int(git.out("rev-list", "--count", "--stdin", stdin=f"{sha}\n{exclude}\n"))

    def missing_parent(log: list[tuple[int, str]]) -> str:
        """The branch this one was started from, if that branch no longer exists."""
        start = log[0][1].partition("branch: Created from ")[2] if log else ""
        short = start.removeprefix("refs/heads/").removeprefix("refs/remotes/")
        if not start or start == "HEAD" or short in names or git.sha(start):
            return ""
        return "" if re.fullmatch(r"[0-9a-f]{7,64}|.*[~^@{}].*", short) else short

    def inspect(b: Branch, comparer: Comparer, prs: dict[str, list[dict]] | None) -> None:
        """Collect the facts about one branch; `judge` draws the conclusions."""
        log = [] if b.remote else read_reflog(git, b.name)
        # `git switch -c x origin/main` tracks main, which is not a copy of x.
        if b.upstream_name in base_names and b.upstream_name != b.name:
            b.upstream_remote = b.upstream_name = ""
            b.upstream_ahead = b.upstream_behind = 0
        if b.remote == pr_remote or (not b.remote and b.upstream_remote in ("", ".", pr_remote)):
            b.pr = choose_pr((prs or {}).get(b.upstream_name or b.name, []), b.sha)
        b.pr_known = prs is not None

        # Work on a branch shows in its commits, in local moves such as a rebase, and in its pull request.
        moves = [when for when, what in log if what.startswith(("commit", "rebase", "merge", "cherry-pick", "reset", "am"))]
        b.last_activity = max([b.last_commit, *moves, *([timestamp(b.pr["updatedAt"])] if b.pr else [])])
        b.age_days = max(0, int((now - b.last_activity) // 86400))
        b.is_stale = b.age_days >= stale_days

        if b.remote:
            b.gone = not exists_remotely(b.remote, b.name)
        elif b.upstream_name and b.upstream_remote != "." and not re.search(r"[:/]", b.upstream_remote):
            b.gone = not exists_remotely(b.upstream_remote, b.upstream_name)

        pattern = next((p for p in patterns if fnmatch.fnmatchcase(b.name, p)), None)
        b.protected = ("base branch" if b.name in base_names else f"matches '{pattern}'" if pattern
                       else used.get(b.ref, ""))
        facts = b.facts = comparer.compare(b.sha)
        b.base, b.ahead, b.behind = facts["base"].label, facts["ahead"], facts["behind"]
        if b.protected:
            return
        if facts["how"]:
            b.how, b.landed = facts["how"], f"{facts['how']} into {facts['into'].label}"
            if b.how == "already included":
                b.landed = f"already included in {facts['into'].label}"
            b.landed_remotely = facts["into"].remote is not None
        if b.pr and b.pr["state"] == "MERGED":
            b.pr_covers = b.pr["headRefOid"] == b.sha or git.run(
                "merge-base", "--is-ancestor", b.sha, b.pr["headRefOid"], check=False).returncode == 0
            if b.pr_covers and b.pr["baseRefName"] in base_names and not b.landed_remotely:
                b.how, b.landed, b.landed_remotely = "merged by PR", f"merged by PR #{b.pr['number']}", True
        if not b.landed:
            b.unmerged = (b.ahead if len(comparer.trees) == 1 else count(comparer.git, b.sha, not_in_bases))
            b.parent_gone = missing_parent(log)
        if remotes and not b.remote:
            b.local_only = not any(exists_remotely(r, b.upstream_name or b.name) for r in remotes)
            if not b.landed_remotely:
                b.unpushed = count(comparer.git, b.sha, live)
        b.is_new = (b.how == "merged" and not b.is_stale and not b.upstream_name
                    and len(log) == 1 and log[0][1].startswith("branch: Created"))

    with tempfile.TemporaryDirectory(prefix="git-gardener-") as scratch, ThreadPoolExecutor(2) as aside:
        around = aside.submit(checkup, git, remotes)
        pr_warnings: list[str] = []                       # GitHub can take a while, so compare in the meantime
        asked = aside.submit(load_prs, git, pr_warnings) if use_prs and remotes else None
        comparer = Comparer(git, base_branches, scratch, warnings)
        comparer.prepare({b.sha for b in branches})

        def inspect_and_tell(b: Branch) -> None:
            inspect(b, comparer, prs)
            judge(b, dead_days, bool(remotes))
            progress("inspect", branch=b)

        # One branch per commit first, so that copies reuse its comparison instead of repeating it.
        first = list({b.sha: b for b in branches}.values())
        chosen = {b.ref for b in first}
        with ThreadPoolExecutor(WORKERS) as pool:
            for n, _ in enumerate(pool.map(comparer.compare, [b.sha for b in first]), 1):
                progress("compare", compared=(n, len(first)))
            progress("prs")
            prs = asked.result() if asked else None
            warnings += pr_warnings
            list(pool.map(inspect_and_tell, first))
            list(pool.map(inspect_and_tell, [b for b in branches if b.ref not in chosen]))

    by_ref = {b.ref: b for b in branches}
    for b in branches:
        copy_there = by_ref.get(f"refs/remotes/{b.upstream_remote}/{b.upstream_name}")
        if b.upstream_ahead and not b.upstream_behind and copy_there and copy_there.name == b.name:
            copy_there.superseded = True
    mark_duplicates(git, branches)
    for b in branches:
        if b.duplicates:
            judge(b, dead_days, bool(remotes))
    order = list(STATUS)
    ordered = sorted(branches, key=lambda b: (order.index(b.status), b.remote or "", b.name))
    return Garden(repo_name(git), base_names, stale_days, ordered, warnings, dead_days, read_head(git),
                  heads, around.result())


def mark_duplicates(git: Git, branches: list[Branch]) -> None:
    """Pair up branches with different names that hold the same commits or the same overall change."""
    def mark_or_sha(sha: str) -> str:
        with contextlib.suppress(GardenerError):          # a change that cannot be read is no duplicate
            return change_mark(git, forks[sha], sha) or sha
        return sha

    alike: dict[str, list[Branch]] = {}
    for b in branches:
        if not (b.landed or b.protected or b.facts["empty"]):
            alike.setdefault(b.facts["files"] or b.sha, []).append(b)
    groups: dict[str, list[Branch]] = {}
    for files, group in alike.items():
        forks = {b.sha: b.facts["fork"] for b in group}
        marks = {}
        if len(forks) > 1:                                # the same files, so now compare the changes themselves
            with ThreadPoolExecutor(WORKERS) as pool:
                marks = dict(zip(forks, pool.map(mark_or_sha, forks)))
        for b in group:
            groups.setdefault(marks.get(b.sha, files), []).append(b)
    for group in groups.values():
        for b in group:
            b.duplicates = sorted({other.name for other in group} - {b.name})


def timestamp(text: str) -> int:
    try:
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def pr_troubles(pr: dict) -> list[tuple[str, str]]:
    """Reasons an open pull request needs somebody's attention, as (state, text)."""
    found = []
    if pr.get("reviewDecision") == "CHANGES_REQUESTED":
        found.append(("pr-changes-requested", "a reviewer asked for changes"))
    if pr.get("unresolved"):
        found.append(("pr-unresolved-comments", f"{plural(pr['unresolved'], 'review comment')} not resolved"))
    if pr.get("checks") in ("FAILURE", "ERROR"):
        found.append(("pr-checks-failing", "its checks are failing"))
    if pr.get("mergeable") == "CONFLICTING":
        found.append(("pr-conflicts", "it conflicts with its base"))
    return found


def judge(b: Branch, dead_days: int, has_remote: bool) -> None:
    """Turn the facts about a branch into states, a status, a recommendation and the reason for it."""
    facts, pr, base = b.facts, b.pr, b.base
    b.states, b.signals, b.risks, trouble = [], [], [], []
    open_pr = bool(pr and pr["state"] == "OPEN")
    state = b.states.append

    state("up-to-date" if not b.behind else "behind")
    if b.ahead:
        state("ahead")
    if not b.remote and b.upstream_name and not b.gone:
        if b.upstream_ahead and b.upstream_behind:
            state("diverged")
            trouble.append(f"it has diverged from its remote copy ({b.upstream_ahead} ahead, {b.upstream_behind} behind)")
        elif b.upstream_behind:
            state("behind-upstream")
    if b.protected:
        if b.gone:
            state("remote-deleted")
        if b.unpushed or b.upstream_ahead:
            state("unpushed")
        b.status, b.recommendation = "protected", "keep"
        b.states.insert(0, "protected")
        b.signals = [b.protected]
        b.why = f"Protected: {b.protected}. It is never deleted."
        return

    if b.landed:
        state("merged")
        if b.how != "merged":
            state(b.how.replace(" ", "-"))
    else:
        state("unmerged")
        if facts["orphan"]:
            state("orphan")
            trouble.append(f"it shares no history with {base}")
        elif b.parent_gone:
            state("orphan")
            trouble.append(f"the branch it started from, {b.parent_gone}, no longer exists")
        if facts["equivalent"]:
            state("cherry-picked-commits")
        if facts["conflicts"]:
            state("conflicts")
            trouble.append(f"it conflicts with {base} in {plural(len(facts['conflicts']), 'file')}")
        if not facts["orphan"]:
            state("needs-rebase" if b.behind else "fast-forward")
        if b.duplicates:
            state("duplicate")
            trouble.append(f"it holds the same change as {listing(b.duplicates)}")
    if facts["empty"] or (b.how == "merged" and b.is_new):
        state("empty")
        if not b.is_new:
            trouble.append(f"its commits cancel out, so nothing differs from {base}")
    if b.gone:
        state("remote-deleted")
    if b.local_only:
        state("local-only")
    if b.unpushed:
        state("unpushed")
    if open_pr:
        state("pr-draft" if pr.get("isDraft") else "pr-open")
        if not pr.get("isDraft") and pr.get("reviewDecision") == "REVIEW_REQUIRED":
            state("pr-waiting-review")
        for code, text in pr_troubles(pr):
            state(code)
            trouble.append(f"PR #{pr['number']}: {text}")
        if b.landed and not b.is_new:
            trouble.append(f"PR #{pr['number']} is open although its work is {b.landed}")
    elif pr:
        state("pr-" + pr["state"].lower())
        if pr["state"] == "CLOSED" and not b.landed:
            trouble.append(f"PR #{pr['number']} was closed without merging")
    elif b.pr_known:
        state("no-pr")
    dead = b.age_days >= dead_days
    if b.is_stale:
        state("dead" if dead and not open_pr and not b.landed else "stale")

    # An open or draft pull request always outranks age.
    if open_pr:
        b.status = "attention" if trouble else "active"
    elif b.landed and not b.is_new:
        b.status = "merged"
    elif b.gone:
        b.status = "gone"
    elif b.is_stale:
        b.status = "dead" if dead else "stale"
    else:
        b.status = "attention" if trouble else "active"

    if b.landed and not b.is_new:
        b.signals.append(b.landed)
    elif b.is_new:
        b.signals.append("new, no commits yet")
    if pr and f"PR #{pr['number']}" not in b.landed:
        kind = "draft" if open_pr and pr.get("isDraft") else pr["state"].lower()
        other = ", but this branch has other commits" if pr["state"] == "MERGED" and not b.pr_covers else ""
        b.signals.append(f"PR #{pr['number']} {kind}{other}")
    if b.gone:
        b.signals.append("deleted on remote")
    b.signals += [t for t in trouble if not (pr and t.startswith(f"PR #{pr['number']} was closed"))]
    if b.is_stale:
        b.signals.append(f"inactive {b.age_days} days")

    if not b.landed:
        b.risks.append(plural(b.unmerged, "unmerged commit"))
    if b.unpushed:
        b.risks.append(plural(b.unpushed, "unpushed commit"))
    if b.remote and has_remote and b.landed and not b.landed_remotely:
        b.risks.append(f"merged only into your local {facts['into'].label}, which is not pushed")
    if b.outdated:
        state("not-fetched")
        b.risks.append("the remote has newer commits")
    if open_pr:
        b.risks.append("PR is still open")
    b.recommendation, b.why = advise(b, trouble, open_pr)


def listing(names: list[str]) -> str:
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def advise(b: Branch, trouble: list[str], open_pr: bool) -> tuple[str, str]:
    unique = max(0, b.unmerged - b.facts["equivalent"])
    work = f"{plural(b.unmerged, 'commit')} not in {b.base}"
    if b.facts["equivalent"]:
        work += f" ({b.facts['equivalent']} already there under another id, {unique} unique)"
    problems = sentence("; ".join(trouble)) if trouble else ""
    if open_pr:
        kind = "a draft" if b.pr.get("isDraft") else "an open"
        return "keep", f"It has {kind} pull request, #{b.pr['number']}, so its age does not matter. {problems}".strip()
    if b.is_new:
        return "keep", "You created it recently and have not committed to it yet."
    if b.status == "merged":
        if b.risks:
            return "review", f"Its work is {b.landed}, but not everything is safely on the remote: {', '.join(b.risks)}."
        text = f"Its work is {b.landed}, so deleting it loses nothing."
        return "delete", text + ("" if b.pr_known else " Pull requests were not checked.")
    if b.status == "active":
        return "keep", f"Active {ago(b.age_days)}, with {work}."
    if b.status == "attention":
        fixable = not ({"duplicate", "pr-closed", "empty", "orphan"} & set(b.states))
        return "keep" if fixable else "review", f"Active {ago(b.age_days)}, with {work}. {problems}"
    lost = "This may be the only copy." if b.unpushed or b.gone else "A copy is still on the remote." if not b.remote else ""
    reason = {"gone": f"Its remote branch was deleted, but it still has {work}.",
              "stale": f"No activity for {b.age_days} days, and it still has {work}.",
              "dead": f"Abandoned: no activity for {b.age_days} days, and it still has {work}."}[b.status]
    return "review", " ".join(filter(None, [reason, lost, problems]))


def sentence(text: str) -> str:
    return text[:1].upper() + text[1:] + "."


def ago(days: int) -> str:
    return "today" if not days else f"{plural(days, 'day')} ago"


def repo_name(git: Git) -> str:
    return Path(git.out("rev-parse", "--show-toplevel", check=False) or git.common_dir).name


# ---------------------------------------------------------- choosing a repository

HERE = Path(__file__).resolve().parent
MAX_FOLDERS = 1000


def looks_like_repo(folder: Path) -> bool:
    """A quick guess for lists of folders, from file names alone. `find_repo` asks Git."""
    try:
        return (folder / ".git").exists() or all((folder / name).exists() for name in ("HEAD", "objects", "refs"))
    except OSError:
        return False


def read_path(text: str) -> Path:
    """The existing folder that somebody typed or pasted, or an error that says what is wrong with it."""
    text = text.strip()
    if len(text) > 1 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1].strip()
    if not text:
        raise GardenerError("Enter the path of a repository, or choose a folder below.")
    if re.match(r"(https?|ssh|git)://|[\w.-]+@[\w.-]+:", text):
        raise GardenerError("This is a web address. Clone the repository to this computer first, then choose its folder.")
    if text.startswith("file://"):
        text = unquote(urlsplit(text).path)
    try:
        path = Path(text).expanduser()
        if not path.is_absolute():
            raise GardenerError(f"Use the full path, such as {Path.home() / 'my-project'}")
        path = Path(os.path.normpath(path))
        if not stat.S_ISDIR(os.stat(path).st_mode):
            raise GardenerError(f"This is a file, not a folder: {path}")
        with os.scandir(path):
            return path
    except (FileNotFoundError, NotADirectoryError):
        raise GardenerError(f"There is no such folder: {text}")
    except PermissionError:
        raise GardenerError(f"You have no permission to open this folder: {text}")
    except (OSError, ValueError, RuntimeError):
        raise GardenerError("This is not a valid path.")


def list_folders(path: Path) -> dict:
    """The folders inside a folder, repositories first. Hidden ones are left out."""
    found = []
    with os.scandir(path) as entries:
        for entry in entries:
            try:
                if not entry.name.startswith(".") and entry.is_dir():
                    found.append({"name": entry.name, "path": entry.path, "repo": looks_like_repo(Path(entry.path))})
            except OSError:
                continue
    found.sort(key=lambda f: (not f["repo"], f["name"].lower()))
    return {"path": str(path), "parent": str(path.parent) if path.parent != path else "", "repo": looks_like_repo(path),
            "folders": found[:MAX_FOLDERS], "more": max(0, len(found) - MAX_FOLDERS)}


def find_repo(text: str) -> tuple[Git | None, str, list[str]]:
    """Check a chosen path. Returns the repository, or the reason why not and the repositories meant instead."""
    path = read_path(text)
    try:
        git = Git(str(path))
    except GardenerError:
        asked = subprocess.run(["git", "-C", str(path), "rev-parse", "--git-dir"], capture_output=True, encoding="utf-8",
                               errors="replace", env={**os.environ, "LC_ALL": "C"})
        if "dubious ownership" in asked.stderr:
            raise GardenerError(f"Git does not open {path}, because it belongs to another user of this computer.")
        inside = [f["path"] for f in list_folders(path)["folders"] if f["repo"]]
        if inside:
            return None, f"{path.name or path} is not a repository, but it contains {plural(len(inside), 'repository')}. Which one?", inside[:12]
        if (path / ".git").exists():
            raise GardenerError(f"The Git data in {path} is damaged or incomplete.")
        raise GardenerError(f"This folder is not a Git repository: {path}")
    top = git.out("rev-parse", "--show-toplevel", check=False)
    if not top and git.out("rev-parse", "--is-bare-repository", check=False) != "true":
        top = str(git.common_dir.parent)                  # inside a .git folder
    if top and Path(top).resolve() != path.resolve():
        return None, f"{path.name} is a folder inside the repository {Path(top).name}.", [top]
    if not git.out("for-each-ref", "--count=1", "refs/heads", "refs/remotes"):
        raise GardenerError("This repository has no commits yet, so it has no branches to check.")
    return git, "", []


def starting_point() -> tuple[str, Path]:
    """What to suggest first: the repository around the current folder, unless that is Git Gardener itself."""
    here = Path.cwd()
    try:
        top = Path(Git(str(here)).out("rev-parse", "--show-toplevel", check=False) or here).resolve()
    except GardenerError:
        return "", here
    return ("", HERE.parent) if top == HERE else (str(top), top.parent)      # projects are often next to each other


# ------------------------------------------------------------------------ health


# A name with several copies is one branch. It takes the status of its liveliest copy.
LIVELIEST = ["protected", "attention", "active", "stale", "dead", "gone", "merged"]


@dataclass
class Limb:
    """A branch as people think of it: one name, with its local and remote copies."""
    name: str
    copies: list[Branch]
    status: str
    health: float
    advice: str


def limbs(branches: list[Branch]) -> dict[str, Limb]:
    copies: dict[str, list[Branch]] = {}
    for b in branches:
        copies.setdefault(b.name, []).append(b)
    found = {}
    for name, group in copies.items():
        newest = [b for b in group if not b.superseded] or group
        status = min((b.status for b in newest), key=LIVELIEST.index)
        advice = {b.recommendation for b in group}
        found[name] = Limb(name, group, status, min(b.health for b in newest if b.status == status),
                           "keep" if "keep" in advice else "delete" if advice == {"delete"} else "review")
    return found


def summarize(garden: Garden) -> dict:
    """The condition of the repository. Health is the average over all branches: a healthy one counts
    fully, one that needs attention counts half, and leftovers count nothing. Repairing a branch
    therefore always helps at least as much as deleting it, and deleting a healthy one never helps."""
    found = limbs(garden.branches)
    statuses = Counter(limb.status for limb in found.values())
    advice = Counter(limb.advice for limb in found.values())
    trouble = sum(1 for limb in found.values() if limb.health < 1)
    healthy = not trouble and not advice["delete"] and not advice["review"]
    if healthy:
        verdict = "Your repository is already healthy. No cleanup required."
    elif advice["delete"]:
        verdict = f"{plural(advice['delete'], 'branch')} can be removed safely."
    else:
        verdict = f"No cleanup required. {plural(trouble, 'branch')} could use a look."
    return {"health": int(100 * sum(limb.health for limb in found.values()) / max(1, len(found))),
            "healthy": healthy, "verdict": verdict, "branches": len(found), "copies": len(garden.branches),
            "local": sum(1 for b in garden.branches if not b.remote),
            "remote": sum(1 for b in garden.branches if b.remote),
            "statuses": {s: statuses[s] for s in STATUS}, "safe_to_delete": advice["delete"],
            "to_review": advice["review"]}


BIG_FILE = 5 * 1024 * 1024
CHECKUP_TIMEOUT = 60
TAG_LIMIT = 500


def checkup(git: Git, remotes: list[str]) -> dict:
    """Look at the repository around its branches. Only reads."""
    found: dict = {"bare": git.out("rev-parse", "--is-bare-repository") == "true", "problems": []}
    if not found["bare"]:
        changes = git.run("status", "--porcelain", "-z", "--no-renames", check=False, timeout=CHECKUP_TIMEOUT)
        codes = [entry[:2] for entry in changes.stdout.split("\0") if entry]
        found["working"] = None if changes.returncode else {
            "changed": sum(1 for c in codes if c != "??"), "untracked": codes.count("??")}
        ignored = git.run("ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z", check=False,
                          timeout=CHECKUP_TIMEOUT)
        found["ignored"] = ignored.stdout.count("\0")
        folder = Path(git.out("rev-parse", "--absolute-git-dir"))
        found["in_progress"] = next((name for file, name in (
            ("MERGE_HEAD", "merge"), ("rebase-merge", "rebase"), ("rebase-apply", "rebase"),
            ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert"), ("BISECT_LOG", "bisect"))
            if (folder / file).exists()), "")
    found["only_here"] = int(git.out("rev-list", "--count", "--branches", "--not", "--remotes")) if remotes else None
    tags = git.out("for-each-ref", "--sort=-creatordate", "--format=%(refname)%00%(objectname)%00%(*objectname)%00%(creatordate:unix)",
                   "refs/tags").splitlines()
    only = set(git.out("rev-list", "--tags", "--not", "--branches", "--remotes").splitlines()) if tags else set()
    found["tags"] = len(tags)
    found["tag_list"] = [{"name": ref.removeprefix("refs/tags/"), "sha": sha, "when": int(when or 0), "only": (peeled or sha) in only}
                         for ref, sha, peeled, when in (line.split("\0") for line in tags[:TAG_LIMIT])]
    found["stashes"] = len(git.out("stash", "list", check=False).splitlines())
    counts = dict(line.split(": ", 1) for line in git.out("count-objects", "-v").splitlines() if ": " in line)
    found["size"] = 1024 * (int(counts.get("size", 0)) + int(counts.get("size-pack", 0)))
    found["loose_objects"] = int(counts.get("count", 0))
    found["big_files"] = big_files(git)

    trees, now = [], {}
    for line in git.out("worktree", "list", "--porcelain").splitlines() + [""]:
        key, _, value = line.partition(" ")
        if key == "worktree":
            now = {"name": Path(value).name, "branch": "", "missing": False, "main": not trees}
            trees.append(now)
        elif key == "branch":
            now["branch"] = value.removeprefix("refs/heads/")
        elif key == "prunable":
            now["missing"] = True
    found["worktrees"] = trees

    problems = found["problems"]
    if git.out("rev-parse", "--is-shallow-repository") == "true":
        problems.append("This is a shallow clone, so older history is missing and merged branches may not be "
                        "recognised. To get all of it, run: git fetch --unshallow")
    for key in ("user.name", "user.email"):
        if not git.config_all(key):
            problems.append(f"{key} is not set, so new commits may fail or carry the wrong author.")
    lines = git.out("config", "--get-regexp", r"^branch\..*\.remote$", check=False).splitlines()
    lost = sorted(key[len("branch."):-len(".remote")] for key, _, value in (line.partition(" ") for line in lines)
                  if value not in remotes and value != "." and not re.search(r"[:/]", value))
    if lost:
        problems.append(f"{listing(lost)} {'follows' if len(lost) == 1 else 'follow'} a remote that is not set up any more.")
    return found


def big_files(git: Git) -> list[dict] | None:
    """The largest files anywhere in the history, or None when looking took too long."""
    proc = git.run("cat-file", "--batch-all-objects", "--unordered", "--buffer",
                   "--batch-check=%(objecttype) %(objectsize) %(objectsize:disk) %(objectname)", check=False,
                   timeout=CHECKUP_TIMEOUT)
    if proc.returncode:
        return None
    big = {}
    for line in proc.stdout.splitlines():
        kind, size, disk, sha = line.split()
        if kind == "blob" and int(size) >= BIG_FILE:
            big[sha] = (int(size), int(disk))
    if not big:
        return []
    named = git.run("rev-list", "--objects", "--all", check=False, timeout=CHECKUP_TIMEOUT)
    paths = {}
    for line in named.stdout.splitlines():
        sha, _, path = line.partition(" ")
        if sha in big and path:
            paths[sha] = path
    ordered = sorted(paths, key=lambda s: -big[s][0])
    return [{"path": paths[s], "size": big[s][0], "stored": big[s][1]} for s in ordered[:10]]


def suggestions(garden: Garden) -> list[dict]:
    """Everything worth acting on, most urgent first. Fixed rules decide this, so that the same
    repository always gets the same advice."""
    found, all_limbs, about = [], limbs(garden.branches), garden.checkup

    def suggest(kind, title, why, fix, effect, risk, names=(), safe=False, level="look", action=None):
        found.append({"id": kind, "level": level, "title": title, "why": why, "fix": fix, "effect": effect,
                      "risk": risk, "branches": list(names), "safe": safe, "action": action})

    def having(*states, keep_protected=False):
        return [n for n, limb in all_limbs.items() if (keep_protected or limb.status != "protected")
                and any(state in b.states for b in limb.copies if not b.superseded for state in states)]

    def count(names, one, many):
        return f"1 branch {one}" if len(names) == 1 else f"{len(names)} branches {many}"

    def group(kind, names, one, many, *rest, **options):
        if names:
            suggest(kind, count(names, one, many), *rest, names=names, **options)

    if garden.head.get("loose_commits"):
        suggest("loose-commits", f"{plural(garden.head['loose_commits'], 'commit')} on no branch",
                garden.head["message"], "Create a branch here: git switch -c my-work",
                "The commits belong to a branch again.", "None. Leaving them as they are can lose them.", level="urgent")
    elif garden.head.get("detached"):
        suggest("detached", "HEAD is detached", garden.head["message"], "Switch to a branch before you commit.",
                "New commits go to that branch.", "None.")
    if about.get("in_progress") and not garden.head.get("detached"):
        suggest("in-progress", f"A {about['in_progress']} is not finished",
                "Other Git commands can fail or give odd results until it is.",
                f"Finish it, or run: git {about['in_progress']} --abort", "The repository is back in a normal state.",
                "Aborting drops the conflicts you already resolved.", level="urgent")
    group("diverged", having("diverged", keep_protected=True), "has diverged from its remote copy", "have diverged from their remote copies",
          "Both copies have commits that the other lacks, so a plain push or pull fails.",
          "Run garden sync, or choose Sync on the branch. It merges both copies, or says why that would be wrong.", "The local copy holds all the work, ready to push.",
          "Force-pushing instead would delete the commits that exist only on the remote.", level="urgent")
    group("conflicts", having("conflicts", "pr-conflicts"), "conflicts with its base", "conflict with their base",
          "They cannot be merged as they are, and conflicts grow with time.",
          "Rebase or merge the base into the branch and resolve the files by hand. Compare lists them.",
          "The branch can be merged again.", "Resolving a file wrongly can drop someone's change, so check the result.")
    for state, one, many, why, fix in (
            ("pr-checks-failing", "has a pull request with failing checks", "have pull requests with failing checks",
             "The change is probably not ready to merge.", "Open the pull request and fix the failing checks."),
            ("pr-changes-requested", "has changes requested by a reviewer", "have changes requested by a reviewer",
             "The pull request waits for you.", "Open it and answer the review."),
            ("pr-unresolved-comments", "has unresolved review comments", "have unresolved review comments",
             "Open questions hold up the merge.", "Open the pull request and resolve them."),
            ("pr-waiting-review", "waits for a review", "wait for a review",
             "Nobody has approved it yet.", "Remind a reviewer.")):
        group(state, having(state), one, many, why, fix, "The pull request can move on.", "None.")
    safe = [n for n, limb in all_limbs.items() if limb.advice == "delete"]
    group("merged", safe, "is merged and no longer needed", "are merged and no longer needed",
          "Its work is already in the base branch." if len(safe) == 1 else "Their work is already in the base branch.",
          "Prune them.", "The names disappear. All the work stays in the base branch.",
          "Very low. Each deletion comes with a command that brings the branch back.", safe=True, level="clean",
          action={"kind": "tick", "names": safe})
    held = [n for n, limb in all_limbs.items() if limb.status == "merged" and limb.advice == "review"]
    group("merged-not-pushed", held, "is merged, but not everything is on the remote",
          "are merged, but not everything is on the remote", "Only this computer has the merged result.",
          "Push the base branch, then scan again.", "They become safe to delete.",
          "Deleting before you push leaves one copy of the work.")
    old = [n for n, limb in all_limbs.items() if limb.status in ("stale", "dead")]
    group("old", old, "is old and not merged", "are old and not merged",
          "They may hold forgotten work, or be abandoned. Only you can tell.",
          "Compare each one. Then finish it, mark it Always keep, or approve its deletion.",
          "The list shows only what matters.", "Deleting one drops the commits that are not in the base branch.",
          action={"kind": "show", "group": "dry"})
    gone = [n for n, limb in all_limbs.items() if limb.status == "gone"]
    group("gone", gone, "was deleted on the remote but is not merged", "were deleted on the remote but are not merged",
          "What is here may be the last copy of that work.",
          "Compare each one before you clean it up.", "Leftover references disappear.",
          "The commits that are not in the base branch would be lost.", action={"kind": "show", "group": "fallen"})
    twins = having("duplicate")
    group("duplicate", twins, "repeats another branch", "repeat each other",
          "The same change exists under more than one name.", "Keep one and delete the others.",
          "One branch is left for that change.", "Low while one copy stays. Do not delete all of them.")
    group("orphan", having("orphan"), "has lost the branch it came from", "have lost the branches they came from",
          "Its base is missing or unrelated, so a normal merge may bring in unexpected work.",
          "Compare it with the base before you merge or delete it.", "You know what it really contains.",
          "Merging unrelated history can add many files at once.")
    follow = having("behind-upstream", keep_protected=True)
    group("behind-upstream", follow, "is behind its remote copy", "are behind their remote copies",
          "The remote has newer commits.", "Open the branch here and choose Fast-forward.",
          "The local copy catches up.", "None. Fast-forward never drops commits.")
    behind = [n for n in having("needs-rebase") if all_limbs[n].status in ("active", "attention") and n not in having("conflicts")]
    group("behind", behind, "is behind its base", "are behind their base",
          "The longer a branch waits, the harder it is to merge.", "Rebase it, or merge the base into it.",
          "It is tested against current code.", "A rebase gives commits new ids. Avoid it on a branch that others use.", level="info")

    if about.get("only_here"):
        n = about["only_here"]
        suggest("unpushed", f"{plural(n, 'commit')} only on this computer", "If this disk fails, that work is gone.",
                "Push the branches you want to keep.", "The remote has a copy.", "None, but pushing makes the work visible to others.", level="info")
    working = about.get("working") or {}
    if working.get("changed") or working.get("untracked"):
        suggest("uncommitted", f"{plural(working['changed'] + working['untracked'], 'file')} not committed",
                f"{working['changed']} changed and {working['untracked']} untracked. Git cannot restore what it never saw.",
                "Commit or stash what you need, and add generated files to .gitignore.", "Your work is in Git's history.",
                "Git Gardener never deletes these files, because that could not be undone.", level="info")
    missing = [t["name"] for t in about.get("worktrees", []) if t["missing"]]
    if missing:
        suggest("worktrees", f"{plural(len(missing), 'worktree')} without a folder", f"The folder of {listing(missing)} no longer exists.",
                "Remove the leftover entry.", "Its branch is free to use again.", "None. No files or commits are touched.",
                safe=True, level="clean", action={"kind": "worktrees"})
    if about.get("big_files"):
        top = about["big_files"][0]
        suggest("big-files", f"{plural(len(about['big_files']), 'large file')} in the history",
                f"The largest is {top['path']} ({size_text(top['size'])}). Every clone downloads it, even if it was deleted later.",
                "Use Git LFS from now on. Removing old copies means rewriting history.", "Clones become smaller.",
                "Rewriting history changes every commit id and affects everyone. Plan it with your team.", level="info")
    for problem in about.get("problems", []):
        suggest("config", "Repository setup", problem, "Fix the setting.", "Git and this tool work as expected.", "None.")
    for s in found:
        s["commands"] = suggested_commands(garden, s, all_limbs)
    order = ["urgent", "clean", "look", "info"]
    return sorted(found, key=lambda s: order.index(s["level"]))


def suggested_commands(garden: Garden, item: dict, all_limbs: dict[str, Limb]) -> list[dict]:
    """The Git commands that carry out a suggestion, each with what it does. They are shown, never run from here."""
    found = []

    def add(command: str, does: str) -> None:
        found.append({"command": command, "does": does})

    kind = item["id"]
    fixed = {
        "loose-commits": ("git switch -c my-work", "Creates a branch at the current commit."),
        "detached": (f"git switch {shlex.quote(garden.bases[0])}", "Opens the main branch again."),
        "in-progress": ("git status", "Shows what is left to finish."),
        "unpushed": ("git push -u origin BRANCH", "Copies one branch to the remote."),
        "uncommitted": ("git status --short", "Lists the files."),
        "worktrees": ("git worktree prune --verbose", "Removes entries whose folder is gone. Touches no files."),
        "big-files": ("git lfs migrate info --everything", "Shows which file types take the space. Changes nothing."),
        "merged-not-pushed": (f"git push origin {shlex.quote(garden.bases[0])}", "Copies the merged result to the remote."),
    }
    if kind in fixed:
        add(*fixed[kind])
    for name in item["branches"][:20]:
        copies = all_limbs[name].copies
        b = next((c for c in copies if not c.remote), copies[0])
        label, base = shlex.quote(b.label), shlex.quote(b.base)
        if kind == "merged":
            for c in copies:
                add(shlex.join(["git", *delete_command(c)]),
                    "Deletes the local copy." if not c.remote else "Removes a leftover reference." if c.gone else
                    f"Deletes the copy on {c.remote}, for everyone.")
        elif kind in ("old", "gone", "duplicate", "orphan"):
            add(f"git log --oneline {base}..{label}", "Lists the commits that only this branch has. Changes nothing.")
        elif kind == "conflicts":
            add(f"git merge-tree --write-tree --name-only {base} {label}", "Tries the merge in memory and lists the conflicts.")
        elif kind == "behind":
            add(f"git rebase {base} {label}", "Replays the branch on top of its base. Its commits get new ids.")
        elif kind in ("behind-upstream", "diverged") and b.upstream_name:
            up = shlex.quote(f"{b.upstream_remote}/{b.upstream_name}")
            if kind == "diverged":
                add(f"git log --oneline --left-right {label}...{up}", "Shows which commits each copy has. Changes nothing.")
            else:
                add(f"git fetch . {up}:{label}", "Moves the local copy forward. It must not be checked out.")
        elif b.pr and kind.startswith("pr-"):
            add(f"gh pr view {b.pr['number']} --web", "Opens the pull request.")
    return found


def size_text(size: int) -> str:
    value = float(size)
    for unit in ("bytes", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


# ----------------------------------------------------------------------- display


def plural(n: int, noun: str) -> str:
    if n == 1:
        return f"1 {noun}"
    many = noun[:-1] + "ies" if noun.endswith(("ry", "py")) else noun + ("es" if noun.endswith("ch") else "s")
    return f"{n:,} {many}"


def paint(text: str, code: str) -> str:
    if not sys.stdout.isatty() or "NO_COLOR" in os.environ:
        return text
    return f"\033[{code}m{text}\033[0m"


def age_mark(b: Branch) -> str:
    return "🔴" if b.age_days >= 90 else "🟠" if b.age_days >= 60 else "🟡" if b.age_days >= 30 else "🟢"


def describe(b: Branch, width: int) -> str:
    icon, _, colour = STATUS[b.status]
    text = f"{icon} {paint(b.label.ljust(width), colour)} {age_mark(b)} {b.age_days:>4}d  " + "; ".join(b.signals)
    if b.risks:
        text += paint("  ⚠ " + ", ".join(b.risks), "31")
    return text.rstrip()


def name_width(branches: list[Branch]) -> int:
    return min(50, max((len(b.label) for b in branches), default=0))


def tree_shape(garden: Garden) -> tuple[Counter, list[str]]:
    """Group unprotected branch names by folder prefix, and list those without one."""
    names = {b.name for b in garden.branches if not b.protected}
    groups = Counter(n.split("/", 1)[0] + "/" for n in names if "/" in n)
    return groups, sorted(n for n in names if "/" not in n)


def print_garden(garden: Garden) -> None:
    print(paint(f"\n🌱 Git Gardener: {garden.repo}", "1"))
    print(f"   Base: {', '.join(garden.bases)}  |  Stale after {garden.stale_days} days, "
          f"dead after {garden.dead_days}")
    facts = summarize(garden)
    print(f"   Health: {facts['health']} of 100. {facts['verdict']}")
    if garden.head.get("detached"):
        print(paint(f"\n⚠ {garden.head['message']}", "33"))
    width = name_width(garden.branches)
    for status, (icon, title, _) in STATUS.items():
        group = [b for b in garden.branches if b.status == status]
        if group:
            print(paint(f"\n{icon} {title}: {len(group)}", "1"))
            for b in group:
                print("   " + describe(b, width))
    groups, loose = tree_shape(garden)
    if groups or loose:
        parts = [f"{prefix} {n}" for prefix, n in groups.most_common()]
        if loose:
            parts.append(f"no prefix {len(loose)}")
        print(paint("\n🌱 Tree shape: ", "1") + "  |  ".join(parts))
    print_warnings(garden)


def print_tree(garden: Garden) -> None:
    """The branches as a tree: the newest at the top, the main branch as the trunk."""
    facts, found = summarize(garden), limbs(garden.branches)
    health = facts["health"]
    bar = "█" * round(health / 5) + "░" * (20 - round(health / 5))
    print(paint(f"\n🌳 {garden.repo}", "1") + f"   health {health} of 100  "
          + paint(bar, "32" if health >= 70 else "33" if health >= 40 else "31") + "\n│")
    found.pop(garden.bases[0], None)
    width = min(40, max(map(len, found), default=0))
    room = shutil.get_terminal_size().columns - width - 11 if sys.stdout.isatty() else None
    for limb in sorted(found.values(), key=lambda l: -max(b.last_activity for b in l.copies)):
        icon, _, colour = STATUS[limb.status]
        lead = next(b for b in limb.copies if b.status == limb.status)
        notes = ["safe to delete"] if limb.advice == "delete" else []
        text = "; ".join([*notes, *lead.signals]) or f"active {ago(lead.age_days)}"
        if room and len(text) > room:
            text = text[:max(1, room - 1)] + "…"
        print(f"├── {icon} {paint(limb.name.ljust(width), colour)}  {text}".rstrip())
    print(f"│\n┴ {paint(garden.bases[0], '1')}\n\n{facts['verdict']}")
    print_warnings(garden)


def print_why(garden: Garden, wanted: str) -> None:
    """Everything that led to the advice for one branch."""
    match = next((b for b in garden.branches if b.label == wanted), None) or next(
        (b for b in garden.branches if b.name == wanted), None)
    if match is None:
        close = difflib.get_close_matches(wanted, sorted({b.name for b in garden.branches}), 2)
        raise GardenerError(f"Branch not found: {wanted}." + (f" Did you mean {' or '.join(close)}?" if close else ""))
    limb = limbs(garden.branches)[match.name]
    icon, title, colour = STATUS[limb.status]
    advice = {"keep": "Keep it", "review": "Review it", "delete": "Safe to delete"}[limb.advice]
    print(paint(f"\n{icon} {limb.name}: {advice}", f"1;{colour}") + f"\n   {title}")
    same: dict[tuple, list[Branch]] = {}             # copies with the same story are told once
    for b in limb.copies:
        same.setdefault((b.sha, b.why, *b.risks), []).append(b)
    for b, *others in same.values():
        print(paint("\n" + " and ".join(c.label for c in [b, *others]), "1") + f"  {b.sha[:10]}\n   {b.why}")
        facts = [("Last activity", f"{ago(b.age_days)}, last commit by {b.author}")]
        if not b.protected:
            facts.append((f"Against {b.base}", f"{plural(b.ahead, 'commit')} ahead, {b.behind} behind"))
        if b.landed:
            facts.append(("How it landed", b.landed))
        if b.facts.get("conflicts"):
            facts.append(("Conflicts in", listing(b.facts["conflicts"])))
        if b.pr:
            facts.append(("Pull request", f"#{b.pr['number']}, {b.pr['state'].lower()}  {b.pr.get('url') or ''}".rstrip()))
        if b.duplicates:
            facts.append(("Same change as", listing(b.duplicates)))
        if b.risks and not b.protected:
            facts.append(("Deleting it", "needs your approval: " + ", ".join(b.risks)))
        for name, value in facts:
            print(f"   {name + ':':<22} {value}")
    lead = next((b for b in limb.copies if not b.remote), limb.copies[0])
    label, base = shlex.quote(lead.label), shlex.quote(lead.base)
    steps = [f"See its commits:  git log --oneline {base}..{label}"] if lead.ahead and not lead.protected else []
    if {"diverged", "behind-upstream"} & set(lead.states):
        steps.append(f"Sync both copies: garden sync {label}")
    if limb.advice != "keep":
        steps.append(f"Delete it:        garden clean {label}" + (f" --approve {label}" if lead.risks else ""))
    if steps:
        print("\n   ".join([paint("\nNext", "1"), *steps]))


def check_health(garden: Garden, least: int) -> int:
    """For scripts and CI: 0 when the repository is healthy enough, otherwise 1."""
    facts = summarize(garden)
    good = facts["health"] >= least
    print(f"{'✅' if good else '❌'} {garden.repo}: health {facts['health']} of 100, at least {least} needed.")
    if not good:
        for s in suggestions(garden):
            if s["level"] != "info":
                print(f"   - {s['title']}: {listing(s['branches']) or s['why']}")
    print_warnings(garden)
    return 0 if good else 1


def print_warnings(garden: Garden) -> None:
    for warning in garden.warnings:
        print(paint(f"\n⚠ {warning}", "33"))


# ---------------------------------------------------------------------- cleaning


def parse_selection(text: str, branches: list[Branch]) -> list[Branch]:
    """Read '1,3-5', 'safe', 'all' or a mix of them."""
    chosen: set[int] = set()
    for part in text.replace(",", " ").split():
        if part.lower() == "all":
            chosen.update(range(len(branches)))
        elif part.lower() == "safe":
            chosen.update(i for i, b in enumerate(branches) if b.status == "merged" and not b.risks)
        else:
            first, _, last = part.partition("-")
            try:
                low, high = int(first), int(last or first)
            except ValueError:
                raise GardenerError(f"'{part}' is not a number, a range, 'safe' or 'all'.")
            if not 1 <= low <= high <= len(branches):
                raise GardenerError(f"'{part}' is outside 1-{len(branches)}.")
            chosen.update(range(low - 1, high))
    return [branches[i] for i in sorted(chosen)]


def select_branches(garden: Garden, args, interactive: bool) -> list[Branch]:
    by_label = {b.label: b for b in garden.branches}
    named = []
    for name in args.branches:
        if name not in by_label:
            raise GardenerError(f"Branch not found: {name}")
        if by_label[name].protected:
            raise GardenerError(f"'{name}' is protected ({by_label[name].protected}) and will not be deleted.")
        named.append(by_label[name])
    in_scope = [b for b in garden.branches if not b.protected
                and (args.scope == "all" or (b.remote is None) == (args.scope == "local"))]
    if named or args.merged or args.stale or args.gone:
        picked = [b for b in in_scope if (args.merged and b.status == "merged")
                  or (args.stale and b.is_stale)
                  or (args.gone and (b.gone or (b.pr and b.pr["state"] != "OPEN")))]
        return list({b.ref: b for b in named + picked}.values())
    if not interactive:
        raise GardenerError("Choose what to clean: --merged, --stale, --gone or branch names.")
    if all(b.status in ("active", "attention") for b in in_scope):
        return []                             # name a branch to delete one that is still in use
    in_scope.sort(key=lambda b: (["merged", "gone", "dead", "stale", "attention", "active"].index(b.status), b.label))
    width = name_width(in_scope)
    print(paint("\n✂️  Choose branches to prune", "1"))
    for i, b in enumerate(in_scope, 1):
        print(f"  {i:>3}. {describe(b, width)}")
    while True:
        answer = input("\nNumbers (1,3-5), 'safe' for merged ones, 'all', or Enter to cancel: ")
        try:
            return parse_selection(answer, in_scope)
        except GardenerError as error:
            print(error)


def print_plan(selected: list[Branch], approved: set[str]) -> None:
    print(paint("\n🔍 Dry run: nothing has been deleted", "1"))
    ready = [b for b in selected if not b.risks or b.label in approved]
    waiting = [b for b in selected if b not in ready]
    width = name_width(selected)
    if ready:
        print(f"\n  Would delete {plural(len(ready), 'branch')}:")
        for b in ready:
            print(f"    ✂️  {b.label.ljust(width)}  {b.sha[:10]}  {where(b)}")
    if waiting:
        print("\n  Needs your approval, one by one:")
        for b in waiting:
            print(f"    ⚠  {b.label.ljust(width)}  {b.sha[:10]}  {where(b)}  {', '.join(b.risks)}")


def where(b: Branch) -> str:
    if not b.remote:
        return "local"
    return "local copy of a deleted remote branch" if b.gone else f"REMOTE '{b.remote}', affects everyone"


def delete_command(b: Branch) -> list[str]:
    if b.remote is None:
        return ["branch", "-D", "--", b.name]
    if b.gone:
        return ["update-ref", "-d", b.ref, b.sha]
    # The lease makes the server refuse if somebody pushed after the scan.
    return ["push", f"--force-with-lease=refs/heads/{b.name}:{b.sha}", b.remote, f":refs/heads/{b.name}"]


def delete_branch(git: Git, b: Branch) -> str:
    """Delete one branch and return an error message, or '' when it worked."""
    if b.protected:
        return "protected"
    if git.sha(b.ref) != b.sha:
        return "it changed after the scan; scan again"
    proc = git.run(*delete_command(b), check=False, timeout=NETWORK_TIMEOUT)
    if proc.returncode == 0:
        return ""
    lines = [line.strip() for line in proc.stderr.splitlines() if line.strip()]
    return next((line for line in lines if "rejected" in line), lines[0] if lines else "unknown error")


def restore_command(b: Branch) -> str:
    if b.remote is None:
        return f"git branch {shlex.quote(b.name)} {b.sha}"
    if b.gone:
        return f"git update-ref {shlex.quote(b.ref)} {b.sha}"
    return f"git push {shlex.quote(b.remote)} {shlex.quote(b.sha + ':refs/heads/' + b.name)}"


def prune(git: Git, garden: Garden, ready: list[Branch], kept: list, approved=()):
    """Save the state before, delete the branches in `ready`, and return (results, session)."""
    session = begin_session(git, "cleanup", garden, approved)
    results = []
    for b in ready:
        error = delete_branch(git, b)
        results.append((b, "failed" if error else "deleted", error))
        session["actions"].append({"branch": b.label, "sha": b.sha, "command": shlex.join(["git", *delete_command(b)]),
                                   "outcome": results[-1][1], "detail": error,
                                   "restore": None if error else restore_command(b),
                                   "ref": b.ref, "name": b.name, "remote": b.remote, "gone": b.gone,
                                   "upstream": [b.upstream_remote, b.upstream_name]})
    session["actions"] += [{"branch": b.label, "sha": b.sha, "command": None, "outcome": outcome, "detail": detail,
                            "restore": None} for b, outcome, detail in kept]
    save_session(git, session)
    return results + list(kept), session


def report_path(git: Git, session: dict) -> Path:
    path = git.common_dir / "gardener" / f"cleanup-{session['id']}.md"
    path.parent.mkdir(exist_ok=True)
    return path


def clean(git: Git, garden: Garden, args, options: dict) -> int:
    interactive = sys.stdin.isatty()
    print_warnings(garden)
    unknown = set(args.approve) - {b.label for b in garden.branches}
    if unknown:
        raise GardenerError(f"Branch not found in --approve: {', '.join(sorted(unknown))}")
    selected = select_branches(garden, args, interactive)
    if not selected:
        print(f"\n🌳 Nothing to prune. {summarize(garden)['verdict']}")
        hint_remote(garden, args)
        return 0

    approved = set(args.approve)
    print_plan(selected, approved)
    hint_remote(garden, args)
    if args.dry_run:
        return 0

    if interactive:
        for b in selected:
            if b.risks and b.label not in approved:
                print(f"\n⚠  {b.label}: {', '.join(b.risks)}. Deleting it can lose this work.")
                if input("   Type the branch name to approve, or Enter to keep it: ").strip() == b.label:
                    approved.add(b.label)
    ready = [b for b in selected if not b.risks or b.label in approved]
    results = [(b, "kept", "not approved: " + ", ".join(b.risks)) for b in selected if b not in ready]
    if not ready:
        print("\nNothing deleted: every selected branch needs approval (--approve BRANCH).")
        return 0
    if not args.yes:
        if not interactive:
            print("\nNothing deleted. Add --yes to delete the branches listed above.")
            return 0
        remote_count = sum(1 for b in ready if b.remote and not b.gone)
        extra = f" ({remote_count} on a remote)" if remote_count else ""
        if input(f"\nType 'delete' to remove {plural(len(ready), 'branch')}{extra}: ").strip() != "delete":
            print("Cancelled. Nothing deleted.")
            return 0

    print()
    results, session = prune(git, garden, ready, results, approved)
    for b, outcome, error in results:
        if outcome != "kept":
            print(f"  ❌ {b.label}: {error}" if error else f"  ✂️  {b.label} deleted")
    totals = Counter(outcome for _, outcome, _ in results)
    print(f"\n🌳 {totals['deleted']} deleted, {totals['kept']} kept, {totals['failed']} failed")
    path = Path(args.report) if args.report else report_path(git, session)
    write_report(path, garden, results)       # before the check, so the restore commands are safe on disk
    print(f"📋 Report with restore commands: {path}", flush=True)
    check = finish_session(git, session, garden, results, scan(git, **options))
    write_report(path, garden, results, check)
    print_check(check)
    if check["result"] == "failed":
        return 1
    return 1 if totals["failed"] else 0


def print_check(check: dict) -> None:
    print(paint("\n🔎 Checked with a fresh scan", "1"))
    for c in check["checks"]:
        print(f"   {'✅' if c['ok'] else '❔' if c['ok'] is None else '❌'} {c['name']}. {c['detail']}")
    print(f"   Branches: {check['branches_before']} → {check['branches_after']}")
    print(f"   Health:   {check['health_before']} → {check['health_after']}"
          + ("" if check["improvement"] is not None else "  (not confirmed)"))
    for issue in check["new_issues"]:
        print(paint(f"   ⚠ New: {issue}", "33"))
    print(f"   {check['verdict']}")


def hint_remote(garden: Garden, args) -> None:
    if args.scope == "local":
        n = sum(1 for b in garden.branches if b.remote and b.status == "merged")
        if n:
            print(f"\nℹ  {plural(n, 'merged remote branch')} not included. Add --scope all to include remotes.")


# ----------------------------------------------------------- verifying and history


HISTORY_LIMIT = 200


def snapshot(garden: Garden) -> dict:
    """What a history entry remembers about a scan."""
    return {**summarize(garden), "branch_list": [
        {"branch": b.label, "ref": b.ref, "sha": b.sha, "status": b.status,
         "recommendation": b.recommendation, "why": b.why} for b in garden.branches]}


def history_folder(git: Git) -> Path:
    return git.common_dir / "gardener" / "history"


def save_session(git: Git, session: dict) -> None:
    path = history_folder(git) / f"{session['id']}.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".tmp")
        partial.write_text(json.dumps(session, ensure_ascii=False), encoding="utf-8")
        partial.replace(path)
    except OSError as error:
        raise GardenerError(f"Could not save the history: {error}")


def begin_session(git: Git, kind: str, garden: Garden, approved=()) -> dict:
    """Save the state before a change. If this fails, the change must not start."""
    now = datetime.now().astimezone()
    session = {"id": f"{now:%Y%m%d-%H%M%S-%f}", "kind": kind, "started": now.isoformat(timespec="seconds"),
               "before": snapshot(garden), "approved": sorted(approved), "actions": [], "after": None,
               "verification": None}
    save_session(git, session)
    return session


def record_scan(git: Git, garden: Garden) -> None:
    """Remember the result of a scan, unless nothing changed since the last one."""
    facts = summarize(garden)
    entry = {k: facts[k] for k in ("health", "branches", "safe_to_delete", "to_review", "statuses")}
    path = git.common_dir / "gardener" / "scans.json"
    try:
        past = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        if past and {k: past[-1].get(k) for k in entry} == entry:
            return
        path.parent.mkdir(exist_ok=True)
        when = datetime.now().astimezone().isoformat(timespec="seconds")
        path.write_text(json.dumps((past + [{"when": when, **entry}])[-HISTORY_LIMIT:]), encoding="utf-8")
    except (OSError, ValueError, AttributeError, TypeError):
        pass                                  # the scan itself is still good


def read_history(git: Git) -> dict:
    sessions = []
    for path in sorted(history_folder(git).glob("*.json"), reverse=True)[:HISTORY_LIMIT]:
        try:
            s = json.loads(path.read_text(encoding="utf-8"))
            check = s["verification"] or {}
            sessions.append({
                "id": s["id"], "kind": s["kind"], "started": s["started"], "result": check.get("result", "unfinished"),
                "before": s["before"]["health"], "after": s["after"]["health"] if s["after"] else None,
                "outcomes": dict(Counter(a["outcome"] for a in s["actions"]))})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    try:
        scans = json.loads((git.common_dir / "gardener" / "scans.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        scans = []
    return {"sessions": sessions, "scans": scans}


def read_session(git: Git, name: str) -> dict:
    if not re.fullmatch(r"[0-9-]{10,40}", name):
        raise GardenerError("There is no such entry in the history.")
    try:
        return json.loads((history_folder(git) / f"{name}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise GardenerError("There is no such entry in the history.")


def verify(git: Git, before: Garden, results: list, after: Garden, expect: dict | None = None, restored=()) -> dict:
    """Compare a fresh scan with the one from before the change, trusting nothing the change reported.

    `results` lists (branch, outcome, detail), `expect` what an action should have changed,
    and `restored` the branches that an undo brought back. Each check ends as True, False, or None for 'could not tell'.
    """
    checks = []

    def check(name: str, ok: bool | None, detail: str) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})

    deleted = [b for b, outcome, _ in results if outcome == "deleted"]
    now = {b.ref: b for b in after.branches}
    if deleted:
        on_remote = [b for b in deleted if b.remote and not b.gone]
        left = [b.label for b in deleted if b.ref in now or git.sha(b.ref)]
        left += [f"{b.label} on the server" for b in on_remote if b.name in after.heads.get(b.remote, ())]
        unknown = [b.label for b in on_remote if b.remote not in after.heads]
        if left:
            check("Deleted branches are gone", False, f"Still there: {listing(left)}.")
        elif unknown:
            check("Deleted branches are gone", None, f"The remote could not be asked about {listing(unknown)}.")
        else:
            check("Deleted branches are gone", True, f"{plural(len(deleted), 'copy')} checked"
                  + (", on the remote too." if on_remote else "."))
        tracking = [b for b in deleted if b.remote]
        if tracking:
            stuck = [b.label for b in tracking if git.sha(b.ref)]
            check("Remote-tracking references are pruned", not stuck,
                  f"Still there: {listing(stuck)}." if stuck else f"{plural(len(tracking), 'reference')} checked.")

    if expect:
        wrong = [ref.split("/", 2)[2] for ref, sha in expect.items() if git.sha(ref) != sha]
        check("The change took effect", not wrong, f"Not as planned: {listing(wrong)}." if wrong else
              f"{plural(len(expect), 'reference')} checked.")
    pushed = [b for b in restored if b.remote and not b.gone]
    if pushed:
        absent = [b.label for b in pushed if b.remote in after.heads and after.heads[b.remote].get(b.name) != b.sha]
        unknown = [b.label for b in pushed if b.remote not in after.heads]
        check("The remote has its branches again", False if absent else None if unknown else True,
              f"Not there: {listing(absent)}." if absent else f"The remote could not be asked about {listing(unknown)}."
              if unknown else f"{plural(len(pushed), 'branch')} checked.")
    gone = {b.ref for b in deleted} | set(expect or {})
    others = [b for b in before.branches if b.ref not in gone]
    guarded = [b for b in others if b.protected]
    broken = [b.label for b in guarded if b.ref not in now or (now[b.ref].sha != b.sha and git.run(
        "merge-base", "--is-ancestor", b.sha, now[b.ref].sha, check=False).returncode)]
    check("Protected branches are intact", not broken,
          f"Missing or rewritten: {listing(broken)}." if broken else f"{plural(len(guarded), 'copy')} checked.")
    missing = [b.label for b in others if b.ref not in now]
    check("No other branch disappeared", not missing,
          f"Missing: {listing(missing)}." if missing else f"{plural(len(others), 'copy')} still here.")
    proc = git.run("rev-list", "--count", "--stdin", check=False, stdin="\n".join(
        [*{b.sha for b in others}, "--not", "--branches", "--remotes", "--tags", "HEAD"]) + "\n")
    lost = int(proc.stdout) if proc.returncode == 0 else None
    check("No commit of a kept branch was lost", None if lost is None else not lost,
          "Git could not compare the history." if lost is None else
          f"{plural(lost, 'commit')} can no longer be reached." if lost else "All of them can still be reached.")

    old, new = limbs(before.branches), limbs(after.branches)
    issues = [f"{name}: {STATUS[limb.status][1]}" for name, limb in new.items()
              if limb.health < (old[name].health if name in old else 1) and name not in {b.name for b in restored}]
    first, last = summarize(before), summarize(after)
    results_seen = [c["ok"] for c in checks]
    result = "failed" if False in results_seen else "unsure" if None in results_seen else "confirmed"
    outcomes = Counter(outcome for _, outcome, _ in results)
    return {
        "result": result, "checks": checks, "new_issues": issues,
        "deleted": outcomes["deleted"], "failed": outcomes["failed"], "skipped": outcomes["kept"],
        "branches_before": first["branches"], "branches_after": last["branches"],
        "copies_before": first["copies"], "copies_after": last["copies"],
        "statuses_before": first["statuses"], "statuses_after": last["statuses"],
        "health_before": first["health"], "health_after": last["health"],
        # An improvement counts only when the fresh scan confirms the cleanup.
        "improvement": last["health"] - first["health"] if result == "confirmed" else None,
        "remaining": {"safe_to_delete": last["safe_to_delete"], "to_review": last["to_review"]},
        "verdict": last["verdict"],
    }


def finish_session(git: Git, session: dict, before: Garden, results: list, after: Garden,
                   expect: dict | None = None, restored=()) -> dict:
    session["after"] = snapshot(after)
    session["verification"] = verify(git, before, results, after, expect, restored)
    session["finished"] = datetime.now().astimezone().isoformat(timespec="seconds")
    save_session(git, session)
    return session["verification"]


# ------------------------------------------------------------------------- undo


def deleted_by(session: dict) -> list[Branch]:
    """The branches that a cleanup deleted, as its history entry describes them."""
    found = []
    for a in session["actions"]:
        if a["outcome"] != "deleted":
            continue
        try:
            place = f"refs/remotes/{a['remote']}/" if a["remote"] else "refs/heads/"
            if a["ref"] != place + a["name"] or not re.fullmatch(r"[0-9a-f]{40,64}", a["sha"]):
                raise ValueError
            up_remote, up_name = a["upstream"]
        except (KeyError, ValueError, TypeError):
            raise GardenerError(f"The entry {session['id']} cannot be undone automatically. "
                                f"Its undo commands are in: garden history {session['id']}")
        found.append(Branch(ref=a["ref"], name=a["name"], sha=a["sha"], last_commit=0, author="", remote=a["remote"],
                            upstream_remote=up_remote, upstream_name=up_name, label=a["branch"], gone=a["gone"]))
    return found


def why_not_back(git: Git, garden: Garden, b: Branch) -> str | None:
    """'' when the branch can come back, None when it already is, or what is in the way."""
    on_server = b.remote and not b.gone
    if on_server and b.remote not in garden.heads:
        return f"'{b.remote}' could not be asked"
    now = garden.heads[b.remote].get(b.name) if on_server else git.sha(b.ref)
    if now == b.sha:
        return None
    if now:
        return "another branch has this name now"
    # Being able to name a commit is not enough: its whole history and all files must still be here.
    if git.run("rev-list", "--objects", "--quiet", b.sha, "--not", "--all", check=False).returncode:
        return "Git has already cleared out its commits"
    return ""


def restore_branch(git: Git, b: Branch) -> str:
    """Bring one branch back and return an error message, or ''. It never replaces an existing branch."""
    if b.remote is None:
        command = ["branch", "--no-track", "--", b.name, b.sha]
    elif b.gone:
        command = ["update-ref", b.ref, b.sha, "0" * len(b.sha)]
    else:
        # The empty lease makes the server refuse if the branch exists by now.
        command = ["push", f"--force-with-lease=refs/heads/{b.name}:", b.remote, f"{b.sha}:refs/heads/{b.name}"]
    proc = git.run(*command, check=False, timeout=NETWORK_TIMEOUT)
    if proc.returncode:
        lines = [line.strip() for line in proc.stderr.splitlines() if line.strip()]
        return next((line for line in lines if "rejected" in line), lines[0] if lines else "unknown error")
    if b.remote is None and b.upstream_remote and b.upstream_name:
        git.run("config", "--local", f"branch.{b.name}.remote", b.upstream_remote, check=False)
        git.run("config", "--local", f"branch.{b.name}.merge", f"refs/heads/{b.upstream_name}", check=False)
    return ""


def undo(git: Git, args, options: dict) -> int:
    """Bring back what a cleanup deleted: the given one, or the latest that still has something missing."""
    garden = scan(git, **options)
    print_warnings(garden)
    names = [args.id] if args.id else [s["id"] for s in read_history(git)["sessions"] if s["kind"] == "cleanup"]
    session, ready, blocked = None, [], []
    for name in names:
        session = read_session(git, name)
        if session["kind"] != "cleanup":
            raise GardenerError(f"Only cleanups can be undone here. For this {session['kind']}, see: garden history {name}")
        states = [(b, why_not_back(git, garden, b)) for b in deleted_by(session)]
        ready, blocked = [b for b, why in states if why == ""], [(b, why) for b, why in states if why]
        if ready or blocked:
            break
    if not ready and not blocked:
        print("Nothing to undo: no deleted branch is missing.")
        return 0

    print(paint(f"\n↩️  Undo the cleanup of {session['started'].replace('T', ' ')[:16]}", "1"))
    here, server = [b for b in ready if not b.remote or b.gone], [b for b in ready if b.remote and not b.gone]
    width = name_width([*ready, *(b for b, _ in blocked)])
    for title, group in (("Can come back on this computer", here), ("Can be pushed back to the remote, for everyone", server)):
        if group:
            print(f"\n  {title}:")
            for b in group:
                print(f"    🌱 {b.label.ljust(width)}  {b.sha[:10]}")
    if blocked:
        print("\n  Cannot come back:")
        for b, why in blocked:
            print(f"    ⚠  {b.label.ljust(width)}  {b.sha[:10]}  {why}")
    if args.dry_run or not ready:
        print("\nNothing was changed.")
        return 0 if ready else 1

    chosen = []
    if args.yes:
        chosen = here + (server if args.remote else [])
        if server and not args.remote:
            print("\nℹ  The remote is left alone. Add --remote to push its branches back.")
    elif not sys.stdin.isatty():
        print("\nNothing was changed. Add --yes to bring these branches back.")
        return 0
    else:
        def agreed(question: str) -> bool:
            return input(f"\n{question} [y/N]: ").strip().lower() in ("y", "yes")
        if here and agreed(f"Bring back {plural(len(here), 'branch')} on this computer?"):
            chosen += here
        if server and agreed(f"Push {plural(len(server), 'branch')} back to {listing(sorted({b.remote for b in server}))}?"):
            chosen += server
    if not chosen:
        print("Nothing was changed.")
        return 0

    entry, back = begin_session(git, "undo", garden), []
    print()
    for b in chosen:
        error = restore_branch(git, b)
        if not error:
            back.append(b)
        print(f"  ❌ {b.label}: {error}" if error else f"  🌱 {b.label} is back")
        entry["actions"].append({"branch": b.label, "sha": b.sha, "command": restore_command(b), "detail": error,
                                 "outcome": "failed" if error else "restored", "restore": None})
    save_session(git, entry)
    check = finish_session(git, entry, garden, [], scan(git, **options), {b.ref: b.sha for b in back}, back)
    print_check(check)
    return 1 if len(back) < len(chosen) or check["result"] == "failed" else 0


# ---------------------------------------------------------------- branch actions


NO_HOOKS = ["-c", f"core.hooksPath={os.devnull}"]
DIFF_LIMIT = 100_000


def compare_branch(git: Git, b: Branch) -> dict:
    """The commits and changes that a branch adds to its base. Only reads."""
    base, fork = b.facts["base"].sha, b.facts["fork"] or b.facts["base"].sha
    commits = []
    for line in git.out("log", "--format=%h%x00%s%x00%an%x00%cI", "--max-count=50", f"{base}..{b.sha}").splitlines():
        short, subject, author, when = line.split("\0")
        commits.append({"sha": short, "subject": subject, "author": author, "when": when})
    files = []
    for line in git.out("diff", "--no-ext-diff", "--no-renames", "--numstat", "-z", fork, b.sha).split("\0"):
        if line:
            added, removed, path = line.split("\t", 2)
            files.append({"path": path, "added": added, "removed": removed})
    text = git.out("diff", "--no-ext-diff", "--no-textconv", "--no-color", fork, b.sha)
    return {"branch": b.label, "base": b.base, "ahead": b.ahead, "behind": b.behind, "commits": commits,
            "files": files[:200], "file_count": len(files), "conflicts": b.facts["conflicts"],
            "diff": text[:DIFF_LIMIT], "cut": len(text) > DIFF_LIMIT}


def open_folder(git: Git, ref: str) -> str:
    """The folder where a worktree has this branch open, or ''."""
    folder = ""
    for line in git.out("worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            folder = line[len("worktree "):]
        elif line == f"branch {ref}":
            return folder
    return ""


def bad_name(git: Git, garden: Garden, name: str) -> str:
    """Why a new local branch cannot have this name, or ''."""
    if not name or git.run("check-ref-format", "--branch", name, check=False).returncode:
        return "Git does not allow this branch name."
    # Git keeps names as folders, so `a` and `a/b` cannot both exist.
    taken = next((b.name for b in garden.branches if not b.remote and (
        b.name == name or b.name.startswith(name + "/") or name.startswith(b.name + "/"))), "")
    return f"The name clashes with {taken}." if taken else ""


def find_worktree(git: Git, name: str) -> str:
    """The folder of a linked worktree with this name. The main folder never matches."""
    folders = [line[len("worktree "):] for line in git.out("worktree", "list", "--porcelain").splitlines()
               if line.startswith("worktree ")][1:]
    matches = [f for f in folders if Path(f).name == name]
    return matches[0] if len(matches) == 1 else ""


def merge_conflicts(git: Git, ours: str, theirs: str) -> list[str]:
    """The files that would conflict in a merge. Only reads: the trial result goes to a temporary folder."""
    with tempfile.TemporaryDirectory(prefix="git-gardener-") as scratch:
        aside = git.with_env(GIT_OBJECT_DIRECTORY=scratch, GIT_ALTERNATE_OBJECT_DIRECTORIES=str(git.common_dir / "objects"))
        proc = aside.run("merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", ours, theirs, check=False)
    if proc.returncode not in (0, 1):
        raise GardenerError(f"The merge could not be tried: {last_line(proc.stderr)}")
    return sorted(set(proc.stdout.split("\0")[1:]) - {""}) if proc.returncode else []


def rewritten_side(git: Git, b: Branch, up: str) -> str:
    """Which copy of a diverged branch was rewritten, by a rebase, an amend or a reset: 'here', 'remote', 'one' when
    only the contents show it, or ''. Merging such copies would bring back commits that somebody removed."""
    def only(new: str, old: str) -> set[str]:
        return set(git.out("rev-list", f"{old}..{new}").splitlines())

    def seen(ref: str) -> set[str]:
        return set(git.out("log", "--walk-reflogs", "--format=%H", ref, "--", check=False).splitlines())

    def changes(new: str, old: str) -> set[str]:
        return {mark for _, mark in patches(git, "log", "-p", "--no-merges", LOG_FORMAT, *DIFF, f"{old}..{new}") if mark}

    if only(up, b.sha) & seen(b.ref):
        return "here"                                     # this copy once held what only the remote has now
    if only(b.sha, up) & seen(f"refs/remotes/{b.upstream_remote}/{b.upstream_name}"):
        return "remote"
    mine, theirs = changes(b.sha, up), changes(up, b.sha)
    return "one" if mine and theirs and (mine <= theirs or theirs <= mine) else ""


def push_target(b: Branch) -> str:
    """The remote and branch names for a `git push` of a local branch to its own remote copy."""
    return shlex.join([b.upstream_remote, b.name if b.name == b.upstream_name else f"{b.name}:{b.upstream_name}"])


def plan_sync(git: Git, b: Branch) -> tuple[list[str], str, str, str]:
    """How to bring a local branch and its remote copy together: (commands, effect, risk, blocked)."""
    if b.remote or not b.upstream_name or b.gone:
        return [], "", "", "Only a local branch with a copy on a remote can be synced."
    label, name = f"{b.upstream_remote}/{b.upstream_name}", shlex.quote(b.name)
    up = git.sha(f"refs/remotes/{label}")
    commands = [f"git switch {name}", f"git merge {shlex.quote(label)}"]
    if not up or not b.upstream_behind:
        return commands, "", "", "The remote has nothing that is missing here."
    if not b.upstream_ahead:
        return (commands, f"Moves the local copy forward by {plural(b.upstream_behind, 'commit')}.",
                "None. Fast-forward never drops commits.", "")
    effect = (f"Merges {plural(b.upstream_behind, 'commit')} from {label} with your {plural(b.upstream_ahead, 'commit')}. "
              "Nothing is pushed.")
    risk = "Low. Both sides are kept, but check that the combined result works."
    side = rewritten_side(git, b, up)
    if side:                                              # do not offer a merge that would do harm
        commands = [f"git log --oneline --left-right {name}...{shlex.quote(label)}"]
        effect = f"Your copy and {label} both have commits that the other lacks. The command lists them."
        risk = "A merge would bring back commits that were removed on purpose."
    if side == "here":
        known = f"--force-with-lease={shlex.quote(b.upstream_name)}:{up}"
        blocked = (f"You rewrote it here, by a rebase, amend or reset, and {label} still has older commits. A merge would bring them "
                   f"back. If the remote has nothing that you need, run: git push {known} {push_target(b)}")
    elif side == "remote":
        blocked = (f"{label} was rewritten by a force-push, and your copy still has older commits. A merge would bring them back. "
                   f"Keep a backup with: git branch {shlex.quote('backup/' + b.name)} {name}   "
                   f"Then take over the new version by hand.")
    elif side:
        blocked = ("Both copies have the same changes under different commit ids, so one of them was rebased. A merge would "
                   "double those commits. Decide by hand which copy to keep.")
    else:
        files = merge_conflicts(git, b.sha, up)
        blocked = f"Both sides changed {listing(files)} differently. Merge it by hand: {' && '.join(commands)}" if files else ""
    return commands, effect, risk, blocked


def plan_action(git: Git, garden: Garden, kind: str, b: Branch | None, extra: dict | None = None) -> dict:
    """Say what an action would do. `blocked` explains why it cannot run now."""
    extra = extra or {}
    def plan(title, commands, effect, risk, blocked=""):
        return {"kind": kind, "title": title, "commands": commands, "effect": effect, "risk": risk, "blocked": blocked}

    if kind == "worktrees":
        listed = git.run("worktree", "prune", "--dry-run", "--verbose", check=False)
        lines = (listed.stdout + listed.stderr).strip().splitlines()
        return plan("Remove leftover worktree entries", ["git worktree prune"],
                    f"Removes {plural(len(lines), 'entry')} whose folder no longer exists.", "None. No files or commits are touched.",
                    "" if lines else "There is nothing to remove.")
    if kind == "worktree":
        folder = find_worktree(git, str(extra.get("name", "")))
        shown = shlex.quote(str(extra.get("name", "")))
        dirty = folder and Path(folder).is_dir() and Git(folder).out("status", "--porcelain")
        return plan(f"Remove worktree {shown}", [f"git worktree remove {shown}"],
                    "Deletes that extra folder. Its branch and commits stay.", "Ignored files in the folder are deleted with it.",
                    "There is no extra worktree with that name." if not folder else
                    "It has uncommitted or untracked files. Save them first." if dirty else "")
    if kind == "tag":
        tag = next((t for t in garden.checkup["tag_list"] if t["name"] == extra.get("name")), None)
        if not tag:
            raise GardenerError("There is no such tag.")
        return plan(f"Delete tag {tag['name']}", [f"git tag -d {shlex.quote(tag['name'])}"],
                    "Removes the tag on this computer. A copy on the remote stays.",
                    "No branch holds the commits of this tag, so they could be lost." if tag["only"] else
                    "Tags usually mark releases, so check that nobody needs it.")
    if b is None:
        raise GardenerError("Choose a branch first.")
    if kind in ("create", "rename"):
        new = str(extra.get("name", "")).strip()
        blocked = bad_name(git, garden, new)
        if kind == "create":
            return plan(f"Create {new} from {b.label}", [f"git branch --no-track {shlex.quote(new)} {shlex.quote(b.label)}"],
                        f"Adds a local branch that starts where {b.label} is now. You stay on your current branch.", "None.", blocked)
        blocked = ("Only a local copy can be renamed." if b.remote else
                   f"It is protected ({b.protected})." if b.protected else blocked)
        return plan(f"Rename {b.name} to {new}", [f"git branch -m {shlex.quote(b.name)} {shlex.quote(new)}"],
                    "Changes the local name. A copy on the remote keeps the old one.", "Links and scripts that use the old name stop working.", blocked)
    name, base, facts = shlex.quote(b.name), b.base, b.facts
    if kind == "keep":
        return plan(f"Always keep {b.name}", [f"git config --local --add gardener.protect {name}"],
                    "Protects the branch, so it is never suggested or deleted.", "None. You can undo it here.",
                    f"It is already protected: {b.protected}." if b.protected else "")
    if kind == "unkeep":
        return plan(f"Stop protecting {b.name}", [f"git config --local --fixed-value --unset-all gardener.protect {name}"],
                    "The branch gets normal advice again.", "None. Nothing is deleted.",
                    "" if b.name in git.out("config", "--local", "--get-all", "gardener.protect", check=False).splitlines()
                    else "You did not protect this branch here.")
    if kind == "forward":
        up = f"{b.upstream_remote}/{b.upstream_name}"
        return plan(f"Fast-forward {b.name}", [f"git merge --ff-only {shlex.quote(up)}"],
                    f"Moves the local copy forward by {plural(b.upstream_behind, 'commit')}.", "None. Fast-forward never drops commits.",
                    "" if "behind-upstream" in b.states else "Its remote copy has nothing newer, or both copies have new commits.")
    if kind == "sync":
        commands, effect, risk, blocked = plan_sync(git, b)
        return plan(f"Sync {b.name} with its remote copy", commands, effect, risk, blocked)
    if kind == "rebase":
        blocked = ("Only a local copy can be rebased." if b.remote else
                   f"It is {b.protected}. Rebase it yourself in its folder." if b.protected else
                   "Its work is already merged." if b.landed else
                   f"It shares no history with {base}." if facts["orphan"] else
                   f"It is already up to date with {base}." if not b.behind else
                   f"It conflicts with {base} in {listing(facts['conflicts'])}. Rebase by hand to resolve that." if facts["conflicts"] else
                   "It contains merge commits, which a rebase would flatten. Rebase it by hand." if git.out(
                       "rev-list", "--merges", "--max-count=1", f"{facts['base'].sha}..{b.sha}") else "")
        risk = "Its commits get new ids."
        if b.upstream_name and not b.gone:
            risk += " The remote keeps the old ones until you push with --force-with-lease yourself. Avoid this if others use the branch."
        return plan(f"Rebase {b.name} onto {base}", [f"git rebase {shlex.quote(base)} {name}"],
                    f"Replays its {plural(b.ahead, 'commit')} on top of {base}. Your open files are not touched.", risk, blocked)
    if kind == "merge":
        target = next((x for x in garden.branches if not x.remote and x.name == facts["base"].name), None)
        blocked = ("This is a base branch." if b.name in garden.bases else
                   "Its work is already merged." if b.landed else
                   f"It shares no history with {base}." if facts["orphan"] else
                   f"There is no local {facts['base'].name} to merge into." if not target else
                   f"Pull request #{b.pr['number']} is open. Merge it there, so that reviews and checks count."
                   if b.pr and b.pr["state"] == "OPEN" else
                   f"Your local {target.name} is behind the remote. Fast-forward it first." if target.upstream_behind else
                   f"It conflicts with {base} in {listing(facts['conflicts'])}. Resolve that first." if facts["conflicts"] else "")
        into = target.name if target else facts["base"].name
        return plan(f"Merge {b.label} into {into}", [f"git switch {shlex.quote(into)}", f"git merge --no-ff {shlex.quote(b.label)}"],
                    f"Adds {plural(b.ahead, 'commit')} to your local {into}. Nothing is pushed.",
                    f"{into} changes on this computer only, until you push it.", blocked)
    if kind == "resolve":
        blocked = ("Only a local copy can be resolved here." if b.remote else
                   f"It is {b.protected}. Resolve it in its folder." if b.protected else
                   "It has no conflicts with its base." if not facts["conflicts"] else "")
        return plan(f"Resolve conflicts in {b.name}", [f"git switch {name}", f"git merge {shlex.quote(base)}"],
                    f"Merges {base} into {b.name} with the choices you made. {facts['base'].name} does not change, and nothing is pushed.",
                    "A wrong choice drops someone's change, so read the result before you merge the branch.", blocked)
    raise GardenerError("Unknown action.")


def read_conflicts(git: Git, b: Branch) -> list[dict]:
    """Each conflicting file with Git's conflict markers in it. Only reads."""
    base = b.facts["base"].sha
    with tempfile.TemporaryDirectory(prefix="git-gardener-") as scratch:
        aside = git.with_env(GIT_OBJECT_DIRECTORY=scratch, GIT_ALTERNATE_OBJECT_DIRECTORIES=str(git.common_dir / "objects"))
        proc = aside.run("merge-tree", "--write-tree", "--no-messages", "-z", b.sha, base, check=False)
        tree, *entries = proc.stdout.rstrip("\0").split("\0")
        sides: dict[str, set[str]] = {}
        for entry in entries:
            info, _, path = entry.partition("\t")
            sides.setdefault(path, set()).add(info.split()[2])
        found = []
        for path in sorted(sides):
            text = aside.run("cat-file", "blob", f"{tree}:{path}", check=False)
            readable = text.returncode == 0 and "\0" not in text.stdout and "\ufffd" not in text.stdout and len(text.stdout) <= 200_000
            shown = text.stdout.replace(f"<<<<<<< {b.sha}", f"<<<<<<< {b.name}").replace(f">>>>>>> {base}", f">>>>>>> {b.base}")
            found.append({"path": path, "text": shown if readable and "<<<<<<<" in shown else None,
                          "in_branch": "2" in sides[path], "in_base": "3" in sides[path]})
        return found


def resolve_conflicts(git: Git, b: Branch, choices: dict) -> str:
    """Merge the base into the branch, using one choice per conflicting file. Returns the new commit."""
    with spare_worktree(git, b.sha) as tree:
        message = f"Merge {b.base} into {b.name}"
        tree.run(*NO_HOOKS, "merge", "--no-ff", "--no-commit", "-m", message, b.facts["base"].sha, check=False)
        sides: dict[str, dict[str, tuple[str, str]]] = {}
        for entry in tree.run("ls-files", "--unmerged", "-z").stdout.split("\0"):
            if entry:
                info, path = entry.split("\t", 1)
                mode, sha, stage = info.split()
                sides.setdefault(path, {})[stage] = (mode, sha)
        if not sides:
            raise GardenerError("There is nothing to resolve. Scan again.")
        for path, stages in sides.items():
            choice = choices.get(path) or {}
            if isinstance(choice.get("text"), str):
                if re.search(r"^(<{7}|>{7})( |$)", choice["text"], re.M):
                    raise GardenerError(f"{path} still has conflict markers.")
                mode = (stages.get("2") or stages["3"])[0]
                picked = (mode, tree.out("hash-object", "-w", "--stdin", stdin=choice["text"]))
            elif choice.get("side") in ("branch", "base"):
                picked = stages.get("2" if choice["side"] == "branch" else "3")
            else:
                raise GardenerError(f"Choose a version of {path} first.")
            # Only the index is written, never a path on disk that the repository controls.
            tree.run("update-index", "--force-remove", "--", path)
            if picked:
                tree.run("update-index", "--add", "--cacheinfo", f"{picked[0]},{picked[1]},{path}")
        done = tree.run(*NO_HOOKS, "commit", "--no-verify", "-m", message, check=False)
        if done.returncode:
            raise GardenerError(f"The merge did not work, so nothing changed: {last_line(done.stderr or done.stdout)}")
        return tree.sha("HEAD")


def run_action(git: Git, garden: Garden, kind: str, b: Branch | None, extra: dict | None = None) -> dict:
    """Carry out one planned action. When anything goes wrong, every branch stays where it was.

    `expect` maps each reference that should have changed to its new commit, for the check afterwards."""
    extra = extra or {}
    plan = plan_action(git, garden, kind, b, extra)
    if plan["blocked"]:
        raise GardenerError(plan["blocked"])
    if b and git.sha(b.ref) != b.sha:
        raise GardenerError("The branch changed since the scan. Scan again.")
    undo, expect = "", {}
    if kind == "worktrees":
        git.run("worktree", "prune")
    elif kind == "worktree":
        git.run("worktree", "remove", "--", find_worktree(git, extra["name"]))
    elif kind == "tag":
        ref, tag = f"refs/tags/{extra['name']}", next(t for t in garden.checkup["tag_list"] if t["name"] == extra["name"])
        git.run("update-ref", "-d", ref, tag["sha"])
        undo, expect = f"git update-ref {shlex.quote(ref)} {tag['sha']}", {ref: None}
    elif kind in ("create", "rename"):
        new = extra["name"].strip()
        if kind == "create":
            git.run("branch", "--no-track", "--", new, b.sha)
            undo, expect = f"git branch -d {shlex.quote(new)}", {f"refs/heads/{new}": b.sha}
        else:
            git.run("branch", "-m", "--", b.name, new)
            undo, expect = f"git branch -m {shlex.quote(new)} {shlex.quote(b.name)}", {f"refs/heads/{new}": b.sha, b.ref: None}
    elif kind == "resolve":
        new = resolve_conflicts(git, b, extra.get("choices") or {})
        git.run("update-ref", "-m", f"merge (git-gardener): {b.base}", b.ref, new, b.sha)
        undo, expect = f"git branch -f {shlex.quote(b.name)} {b.sha}", {b.ref: new}
    elif kind == "keep":
        git.run("config", "--local", "--add", "gardener.protect", b.name)
    elif kind == "unkeep":
        git.run("config", "--local", "--fixed-value", "--unset-all", "gardener.protect", b.name)
    elif kind == "sync" and b.upstream_ahead:
        label = f"{b.upstream_remote}/{b.upstream_name}"
        undo = merge_into(git, b, git.sha(f"refs/remotes/{label}"), f"Merge remote-tracking branch '{label}' into {b.name}")
        expect = {b.ref: git.sha(b.ref)}
    elif kind in ("forward", "sync"):
        target = git.sha(f"refs/remotes/{b.upstream_remote}/{b.upstream_name}")
        undo = move_branch(git, b.name, b.sha, target, ["merge", "--ff-only", target], "merge: fast-forward")
        expect = {b.ref: target}
    elif kind == "rebase":
        base = b.facts["base"].sha
        with spare_worktree(git, b.sha) as tree:
            done = tree.run(*NO_HOOKS, "-c", "rebase.updateRefs=false", "-c", "rebase.autoSquash=false",
                            "rebase", base, check=False)
            if done.returncode:
                tree.run("rebase", "--abort", check=False)
                raise GardenerError(f"The rebase did not work, so nothing changed: {last_line(done.stderr)}")
            new, result = tree.sha("HEAD"), tree.out("rev-parse", "HEAD^{tree}")
            merged = tree.run("merge-tree", "--write-tree", base, b.sha, check=False)
            if merged.returncode or merged.stdout.strip() != result:
                raise GardenerError("The rebased files differ from a normal merge, so nothing changed. Rebase it by hand.")
            git.run("update-ref", "-m", f"rebase (git-gardener): onto {b.base}", b.ref, new, b.sha)
        undo, expect = f"git branch -f {shlex.quote(b.name)} {b.sha}", {b.ref: new}
    elif kind == "merge":
        into = next(x for x in garden.branches if not x.remote and x.name == b.facts["base"].name)
        if git.sha(into.ref) != into.sha:
            raise GardenerError(f"{into.name} changed since the scan. Scan again.")
        undo = merge_into(git, into, b.sha, f"Merge branch '{b.name}' into {into.name}")
        expect = {into.ref: git.sha(into.ref)}
    return {"title": plan["title"], "commands": plan["commands"], "undo": undo, "expect": expect}


def merge_into(git: Git, into: Branch, sha: str, message: str) -> str:
    """Merge a commit into a local branch and return the command that undoes it."""
    steps = ["merge", "--no-ff", "--no-edit", "-m", message, sha]
    if open_folder(git, into.ref):
        return move_branch(git, into.name, into.sha, None, steps, message)
    refuse_if_busy(git, into.name)
    with spare_worktree(git, into.sha) as tree:
        done = tree.run(*NO_HOOKS, *steps, check=False)
        if done.returncode:
            raise GardenerError(f"The merge did not work, so nothing changed: {last_line(done.stderr or done.stdout)}")
        git.run("update-ref", "-m", message, into.ref, tree.sha("HEAD"), into.sha)
    return f"git branch -f {shlex.quote(into.name)} {into.sha}"


def refuse_if_busy(git: Git, name: str) -> None:
    """A branch in the middle of a rebase looks closed, but moving it would break that rebase."""
    why = branches_in_use(git).get(f"refs/heads/{name}", "")
    if why.startswith("being"):
        raise GardenerError(f"{name} is {why}. Finish or abort that first.")


def last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return next((line for line in lines if line.startswith(("error:", "fatal:", "CONFLICT"))), lines[-1] if lines else "unknown error")


def move_branch(git: Git, name: str, old: str, new: str | None, steps: list[str], note: str) -> str:
    """Move a local branch: in its own folder when it is open there, otherwise only the reference."""
    folder = open_folder(git, f"refs/heads/{name}")
    if not folder:
        refuse_if_busy(git, name)
        git.run("update-ref", "-m", note, f"refs/heads/{name}", new, old)
        return f"git branch -f {shlex.quote(name)} {old}"
    tree = Git(folder)
    if tree.out("status", "--porcelain", "--untracked-files=no"):
        raise GardenerError(f"{name} is open with uncommitted changes. Commit or stash them first.")
    done = tree.run(*steps, check=False)
    if done.returncode:
        tree.run("merge", "--abort", check=False)
        raise GardenerError(f"It did not work, so nothing changed: {last_line(done.stderr or done.stdout)}")
    return f"git -C {shlex.quote(folder)} reset --keep {old}"


@contextlib.contextmanager
def spare_worktree(git: Git, sha: str):
    """A temporary checkout, so that the user's own files are never touched."""
    with tempfile.TemporaryDirectory(prefix="git-gardener-") as folder:
        place = str(Path(folder, "tree"))
        git.run(*NO_HOOKS, "worktree", "add", "--quiet", "--detach", place, sha)
        try:
            yield Git(place)
        finally:
            git.run("worktree", "remove", "--force", place, check=False)


def sync(git: Git, args, options: dict) -> int:
    """Bring local branches and their remote copies together. Never pushes, and stops at anything doubtful."""
    garden = scan(git, **options)
    print_warnings(garden)
    local = {b.name: b for b in garden.branches if not b.remote}
    unknown = [n for n in args.branches if n not in local]
    if unknown:
        raise GardenerError(f"There is no local branch named {listing(unknown)}.")
    apart = [b for b in ([local[n] for n in dict.fromkeys(args.branches)] or local.values())
             if {"diverged", "behind-upstream"} & set(b.states) and (args.branches or b.status != "merged")]
    if not apart:
        print("Nothing to sync: no local branch is missing commits from its remote copy.")
        return 0
    plans = [(b, plan_action(git, garden, "sync", b)) for b in apart]
    ready, waiting = [(b, p) for b, p in plans if not p["blocked"]], [(b, p) for b, p in plans if p["blocked"]]
    width = name_width(apart)
    print(paint("\n🔍 Dry run: nothing has been changed", "1"))
    for title, group, text in (("Can be synced", ready, "effect"), ("Needs you", waiting, "blocked")):
        if group:
            print(f"\n  {title}:")
            for b, p in group:
                print(f"    {'🌱' if text == 'effect' else '⚠ '} {b.name.ljust(width)}  {p[text]}")
    if args.dry_run or not ready:
        return 1 if waiting and not ready else 0
    if not args.yes:
        if not sys.stdin.isatty():
            print("\nNothing was changed. Add --yes to sync the branches listed first.")
            return 0
        if input(f"\nSync {plural(len(ready), 'branch')} on this computer? [y/N]: ").strip().lower() not in ("y", "yes"):
            print("Nothing was changed.")
            return 0

    session, expect, done = begin_session(git, "sync", garden), {}, []
    print()
    for b, p in ready:
        action = {"branch": b.name, "sha": b.sha, "command": "; ".join(p["commands"]), "outcome": "failed", "detail": "", "restore": None}
        try:
            result = run_action(git, garden, "sync", b)
            action.update(outcome="done", restore=result["undo"])
            expect.update(result["expect"])
            done.append(b)
            print(f"  🌱 {b.name} is in sync")
        except GardenerError as error:
            action["detail"] = str(error)
            print(f"  ❌ {b.name}: {error}")
        session["actions"].append(action)
        save_session(git, session)
    check = finish_session(git, session, garden, [], scan(git, **options), expect)
    print_check(check)
    share = [b for b in done if b.upstream_ahead]
    if share:
        print("\nNothing was pushed. When the result works, share it:")
        for b in share:
            print(f"   git push {push_target(b)}")
    print(f"To go back, see: garden history {session['id']}")
    return 1 if len(done) < len(ready) or check["result"] == "failed" else 0


# ----------------------------------------------------------------------- reports


def write_report(path: Path, garden: Garden, results=(), check=None) -> None:
    render = {".html": render_html, ".json": render_json, ".md": render_markdown, ".csv": render_csv}.get(path.suffix.lower())
    if not render:
        raise GardenerError("The report file must end in .html, .md, .json or .csv")
    try:
        path.write_text(render(garden, results, check), encoding="utf-8")
    except OSError as error:
        raise GardenerError(f"Could not write the report: {error}")


def render_csv(garden: Garden, results=(), check=None) -> str:
    outcomes = {b.ref: (outcome, detail) for b, outcome, detail in results}
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["branch", "status", "states", "recommendation", "why", "age_days", "author", "base", "ahead", "behind",
                     "unmerged_commits", "unpushed_commits", "pull_request", "commit", "cleanup", "cleanup_detail"])
    for b in garden.branches:
        row = [b.label, b.status, " ".join(b.states), b.recommendation, b.why, b.age_days, b.author, b.base, b.ahead, b.behind,
               b.unmerged, b.unpushed, b.pr["url"] if b.pr else "", b.sha, *outcomes.get(b.ref, ("", ""))]
        # A spreadsheet would run a cell that starts like a formula.
        writer.writerow(["'" + c if isinstance(c, str) and c[:1] in ("=", "+", "-", "@", "\t") else c for c in row])
    return out.getvalue()


def render_json(garden: Garden, results=(), check=None) -> str:
    return json.dumps({
        "repository": garden.repo, "generated": datetime.now().astimezone().isoformat(timespec="seconds"),
        "bases": garden.bases, "stale_days": garden.stale_days, "dead_days": garden.dead_days,
        "head": garden.head, "warnings": garden.warnings, "summary": summarize(garden), "checkup": garden.checkup,
        "suggestions": suggestions(garden), "verification": check,
        "branches": [b.as_dict() for b in garden.branches],
        "cleanup": [{"branch": b.label, "outcome": outcome, "detail": detail, "sha": b.sha,
                     "restore": restore_command(b) if outcome == "deleted" else None}
                    for b, outcome, detail in results],
    }, indent=2, ensure_ascii=False)


def report_rows(garden: Garden) -> list[list[str]]:
    return [[f"{STATUS[b.status][0]} {b.status}", b.label, f"{age_mark(b)} {b.age_days}d", b.author,
             b.recommendation, b.why] for b in garden.branches]


REPORT_HEAD = ["Status", "Branch", "Age", "Last author", "Advice", "Why"]


def check_rows(check: dict) -> list[list[str]]:
    rows = [["Tree health", str(check["health_before"]), str(check["health_after"])],
            ["Branches", str(check["branches_before"]), str(check["branches_after"])],
            ["Local and remote copies", str(check["copies_before"]), str(check["copies_after"])]]
    return rows + [[f"{icon} {title}", str(check["statuses_before"][s]), str(check["statuses_after"][s])]
                   for s, (icon, title, _) in STATUS.items()]


def check_lines(check: dict) -> list[str]:
    marks = {True: "✅", False: "❌", None: "❔"}
    lines = [f"{marks[c['ok']]} {c['name']}. {c['detail']}" for c in check["checks"]]
    lines += [f"⚠ New issue: {issue}" for issue in check["new_issues"]]
    if check["improvement"] is None:
        lines.append("❔ The change in health is not confirmed.")
    return lines + [check["verdict"]]


def advice_rows(garden: Garden) -> list[list[str]]:
    return [[s["title"], s["why"], s["fix"], s["risk"], listing(s["branches"])] for s in suggestions(garden)]


ADVICE_HEAD = ["Finding", "Why it matters", "What to do", "Risk", "Branches"]


def render_markdown(garden: Garden, results=(), check=None) -> str:
    def table(head, rows):
        def line(cells):
            return "| " + " | ".join(c.replace("|", "\\|") for c in cells) + " |"
        return [line(head), line(["---"] * len(head)), *map(line, rows), ""]

    lines = [f"# Git Gardener report: {garden.repo}", "", f"{datetime.now():%Y-%m-%d %H:%M}. "
             f"Base: {', '.join(garden.bases)}. Stale after {garden.stale_days} days.", "",
             f"Tree health{' before the cleanup' if results else ''}: {summarize(garden)['health']} of 100. "
             f"{'' if results else summarize(garden)['verdict']}".strip(), ""]
    if check:
        lines += ["## Checked with a fresh scan", ""] + table(["", "Before", "After"], check_rows(check))
        lines += [f"- {line}" for line in check_lines(check)] + [""]
    if results:
        lines += ["## Cleanup", ""] + table(
            ["Branch", "Result", "Commit", "Detail"],
            [[b.label, outcome, b.sha[:10], detail] for b, outcome, detail in results])
        deleted = [b for b, outcome, _ in results if outcome == "deleted"]
        if deleted:
            lines += ["## Restore a deleted branch", "",
                      "These work until Git garbage-collects the commits.", "",
                      "```bash", *map(restore_command, deleted), "```", ""]
    if not results and suggestions(garden):
        lines += ["## Advice", ""] + table(ADVICE_HEAD, advice_rows(garden))
    lines += ["## Branches" + (" (before the cleanup)" if results else ""), ""]
    lines += table(REPORT_HEAD, report_rows(garden))
    lines += [f"- ⚠ {w}" for w in garden.warnings]
    return "\n".join(lines) + "\n"


def render_html(garden: Garden, results=(), check=None) -> str:
    e = html.escape

    def table(head, rows):
        return ("<div class=scroll><table><thead><tr>" + "".join(f"<th>{e(h)}</th>" for h in head)
                + "</tr></thead><tbody>"
                + "".join("<tr>" + "".join(f"<td>{e(c)}</td>" for c in row) + "</tr>" for row in rows)
                + "</tbody></table></div>")

    counts = Counter(b.status for b in garden.branches)
    tiles = "".join(f"<div class=tile><b>{icon} {counts[s]}</b><span>{e(title)}</span></div>"
                    for s, (icon, title, _) in STATUS.items())
    facts = summarize(garden)
    body = f"<p><b>Tree health: {facts['health']} of 100.</b> {e(facts['verdict'])}</p>" if not results else ""
    if check:
        body += "<h2>Checked with a fresh scan</h2>" + table(["", "Before", "After"], check_rows(check))
        body += "".join(f"<p>{e(line)}</p>" for line in check_lines(check))
    if not results and suggestions(garden):
        body += "<h2>Advice</h2>" + table(ADVICE_HEAD, advice_rows(garden))
    if results:
        body += "<h2>Cleanup</h2>" + table(
            ["Branch", "Result", "Commit", "Detail"],
            [[b.label, outcome, b.sha[:10], detail] for b, outcome, detail in results])
        restore = "\n".join(restore_command(b) for b, outcome, _ in results if outcome == "deleted")
        if restore:
            body += ("<h2>Restore a deleted branch</h2><p>These work until Git garbage-collects the "
                     f"commits.</p><pre>{e(restore)}</pre>")
    body += f"<h2>Branches{' (before the cleanup)' if results else ''}</h2>" + table(REPORT_HEAD, report_rows(garden))
    groups, loose = tree_shape(garden)
    shape = [[p, str(n)] for p, n in groups.most_common()]
    if loose:
        shape.append(["no prefix: " + ", ".join(loose), str(len(loose))])
    if shape:
        body += "<h2>Tree shape</h2>" + table(["Name prefix", "Branches"], shape)
    body += "".join(f"<p>⚠ {e(w)}</p>" for w in garden.warnings)
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Git Gardener: {e(garden.repo)}</title><style>
:root {{ color-scheme: light dark; --line: light-dark(#d5dccf, #3a4436); --card: light-dark(#fff, #1f261d); }}
body {{ font: 15px/1.5 system-ui, sans-serif; margin: 0 auto; padding: 24px; max-width: 1100px;
  background: light-dark(#f5f7f2, #151a14); color: light-dark(#1f2a1c, #e3eadf); }}
h1 {{ font-size: 24px; margin: 0; }} h2 {{ font-size: 18px; margin: 32px 0 8px; }}
.tiles {{ display: flex; flex-wrap: wrap; gap: 12px; margin-top: 20px; }}
.tile {{ flex: 1 1 160px; background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 12px; }}
.tile b {{ display: block; font-size: 22px; }} .tile span {{ font-size: 13px; }}
.scroll, pre {{ overflow-x: auto; background: var(--card); border: 1px solid var(--line); border-radius: 8px; }}
pre {{ padding: 12px; }} table {{ border-collapse: collapse; width: 100%; }}
th, td {{ text-align: left; padding: 8px 12px; border-bottom: 1px solid var(--line); vertical-align: top; }}
@media print {{ .scroll {{ overflow: visible; }} body {{ padding: 0; }} }} tr:last-child td {{ border-bottom: 0; }}
</style></head><body><h1>🌱 Git Gardener: {e(garden.repo)}</h1>
<p>{datetime.now():%Y-%m-%d %H:%M}. Base: {e(', '.join(garden.bases))}. Stale after {garden.stale_days} days.</p>
<div class=tiles>{tiles}</div>{body}</body></html>
"""


# --------------------------------------------------------------------- dashboard


MODES = {
    "suggest": {"title": "Suggestion Only", "available": True,
                "about": "Looks and advises. It never changes the repository, and does not even fetch."},
    "manual": {"title": "Manual Cleanup", "available": True,
               "about": "You choose every change, see its command, and confirm it. The result is then checked."},
    "auto": {"title": "Auto Cleanup", "available": False, "about": "Planned for later. It cannot be turned on yet."},
}


class Dashboard:
    """The scan behind the 3D page: runs in the background and reports as it goes.

    It starts in Suggestion Only mode. There, every request that would change something is refused here,
    not only hidden in the page, and scanning does not write to the repository."""

    def __init__(self, git: Git | None, options: dict):
        self.git, self.options, self.mode = git, options, "suggest"
        self.opened = 0                       # counts the repositories that were opened, so an old page is noticed
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.Lock()          # guards the fields below
        self.busy = threading.Lock()          # held while scanning or deleting
        self.phase, self.stage, self.error = "scanning" if git else "choose", "fetch", ""
        self.bases: list[str] = []
        self.branches: list[Branch] = []
        self.checked: set[str] = set()
        self.compared = (0, 0)                            # commits compared so far, and all of them
        self.garden: Garden | None = None
        self.unchecked: tuple | None = None   # a change that the next scan has to verify
        self.check: dict | None = None        # the result of the last verification

    def folders(self, request: dict) -> dict:
        """List a folder for the page's folder chooser. Without a path, start somewhere useful."""
        if request.get("path"):
            return list_folders(read_path(request["path"]))
        suggested, folder = (str(self.place()), self.place().parent) if self.git else starting_point()
        try:
            return {**list_folders(folder), "suggested": suggested}
        except OSError:
            return {**list_folders(Path.home()), "suggested": suggested}

    def place(self) -> Path:
        return Path(self.git.out("rev-parse", "--show-toplevel", check=False) or self.git.common_dir)

    def open(self, request: dict) -> dict:
        """Check the chosen folder, and scan it if it is a repository."""
        git, reason, instead = find_repo(request["path"])
        if not git:
            return {"opened": False, "reason": reason, "instead": instead}
        if not self.busy.acquire(blocking=False):
            raise GardenerError("A scan or cleanup is still running. Try again when it finishes.")
        with self.lock:
            if self.git:
                self.options = {**self.options, "bases": ()}      # a base given for the previous repository
            self.git, self.mode, self.unchecked, self.check = git, "suggest", None, None
            self.bases, self.branches, self.opened = [], [], self.opened + 1
        self._begin_scan()
        return {"opened": True}

    def start_scan(self) -> bool:
        if not self.busy.acquire(blocking=False):
            return False
        self._begin_scan()
        return True

    def _begin_scan(self) -> None:
        """Start scanning; the caller already holds `busy`, and the scan releases it."""
        with self.lock:
            self.phase, self.stage, self.error = "scanning", "fetch", ""
            self.checked, self.compared, self.garden = set(), (0, 0), None
        threading.Thread(target=self._scan, daemon=True).start()

    def _scan(self) -> None:
        try:
            options = dict(self.options)
            if self.mode == "suggest" and options.get("fetch", True):
                options["fetch"] = "look"
            garden = scan(self.git, progress=self._progress, **options)
            check = None
            if self.unchecked:
                session, before, results, path, expect = self.unchecked
                check = {**finish_session(self.git, session, before, results, garden, expect), "id": session["id"]}
                if path:
                    write_report(path, before, results, check)
                self.unchecked = None
            if self.mode == "manual":
                record_scan(self.git, garden)
            with self.lock:
                self.garden, self.branches, self.phase, self.check = garden, garden.branches, "ready", check
        except Exception as error:            # the page must hear about any failure
            with self.lock:
                self.phase, self.error = "error", str(error) or type(error).__name__
        finally:
            self.busy.release()

    def _progress(self, stage: str, bases=None, branches=None, branch=None, compared=None) -> None:
        with self.lock:
            self.stage = stage
            if branches is not None:
                self.bases, self.branches = bases, branches
            if compared is not None:
                self.compared = compared
            if branch is not None:
                self.checked.add(branch.ref)

    def state(self) -> dict:
        with self.lock:
            if not self.git:
                return {"phase": "choose", "opened": self.opened}
            done = self.phase == "ready"
            # Right after a rescan starts, the old list is still the best one to show.
            return {
                "mode": self.mode, "modes": MODES, "phase": self.phase, "stage": self.stage, "error": self.error,
                "compared": self.compared,
                "repo": repo_name(self.git), "path": str(self.place()), "opened": self.opened, "bases": self.bases,
                "stale_days": self.garden.stale_days if self.garden else None,
                **(garden_facts(self.garden) if self.garden else {"warnings": []}), "check": self.check if done else None,
                "branches": [b.as_dict() if done or b.ref in self.checked else
                             {"branch": b.label, "name": b.name, "ref": b.ref, "remote": b.remote,
                              "last_commit": b.as_dict()["last_commit"], "status": None}
                             for b in self.branches],
            }

    def set_mode(self, request: dict) -> dict:
        mode = request["mode"]
        if mode not in MODES:
            raise GardenerError("There is no such mode.")
        if not MODES[mode]["available"]:
            raise GardenerError(f"{MODES[mode]['title']} is still in progress and cannot be used yet.")
        if mode != self.mode:
            if not self.busy.acquire(blocking=False):
                raise GardenerError("A scan or cleanup is still running. Try again when it finishes.")
            self.mode = mode
            self._begin_scan()                # Manual needs fresh data from the remotes
        return {"mode": self.mode}

    def must_be_manual(self) -> None:
        if self.mode != "manual":
            raise GardenerError("Suggestion Only mode never changes the repository. Switch to Manual Cleanup first.")

    def clean(self, request: dict) -> dict:
        """Delete exactly what the page showed. Every rule is checked again here."""
        self.must_be_manual()
        wanted = {item["ref"]: item["sha"] for item in request["items"]}
        approved = set(request.get("approved", []))
        if not self.busy.acquire(blocking=False):
            raise GardenerError("A scan or cleanup is still running. Try again when it finishes.")
        scanning = False
        try:
            if not self.garden:
                raise GardenerError("Scan the repository first.")
            by_ref = {b.ref: b for b in self.garden.branches}
            ready, kept = [], []
            for ref, sha in wanted.items():
                b = by_ref.get(ref)
                if b is None or b.sha != sha:
                    raise GardenerError("The branches changed since this page loaded. Scan again.")
                if b.protected:
                    kept.append((b, "kept", f"protected: {b.protected}"))
                elif b.risks and ref not in approved:
                    kept.append((b, "kept", "not approved: " + ", ".join(b.risks)))
                elif b.remote and not b.gone and request.get("remote") is not True:
                    kept.append((b, "kept", "remote branches were not included"))
                else:
                    ready.append(b)
            if not ready:
                raise GardenerError("Nothing to delete: every chosen branch is protected or needs approval.")
            before = self.garden
            results, session = prune(self.git, before, ready, kept, [b.label for b in ready if b.risks])
            path = report_path(self.git, session)
            write_report(path, before, results)
            self.unchecked = (session, before, results, path, None)
            deleted = {b.ref for b, outcome, _ in results if outcome == "deleted"}
            with self.lock:
                self.branches = [b for b in self.branches if b.ref not in deleted]
            self._begin_scan()
            scanning = True
        finally:
            if not scanning:
                self.busy.release()
        return {"report": str(path), "results": [
            {"branch": b.label, "outcome": outcome, "detail": detail,
             "restore": restore_command(b) if outcome == "deleted" else None}
            for b, outcome, detail in results]}

    def look_up(self, request: dict) -> Branch | None:
        """The branch a request names, exactly as the page showed it."""
        if not self.garden:
            raise GardenerError("Scan the repository first.")
        if not request.get("ref"):
            return None
        b = next((b for b in self.garden.branches if b.ref == request["ref"]), None)
        if b is None or b.sha != request["sha"]:
            raise GardenerError("The branches changed since this page loaded. Scan again.")
        return b

    def compare(self, request: dict) -> dict:
        b = self.look_up(request)
        if b is None:
            raise GardenerError("Choose a branch first.")
        return compare_branch(self.git, b)

    def plan(self, request: dict) -> dict:
        b = self.look_up(request)
        return plan_action(self.git, self.garden, request["kind"], b, request)

    def conflicts(self, request: dict) -> dict:
        b = self.look_up(request)
        if b is None:
            raise GardenerError("Choose a branch first.")
        return {"base": b.base, "files": read_conflicts(self.git, b) if b.facts["conflicts"] else []}

    def act(self, request: dict) -> dict:
        """Run one action that the user confirmed, then scan again to verify it."""
        self.must_be_manual()
        if not self.busy.acquire(blocking=False):
            raise GardenerError("A scan or cleanup is still running. Try again when it finishes.")
        scanning = False
        try:
            b, before = self.look_up(request), self.garden
            plan = plan_action(self.git, before, request["kind"], b, request)
            if plan["blocked"]:
                raise GardenerError(plan["blocked"])
            session = begin_session(self.git, request["kind"], before)
            action = {"branch": b.label if b else str(request.get("name", "")), "sha": b.sha if b else "", "outcome": "failed", "detail": "", "restore": None}
            try:
                done = run_action(self.git, before, request["kind"], b, request)
                action.update(command="; ".join(done["commands"]), outcome="done", restore=done["undo"] or None)
            except GardenerError as error:
                action.update(command=None, detail=str(error))
                raise
            finally:
                session["actions"].append(action)
                save_session(self.git, session)
            self.unchecked = (session, before, [], None, done["expect"])
            self._begin_scan()
            scanning = True
            return done
        finally:
            if not scanning:
                self.busy.release()

    def configure(self, request: dict) -> dict:
        """Save the two age limits for this repository."""
        self.must_be_manual()
        stale, dead = int(request["stale_days"]), int(request["dead_days"])
        if not 1 <= stale <= dead <= 36500:
            raise GardenerError("Use whole days, with the second number at least as large as the first.")
        self.git.run("config", "--local", "gardener.staleDays", str(stale))
        self.git.run("config", "--local", "gardener.deadDays", str(dead))
        self.options.update(stale_days=None, dead_days=None)
        return {"started": self.start_scan()}

    def export(self, request: dict) -> dict:
        if not self.garden:
            raise GardenerError("Scan the repository first.")
        render = {"html": render_html, "json": render_json, "csv": render_csv}[request["format"]]
        return {"text": render(self.garden)}


def garden_facts(garden: Garden) -> dict:
    return {"dead_days": garden.dead_days, "head": garden.head, "summary": summarize(garden), "warnings": garden.warnings,
            "checkup": garden.checkup, "suggestions": suggestions(garden)}


def dashboard_page(boot: dict, nonce: str = "") -> str:
    places = [HERE,                                 # also when it is started through a link
              Path(sysconfig.get_path("data"), "share", "git-gardener")]
    source = next((p / "dashboard.html" for p in places if (p / "dashboard.html").is_file()), None)
    if not source:
        raise GardenerError("dashboard.html is missing. Keep it next to gitgardener.py.")
    data = json.dumps(boot).replace("<", "\\u003c")     # a branch name must not close the script tag
    return source.read_text(encoding="utf-8").replace("__NONCE__", nonce).replace("__BOOT__", data, 1)


def make_server(dashboard: Dashboard, port: int = 0) -> ThreadingHTTPServer:
    routes = {"/api/clean": dashboard.clean, "/api/compare": dashboard.compare, "/api/plan": dashboard.plan,
              "/api/act": dashboard.act, "/api/settings": dashboard.configure, "/api/export": dashboard.export,
              "/api/mode": dashboard.set_mode, "/api/conflicts": dashboard.conflicts,
              "/api/scan": lambda _: {"started": dashboard.start_scan()}}
    choosing = {"/api/folders": dashboard.folders, "/api/open": dashboard.open}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, code: int, body: str, kind="application/json", policy="default-src 'none'"):
            data = body.encode()
            self.send_response(code)
            for name, value in (("Content-Type", f"{kind}; charset=utf-8"), ("Content-Length", str(len(data))),
                                ("Content-Security-Policy", policy), ("Cache-Control", "no-store"),
                                ("Referrer-Policy", "no-referrer"), ("X-Content-Type-Options", "nosniff")):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def allowed(self, token: str) -> bool:
            # Checking Host stops other websites from reaching this server through DNS tricks.
            own = {f"{host}:{self.server.server_port}" for host in ("127.0.0.1", "localhost")}
            if self.headers.get("Host") in own and secrets.compare_digest(token.encode(), dashboard.token.encode()):
                return True
            self.reply(403, json.dumps({"error": "Open the link that git-gardener printed in the terminal."}))
            return False

        def must_be_open(self) -> None:
            """A page that still shows another repository must not act on this one, even if both are copies of one project."""
            if not dashboard.git:
                raise GardenerError("Choose a repository first.")
            if self.headers.get("X-Gardener-Opened", str(dashboard.opened)) != str(dashboard.opened):
                raise GardenerError("Another repository was opened in the meantime. Reload this page.")

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/" and self.allowed(parse_qs(url.query).get("token", [""])[0]):
                nonce = secrets.token_urlsafe(16)
                self.reply(200, dashboard_page({"token": dashboard.token}, nonce), "text/html",
                           f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                           "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            elif url.path == "/api/state" and self.allowed(self.headers.get("X-Gardener-Token", "")):
                self.reply(200, json.dumps(dashboard.state()))
            elif url.path == "/api/history" and self.allowed(self.headers.get("X-Gardener-Token", "")):
                name = parse_qs(url.query).get("id", [""])[0]
                try:
                    self.must_be_open()
                    self.reply(200, json.dumps(read_session(dashboard.git, name) if name else read_history(dashboard.git)))
                except GardenerError as error:
                    self.reply(409, json.dumps({"error": str(error)}))
            elif url.path not in ("/", "/api/state", "/api/history"):
                self.reply(404, json.dumps({"error": "Not found"}))

        def do_POST(self):
            if not self.allowed(self.headers.get("X-Gardener-Token", "")):
                return
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 <= size <= 5_000_000:
                    raise ValueError
                body = json.loads(self.rfile.read(size) or b"{}")
                if self.path in choosing:
                    self.reply(200, json.dumps(choosing[self.path](body)))
                elif self.path in routes:
                    self.must_be_open()
                    self.reply(200, json.dumps(routes[self.path](body)))
                else:
                    self.reply(404, json.dumps({"error": "Not found"}))
            except GardenerError as error:
                self.reply(409, json.dumps({"error": str(error)}))
            except (ValueError, KeyError, TypeError, AttributeError):
                self.reply(400, json.dumps({"error": "Bad request"}))

    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except (OSError, OverflowError) as error:
        raise GardenerError(f"Could not open port {port}: {error}")
    server.daemon_threads = True
    return server


def serve_dashboard(git: Git | None, options: dict, port: int, open_browser: bool) -> int:
    dashboard = Dashboard(git, options)
    server = make_server(dashboard, port)
    dashboard_page({})                        # fail now, not in the browser, if the page is missing
    if git:
        dashboard.start_scan()
    url = f"http://127.0.0.1:{server.server_port}/?token={dashboard.token}"
    print(f"🌳 {'Dashboard' if git else 'Choose a repository in your browser'}: {url}\n   Press Ctrl+C to stop.", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
    finally:
        server.server_close()
    return 0


def save_dashboard(path: Path, garden: Garden) -> None:
    """Write a page that works without the server; it can show the tree but not delete."""
    data = {"mode": "suggest", "modes": MODES, "phase": "ready", "repo": garden.repo, "bases": garden.bases, "stale_days": garden.stale_days,
            **garden_facts(garden), "branches": [b.as_dict() for b in garden.branches]}
    try:
        path.write_text(dashboard_page({"data": data}), encoding="utf-8")
    except OSError as error:
        raise GardenerError(f"Could not write the dashboard: {error}")


# --------------------------------------------------------------------------- cli


def print_history(git: Git, name: str | None) -> None:
    if name:
        s = read_session(git, name)
        print(paint(f"\n🌱 {s['kind'].capitalize()} on {s['started'].replace('T', ' ')}", "1"))
        for a in s["actions"]:
            print(f"   {a['outcome']}: {a['branch']}" + (f"  ({a['detail']})" if a["detail"] else ""))
            for label, text in (("ran", a["command"]), ("undo", a["restore"])):
                if text:
                    print(f"      {label}: {text}")
        if s["verification"]:
            print_check(s["verification"])
        else:
            print("   It was not verified, because the scan afterwards did not finish.")
        return
    sessions = read_history(git)["sessions"]
    if not sessions:
        print("Nothing has been cleaned here yet.")
    for s in sessions:
        change = f"health {s['before']} → {s['after']}" if s["after"] is not None else "not verified"
        done = ", ".join(f"{n} {outcome}" for outcome, n in s["outcomes"].items())
        print(f"{s['id']}  {s['kind']:<9} {done or 'nothing done'};  {change};  {s['result']}")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-C", dest="repo", default=".", metavar="PATH", help="repository to work on (default: here)")
    common.add_argument("--base", action="append", default=[], metavar="BRANCH",
                        help="branch that finished work is merged into (repeatable)")
    common.add_argument("--protect", action="append", default=[], metavar="PATTERN",
                        help="also protect matching branches, e.g. 'release/*' (repeatable)")
    common.add_argument("--stale-days", type=int, metavar="N",
                        help=f"days without commits before a branch is stale (default: {DEFAULT_STALE_DAYS})")
    common.add_argument("--dead-days", type=int, metavar="N",
                        help=f"days without activity before a branch counts as abandoned (default: {DEFAULT_DEAD_DAYS})")
    common.add_argument("--no-fetch", action="store_true", help="do not contact remotes; use local data")
    common.add_argument("--no-pr", action="store_true", help="do not look up GitHub pull requests")

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND",
                                     help="without a command, choose a repository in the browser")
    p = commands.add_parser("scan", parents=[common], help="show the state of every branch")
    p.add_argument("--json", action="store_true", help="print JSON")
    commands.add_parser("tree", parents=[common], help="draw the branches as a tree in the terminal")
    p = commands.add_parser("why", parents=[common], help="explain the advice for one branch")
    p.add_argument("branch", help="the branch, as shown by scan")
    p = commands.add_parser("check", parents=[common], help="fail when the health is too low, for scripts and CI")
    p.add_argument("--min-health", type=int, default=DEFAULT_MIN_HEALTH, metavar="N",
                   help=f"lowest health that passes, 0 to 100 (default: {DEFAULT_MIN_HEALTH})")
    p = commands.add_parser("report", parents=[common], help="save the state of every branch to a file")
    p.add_argument("-o", "--output", default="gardener-report.html", help=".html, .md, .json or .csv file")
    p = commands.add_parser("clean", parents=[common], help="choose branches and delete them safely")
    p.add_argument("branches", nargs="*", help="branches to delete, as shown by scan")
    p.add_argument("--merged", action="store_true", help="select merged branches")
    p.add_argument("--stale", action="store_true", help="select stale branches")
    p.add_argument("--gone", action="store_true", help="select branches whose remote is gone or PR is finished")
    p.add_argument("--scope", choices=["local", "remote", "all"], default="local",
                   help="where to select branches (default: local)")
    p.add_argument("--dry-run", action="store_true", help="show the plan and stop")
    p.add_argument("--yes", action="store_true", help="skip the final question; risky branches still need approval")
    p.add_argument("--approve", action="append", default=[], metavar="BRANCH",
                   help="allow deleting this branch despite unmerged or unpushed work (repeatable)")
    p.add_argument("--report", metavar="FILE", help="where to save the cleanup report (.md, .html, .json or .csv)")
    p = commands.add_parser("sync", parents=[common], help="merge local branches with newer commits from their remote copies")
    p.add_argument("branches", nargs="*", help="local branches to sync (default: every one that needs it)")
    p.add_argument("--dry-run", action="store_true", help="show the plan and stop")
    p.add_argument("--yes", action="store_true", help="skip the question")
    p = commands.add_parser("undo", parents=[common], help="bring back the branches of a cleanup")
    p.add_argument("id", nargs="?", help="the cleanup, as listed by history (default: the latest)")
    p.add_argument("--dry-run", action="store_true", help="show what would come back and stop")
    p.add_argument("--yes", action="store_true", help="skip the question; covers this computer only")
    p.add_argument("--remote", action="store_true", help="with --yes, also push branches back to their remote")
    p = commands.add_parser("history", help="list earlier cleanups, or show one")
    p.add_argument("id", nargs="?", help="the entry to show, as listed")
    p.add_argument("-C", dest="repo", default=".", metavar="PATH", help="repository to look in (default: here)")
    p = commands.add_parser("dashboard", parents=[common], help="open the 3D tree in a browser")
    p.add_argument("--port", type=int, default=0, help="port on this computer (default: any free one)")
    p.add_argument("--no-open", action="store_true", help="print the link without opening a browser")
    p.add_argument("--save", metavar="FILE", help="save a view-only copy as one .html file instead")
    return parser


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):               # a console without emoji must not stop the tool
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = build_parser().parse_args(argv)
    try:
        check_git()
        if not args.command:
            return serve_dashboard(None, {}, 0, True)
        if args.command == "history":
            print_history(Git(args.repo), args.id)
            return 0
        if min(args.stale_days or 1, args.dead_days or 1) < 1 or 0 in (args.stale_days, args.dead_days):
            raise GardenerError("--stale-days and --dead-days must be 1 or more.")
        target = getattr(args, "report", None) or getattr(args, "output", None) or getattr(args, "save", None)
        output = Path(target or "x.md")
        if output.suffix.lower() not in (".html", ".md", ".json", ".csv") or not output.absolute().parent.is_dir():
            raise GardenerError(f"Cannot write a report to '{output}': use an existing folder and .html, .md, .json or .csv")
        if getattr(args, "save", None) and output.suffix.lower() != ".html":
            raise GardenerError("--save needs a file name that ends in .html")
        if not 0 <= getattr(args, "min_health", 0) <= 100:
            raise GardenerError("--min-health must be between 0 and 100.")
        choose = args.command == "dashboard" and not args.save and args.repo == "."
        try:
            git = Git(args.repo)
        except GardenerError:
            if not choose:
                raise
            git = None                                    # not in a repository, so let the page ask for one
        options = dict(bases=args.base, protect=args.protect, stale_days=args.stale_days, dead_days=args.dead_days,
                       fetch=not args.no_fetch, use_prs=not args.no_pr)
        if args.command == "dashboard" and not args.save:
            return serve_dashboard(git, options, args.port, not args.no_open)
        if args.command in ("undo", "sync"):
            return (undo if args.command == "undo" else sync)(git, args, options)
        garden = scan(git, **options)
        if args.command == "check":
            return check_health(garden, args.min_health)
        if args.command == "dashboard":
            save_dashboard(output, garden)
            print(f"🌳 Dashboard saved: {output}")
            return 0
        if args.command == "clean":
            return clean(git, garden, args, options)
        if args.command == "report":
            write_report(Path(args.output), garden)
            print(f"📋 Report saved: {args.output}")
        elif args.command == "tree":
            print_tree(garden)
        elif args.command == "why":
            print_why(garden, args.branch)
        elif args.json:
            print(render_json(garden))
        else:
            print_garden(garden)
        return 0
    except GardenerError as error:
        print(f"git-gardener: {error}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
