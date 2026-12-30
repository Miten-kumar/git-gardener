import contextlib
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import gitgardener as gg

DAY = 86400


class GardenTest(unittest.TestCase):
    """Each test uses real repositories: a clone, a bare 'origin' and a fake `gh`."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo, self.origin = self.tmp / "work", self.tmp / "origin.git"
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(f'#!/bin/sh\n[ "$1" = api ] && exec cat "{self.tmp}/graphql.json"\ncat "{self.tmp}/prs.json"\n')
        (bin_dir / "gh").chmod(0o755)
        self.set_prs()
        env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_CONFIG_SYSTEM": os.devnull,
               **{f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER")
                  for what, value in (("NAME", "Tester"), ("EMAIL", "t@example.test"))}}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo], check=True)
        self.git("remote", "add", "origin", str(self.origin))
        self.commit("base")
        self.git("push", "-q", "-u", "origin", "main")

    # helpers

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, name, days=0):
        (self.repo / name).write_text(name)
        self.git("add", ".")
        date = f"{int(time.time()) - days * DAY} +0000"
        with mock.patch.dict(os.environ, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date):
            self.git("commit", "-qm", name)
        return self.git("rev-parse", "HEAD")

    def branch(self, name, commits=1, days=0, push=True):
        self.git("switch", "-qc", name, "main")
        for i in range(commits):
            sha = self.commit(f"{name.replace('/', '-')}-{i}", days)
        if push:
            self.git("push", "-q", "-u", "origin", name)
        self.git("switch", "-q", "main")
        return sha

    def merge(self, name, push=True):
        self.git("merge", "-q", "--no-ff", "-m", f"merge {name}", name)
        if push:
            self.git("push", "-q")

    def squash(self, name):
        self.git("merge", "-q", "--squash", name)
        self.git("commit", "-qm", f"squash {name}")
        self.git("push", "-q")

    def set_prs(self, *prs):
        """Write what `gh pr list` and `gh api graphql` would answer."""
        base = {"baseRefName": "main", "url": "", "isCrossRepository": False, "isDraft": False,
                "updatedAt": "2020-01-01T00:00:00Z"}
        extra = ("reviewDecision", "mergeable", "checks", "threads")
        found = [{**base, **pr} for pr in prs]
        (self.tmp / "prs.json").write_text(json.dumps([{k: v for k, v in pr.items() if k not in extra} for pr in found]))
        nodes = [{**{k: v for k, v in pr.items() if k not in extra}, "reviewDecision": pr.get("reviewDecision"),
                  "mergeable": pr.get("mergeable", "MERGEABLE"),
                  "commits": {"nodes": [{"commit": {"statusCheckRollup": pr.get("checks") and {"state": pr["checks"]}}}]},
                  "reviewThreads": {"nodes": [{"isResolved": done} for done in pr.get("threads", [])]}}
                 for pr in found if pr["state"] == "OPEN"]
        # One page per pull request, the way `gh api --paginate` prints them.
        (self.tmp / "graphql.json").write_text("\n".join(json.dumps(
            {"data": {"repository": {"pullRequests": {"nodes": [node]}}}}) for node in nodes))

    def scan(self, **kwargs):
        return {b.label: b for b in gg.scan(gg.Git(str(self.repo)), **kwargs).branches}

    def run_cli(self, *args, answers=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch("sys.stdin.isatty", return_value=answers is not None), \
                mock.patch("builtins.input", side_effect=answers or []):
            code = gg.main([args[0], "-C", str(self.repo), *args[1:]])
        return code, out.getvalue()

    def exists(self, name, remote=False):
        out = self.git("branch", "--list", name, cwd=self.origin if remote else self.repo)
        return bool(out)

    # classification

    def test_merge_styles_are_all_detected(self):
        self.branch("plain")
        self.merge("plain")
        self.branch("squashed", commits=2)
        self.squash("squashed")
        self.branch("rebased", commits=2)
        self.git("cherry-pick", "main..rebased")
        self.git("push", "-q")
        found = self.scan()
        for name, how in (("plain", "merged"), ("squashed", "squash-merged"),
                          ("rebased", "rebase-merged")):
            for label in (name, f"origin/{name}"):
                self.assertEqual((found[label].status, found[label].risks), ("merged", []), label)
                self.assertTrue(found[label].landed.startswith(how + " into"), found[label].landed)

    def test_scan_does_not_write_objects_or_change_refs(self):
        self.branch("squashed", commits=2)
        self.squash("squashed")
        before = self.git("count-objects", "-v"), self.git("for-each-ref")
        self.scan()
        self.assertEqual(before, (self.git("count-objects", "-v"), self.git("for-each-ref")))

    def test_work_added_after_a_squash_merge_is_unmerged(self):
        self.branch("feature")
        self.squash("feature")
        self.git("switch", "-q", "feature")
        self.commit("later")
        self.git("switch", "-q", "main")
        b = self.scan()["feature"]
        self.assertNotEqual(b.status, "merged")
        self.assertIn("1 unpushed commit", b.risks)

    def test_work_inside_a_merge_commit_is_not_lost(self):
        self.branch("feature")
        self.branch("side")
        self.git("switch", "-q", "feature")
        self.git("merge", "-q", "--no-ff", "--no-commit", "side")
        self.commit("only-in-merge")
        self.git("switch", "-q", "main")
        self.git("cherry-pick", "side", "feature^1")
        self.git("push", "-q")
        b = self.scan()["feature"]
        self.assertNotEqual(b.status, "merged")
        self.assertTrue(b.risks)

    def test_stale_and_active(self):
        self.branch("old", days=45)
        self.branch("fresh", days=2)
        found = self.scan()
        self.assertEqual((found["old"].status, found["old"].age_days), ("stale", 45))
        self.assertEqual(found["fresh"].status, "active")
        self.assertEqual(self.scan(stale_days=60)["old"].status, "active")

    def test_remote_branch_deleted(self):
        self.branch("feature")
        self.git("branch", "-D", "feature", cwd=self.origin)
        found = self.scan()
        self.assertEqual(found["feature"].status, "gone")
        self.assertEqual(found["origin/feature"].status, "gone")   # reported, not silently pruned
        self.assertEqual(found["feature"].risks, ["1 unmerged commit", "1 unpushed commit"])

    def test_merged_locally_but_not_pushed_needs_approval(self):
        self.branch("feature", push=False)
        self.merge("feature", push=False)
        b = self.scan()["feature"]
        self.assertEqual((b.status, b.risks), ("merged", ["1 unpushed commit"]))

    def test_new_branch_is_not_a_dead_leaf(self):
        self.git("branch", "idea")
        self.git("branch", "--track", "idea2", "origin/main")
        found = self.scan()
        self.assertEqual((found["idea"].status, found["idea2"].status), ("active", "active"))

    def test_pull_requests(self):
        shas = {n: self.branch(n) for n in ("done", "moved", "closed", "open", "stacked")}
        self.branch("forked")
        self.set_prs(
            {"number": 1, "state": "MERGED", "headRefName": "done", "headRefOid": shas["done"]},
            {"number": 2, "state": "MERGED", "headRefName": "moved", "headRefOid": "0" * 40},
            {"number": 3, "state": "CLOSED", "headRefName": "closed", "headRefOid": shas["closed"]},
            {"number": 4, "state": "OPEN", "headRefName": "open", "headRefOid": shas["open"]},
            {"number": 5, "state": "MERGED", "headRefName": "stacked", "headRefOid": shas["stacked"],
             "baseRefName": "closed"},
            {"number": 6, "state": "MERGED", "headRefName": "forked", "headRefOid": "0" * 40,
             "isCrossRepository": True})
        found = self.scan()
        self.assertEqual((found["done"].status, found["done"].risks), ("merged", []))
        self.assertEqual(found["moved"].risks, ["1 unmerged commit"])
        self.assertEqual((found["closed"].status, found["closed"].recommendation), ("attention", "review"))
        self.assertIn("closed without merging", found["closed"].why)
        self.assertIn("PR is still open", found["open"].risks)
        self.assertEqual(found["stacked"].risks, ["1 unmerged commit"])
        self.assertIsNone(found["forked"].pr)

    def test_recommendations(self):
        self.branch("done")
        self.merge("done")
        self.branch("fresh")
        self.branch("old", days=90)
        self.branch("local-merge", push=False)
        self.merge("local-merge", push=False)
        advice = {name: b.as_dict()["recommendation"] for name, b in self.scan().items()}
        self.assertEqual({n: advice[n] for n in ("main", "done", "fresh", "old", "local-merge")},
                         {"main": "keep", "done": "delete", "fresh": "keep", "old": "review", "local-merge": "review"})

    def test_protection(self):
        for name in ("develop", "release/1", "keep/x", "here"):
            self.git("branch", name)
        self.git("config", "--add", "gardener.protect", "release/*")
        self.git("switch", "-q", "here")
        found = self.scan(protect=["keep/*"])
        for name in ("main", "origin/main", "develop", "release/1", "keep/x", "here"):
            self.assertTrue(found[name].protected, name)
        code, out = self.run_cli("clean", "main", "--approve", "main", "--yes")
        self.assertEqual(code, 2)
        self.assertIn("protected", out)

    # every branch state

    def states(self, label, **kwargs):
        return set(self.scan(**kwargs)[label].states)

    def test_active_stale_and_dead(self):
        self.branch("fresh", days=2)
        self.branch("old", days=45)
        self.branch("ancient", days=200)
        found = self.scan()
        self.assertEqual([found[n].status for n in ("fresh", "old", "ancient")], ["active", "stale", "dead"])
        self.assertEqual([found[n].recommendation for n in ("fresh", "old", "ancient")], ["keep", "review", "review"])
        self.assertIn("Abandoned: no activity for 200 days", found["ancient"].why)
        self.assertEqual(self.scan(dead_days=300)["ancient"].status, "stale")

    def test_recent_local_activity_beats_an_old_commit_date(self):
        self.branch("feature", commits=2, days=100, push=False)
        self.assertEqual(self.scan()["feature"].status, "dead")
        self.git("switch", "-q", "feature")
        self.git("reset", "-q", "--hard", "HEAD~1")                    # somebody worked on it just now
        self.git("switch", "-q", "main")
        self.assertEqual(self.scan()["feature"].status, "active")

    def test_compares_with_the_newest_copy_of_the_base(self):
        self.branch("feature")
        self.commit("newer")
        self.git("push", "-q")
        self.git("reset", "-q", "--hard", "HEAD~1")                    # the local main is now out of date
        b = self.scan()["feature"]
        self.assertEqual((b.base, b.ahead, b.behind), ("origin/main", 1, 1))

    def test_cherry_picked_commits(self):
        self.branch("all", commits=2)
        self.branch("some", commits=2)
        self.git("cherry-pick", "-x", "main..all")
        self.git("cherry-pick", "-x", "some~1")
        self.git("push", "-q")
        found = self.scan()
        self.assertEqual((found["all"].how, found["all"].recommendation), ("cherry-picked", "delete"))
        self.assertFalse(found["some"].landed)
        self.assertIn("cherry-picked-commits", found["some"].states)
        self.assertIn("1 unique", found["some"].why)

    def test_change_that_differs_only_in_whitespace_is_not_merged(self):
        (self.repo / "f.py").write_text("if x:\n    a()\n")
        self.commit("start")
        self.git("push", "-q")
        self.git("switch", "-qc", "inside")
        (self.repo / "f.py").write_text("if x:\n    a()\n    b()\n")
        self.git("commit", "-qam", "inside")
        self.git("switch", "-q", "main")
        (self.repo / "f.py").write_text("if x:\n    a()\nb()\n")
        self.git("commit", "-qam", "outside")
        self.git("push", "-q")
        self.assertTrue(self.git("cherry", "main", "inside").startswith("-"))      # Git itself is fooled
        b = self.scan()["inside"]
        self.assertEqual((b.landed, b.recommendation), ("", "keep"))

    def test_same_change_made_before_the_fork_is_not_proof(self):
        (self.repo / "flag").write_text("on\n")
        self.commit("flag-on")
        (self.repo / "flag").unlink()
        self.git("add", "-A")
        self.git("commit", "-qm", "flag removed")
        self.git("switch", "-qc", "again")
        (self.repo / "flag").write_text("on\n")
        self.git("add", ".")
        self.git("commit", "-qm", "flag again")
        self.git("switch", "-q", "main")
        self.commit("other")
        self.assertFalse(self.scan()["again"].landed)

    def test_conflicts_rebase_and_fast_forward(self):
        self.branch("ahead")
        self.assertIn("fast-forward", self.states("ahead"))
        self.assertIn("up-to-date", self.states("ahead"))
        self.git("switch", "-qc", "clash", "main")
        (self.repo / "base").write_text("mine")
        self.git("commit", "-qam", "mine")
        self.git("switch", "-q", "main")
        (self.repo / "base").write_text("theirs")
        self.git("commit", "-qam", "theirs")
        found = self.scan()
        self.assertTrue({"needs-rebase", "behind"} <= set(found["ahead"].states))
        self.assertNotIn("conflicts", found["ahead"].states)
        self.assertIn("conflicts", found["clash"].states)
        self.assertEqual((found["clash"].status, found["clash"].facts["conflicts"]), ("attention", ["base"]))
        self.assertEqual((found["ahead"].ahead, found["ahead"].behind), (1, 1))

    def test_diverged_and_behind_upstream(self):
        for name in ("both", "late"):
            self.branch(name, commits=2)
            self.git("switch", "-q", name)
            self.git("reset", "-q", "--hard", "HEAD~1")
        self.git("switch", "-q", "both")
        self.commit("local-only")
        self.git("switch", "-q", "main")
        found = self.scan()
        self.assertEqual((found["both"].status, found["both"].upstream_ahead, found["both"].upstream_behind), ("attention", 1, 1))
        self.assertIn("diverged", found["both"].states)
        self.assertIn("behind-upstream", found["late"].states)

    def test_orphans(self):
        self.git("switch", "-q", "--orphan", "island")
        self.commit("alone")
        self.git("switch", "-q", "main")
        self.branch("parent")
        self.git("switch", "-qc", "child", "parent")
        self.commit("child-work")
        self.git("switch", "-q", "main")
        self.git("branch", "-D", "parent")
        self.git("push", "-q", "origin", ":parent")
        found = self.scan()
        self.assertIn("shares no history", found["island"].why)
        self.assertIn("the branch it started from, parent, no longer exists", found["child"].why.lower())
        self.assertEqual({found[n].recommendation for n in ("island", "child")}, {"review"})
        self.assertTrue(all("orphan" in found[n].states for n in ("island", "child")))

    def test_changes_to_the_same_files_are_not_mistaken_for_each_other(self):
        for name, text in (("one", "first idea\n"), ("two", "second idea\n"), ("three", "third idea\n")):
            self.git("switch", "-qc", name, "main")
            Path(self.repo, "shared.txt").write_text(text)
            self.git("add", "shared.txt")
            self.git("commit", "-qm", name)
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--squash", "three")
        self.git("commit", "-qm", "three, squashed")
        found = self.scan()
        self.assertEqual((found["one"].duplicates, found["two"].duplicates), ([], []))
        self.assertEqual((found["one"].landed, found["two"].landed), ("", ""))
        self.assertEqual(found["three"].how, "squash-merged")

    def test_patches_are_read_only_when_the_same_files_changed(self):
        self.branch("mine", push=False)
        self.commit("elsewhere")
        with mock.patch.object(gg, "patches", side_effect=AssertionError("a patch was read")):
            self.assertEqual(self.scan()["mine"].landed, "")

    def test_empty_and_duplicate(self):
        self.git("switch", "-qc", "undone")
        self.commit("something")
        self.git("revert", "--no-edit", "HEAD")
        self.git("switch", "-q", "main")
        self.branch("first", push=False)
        self.git("switch", "-qc", "second", "main")
        self.git("cherry-pick", "first")
        self.git("commit", "-q", "--amend", "-m", "another title")
        self.git("switch", "-q", "main")
        found = self.scan()
        self.assertIn("empty", found["undone"].states)
        self.assertEqual((found["first"].duplicates, found["second"].duplicates), (["second"], ["first"]))
        self.assertEqual(found["first"].recommendation, "review")      # never 'delete': one must stay

    def test_unpushed_and_local_only(self):
        self.branch("feature")
        self.git("switch", "-q", "feature")
        self.commit("more")
        self.git("switch", "-q", "main")
        self.branch("mine", push=False)
        found = self.scan()
        self.assertEqual((found["feature"].unpushed, found["feature"].local_only), (1, False))
        self.assertEqual((found["mine"].unpushed, found["mine"].local_only), (1, True))

    def test_detached_head(self):
        self.git("switch", "-q", "--detach")
        head = gg.scan(gg.Git(str(self.repo))).head
        self.assertEqual((head["detached"], head["loose_commits"]), (True, 0))
        self.commit("loose")
        head = gg.scan(gg.Git(str(self.repo))).head
        self.assertEqual(head["loose_commits"], 1)
        self.assertIn("git switch -c", head["message"])
        self.assertIn("HEAD is detached", self.run_cli("scan")[1])

    def test_branch_in_a_rebase_or_another_worktree_is_protected(self):
        self.branch("busy")
        self.branch("open")
        self.git("worktree", "add", "-q", str(self.tmp / "second"), "open")
        self.git("switch", "-q", "busy")
        (self.repo / "base").write_text("mine")
        self.git("commit", "-qam", "mine")
        self.git("switch", "-q", "main")
        (self.repo / "base").write_text("theirs")
        self.git("commit", "-qam", "theirs")
        self.git("switch", "-q", "busy")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("rebase", "main")
        found = self.scan()
        self.assertEqual((found["busy"].protected, found["open"].protected), ("being rebased now", "checked out now"))

    def test_leftover_references_of_a_removed_remote(self):
        self.branch("feature")
        self.git("push", "-q", "origin", ":feature")
        self.git("update-ref", "refs/remotes/oldhost/feature", "feature")
        found = self.scan()
        self.assertEqual((found["oldhost/feature"].status, found["oldhost/feature"].recommendation), ("gone", "review"))

    def test_open_and_draft_prs_are_kept_whatever_their_age(self):
        shas = {n: self.branch(n, days=400) for n in ("open", "draft", "landed")}
        self.merge("landed")
        self.set_prs(*({"number": i, "state": "OPEN", "headRefName": n, "headRefOid": shas[n], "isDraft": n == "draft",
                        "updatedAt": "2020-01-01T00:00:00Z"} for i, n in enumerate(shas, 1)))
        found = self.scan()
        for name in shas:
            self.assertEqual(found[name].recommendation, "keep", name)
            self.assertNotIn(found[name].status, ("stale", "dead", "merged"), name)
            self.assertIn("PR is still open", found[name].risks)
        self.assertIn("pr-draft", found["draft"].states)
        self.assertIn("a draft pull request", found["draft"].why)

    def test_pr_reviews_checks_and_conflicts(self):
        sha = self.branch("feature")
        self.branch("lonely")
        self.set_prs({"number": 7, "state": "OPEN", "headRefName": "feature", "headRefOid": sha,
                      "reviewDecision": "CHANGES_REQUESTED", "mergeable": "CONFLICTING", "checks": "FAILURE", "threads": [True, False, False]},)
        found = self.scan()
        self.assertTrue({"pr-open", "pr-changes-requested", "pr-unresolved-comments", "pr-checks-failing", "pr-conflicts"}
                        <= set(found["feature"].states))
        self.assertEqual((found["feature"].status, found["feature"].pr["unresolved"]), ("attention", 2))
        self.assertIn("no-pr", found["lonely"].states)
        self.set_prs({"number": 7, "state": "OPEN", "headRefName": "feature", "headRefOid": sha, "reviewDecision": "REVIEW_REQUIRED"})
        self.assertIn("pr-waiting-review", self.states("feature"))

    def test_github_failures_are_reported_and_never_guessed(self):
        sha = self.branch("feature")
        self.set_prs({"number": 7, "state": "OPEN", "headRefName": "feature", "headRefOid": sha})
        (self.tmp / "graphql.json").write_text("not json")
        garden = gg.scan(gg.Git(str(self.repo)))
        self.assertIn("could not be read", garden.warnings[0])
        self.assertEqual(next(b for b in garden.branches if b.label == "feature").recommendation, "keep")
        (self.tmp / "prs.json").unlink()
        garden = gg.scan(gg.Git(str(self.repo)))
        self.assertIn("Pull requests were not checked", garden.warnings[0])
        self.assertFalse(any("no-pr" in b.states for b in garden.branches))

    def test_an_interrupted_comparison_is_never_proof(self):
        self.branch("feature", commits=2)
        self.squash("feature")
        blob = self.git("rev-parse", "feature~1:feature-0")
        self.assertEqual(self.scan()["feature"].how, "squash-merged")
        (self.repo / ".git/objects" / blob[:2] / blob[2:]).unlink()               # a damaged repository
        garden = gg.scan(gg.Git(str(self.repo)), use_prs=False, fetch=False)
        b = next(b for b in garden.branches if b.label == "feature")
        self.assertEqual((b.landed, b.recommendation), ("", "keep"))
        self.assertTrue(any("counts as not merged" in w for w in garden.warnings), garden.warnings)

    # health, verification and history

    def garden(self, **kwargs):
        return gg.scan(gg.Git(str(self.repo)), **kwargs)

    def last_session(self):
        git = gg.Git(str(self.repo))
        return gg.read_session(git, gg.read_history(git)["sessions"][0]["id"])

    def test_healthy_repository_is_left_alone(self):
        self.branch("feature")
        refs = self.git("for-each-ref")
        facts = gg.summarize(self.garden())
        self.assertEqual((facts["health"], facts["healthy"], facts["safe_to_delete"]), (100, True, 0))
        for args in (["--merged", "--scope", "all", "--yes"], ):
            code, out = self.run_cli("clean", *args)
            self.assertEqual(code, 0)
            self.assertIn("Your repository is already healthy. No cleanup required.", out)
        code, out = self.run_cli("clean", answers=[])                  # does not even ask
        self.assertIn("already healthy", out)
        self.assertEqual(self.git("for-each-ref"), refs)
        self.assertEqual(gg.read_history(gg.Git(str(self.repo)))["sessions"], [])

    def test_health_rewards_repair_not_deletion(self):
        def b(name, status):
            return gg.Branch(f"refs/heads/{name}", name, name, 0, "", status=status, recommendation="keep")
        def score(*statuses):
            branches = [b(str(i), s) for i, s in enumerate(statuses)]
            return gg.summarize(gg.Garden("r", ["0"], 30, branches, []))["health"]
        start = score("protected", "active", "attention", "stale")
        self.assertGreater(score("protected", "active", "active", "stale"), score("protected", "active", "stale"))
        self.assertLess(score("protected", "attention", "stale"), start)          # deleting a healthy branch
        self.assertEqual(score(*["active"] * 199, "attention"), 99)              # never rounds up to perfect

    def test_many_merged_branches_are_cleaned_and_verified(self):
        for i in range(6):
            self.branch(f"done/{i}")
            self.merge(f"done/{i}")
        self.branch("active")
        code, out = self.run_cli("clean", "--merged", "--scope", "all", "--yes")
        self.assertEqual(code, 0, out)
        check = self.last_session()["verification"]
        self.assertEqual((check["result"], check["deleted"], check["failed"]), ("confirmed", 12, 0))
        self.assertEqual((check["branches_before"], check["branches_after"]), (8, 2))
        self.assertEqual((check["health_before"], check["health_after"], check["improvement"]), (25, 100, 75))
        self.assertTrue(all(c["ok"] for c in check["checks"]), check["checks"])
        self.assertIn("Remote-tracking references are pruned", [c["name"] for c in check["checks"]])
        self.assertIn("already healthy", check["verdict"])

    def test_remote_copy_left_behind_is_not_an_improvement(self):
        self.branch("done")
        self.merge("done")
        self.run_cli("clean", "done", "--yes")
        check = self.last_session()["verification"]
        self.assertEqual((check["result"], check["improvement"], check["remaining"]["safe_to_delete"]), ("confirmed", 0, 1))

    def test_failed_deletion_is_reported(self):
        self.branch("done")
        self.merge("done")
        self.branch("done2")
        self.merge("done2")
        lock = self.repo / ".git/refs/heads/done.lock"
        lock.write_text("")
        code, out = self.run_cli("clean", "--merged", "--yes")
        self.assertEqual(code, 1)
        self.assertTrue(self.exists("done"))
        session = self.last_session()
        self.assertEqual({a["branch"]: a["outcome"] for a in session["actions"]}, {"done": "failed", "done2": "deleted"})
        self.assertEqual((session["verification"]["failed"], session["verification"]["deleted"]), (1, 1))
        self.assertIn("❌ done:", out)

    def test_refused_remote_deletion_is_reported(self):
        self.branch("done")
        self.merge("done")
        self.git("config", "receive.denyDeletes", "true", cwd=self.origin)
        code, out = self.run_cli("clean", "origin/done", "--yes")
        self.assertEqual(code, 1)
        self.assertTrue(self.exists("done", remote=True))
        check = self.last_session()["verification"]
        self.assertEqual((check["failed"], check["deleted"], check["improvement"]), (1, 0, 0))

    def test_verification_catches_damage_and_does_not_claim_success(self):
        self.branch("done")
        self.merge("done")
        self.branch("valuable", push=False)
        git, before = gg.Git(str(self.repo)), self.garden()
        done = next(b for b in before.branches if b.label == "done")
        self.git("branch", "-D", "valuable")                     # something else removes a branch meanwhile
        check = gg.verify(git, before, [(done, "deleted", "")], self.garden())      # and 'done' was not deleted
        failed = {c["name"] for c in check["checks"] if c["ok"] is False}
        self.assertEqual(failed, {"Deleted branches are gone", "No other branch disappeared", "No commit of a kept branch was lost"})
        self.assertEqual((check["result"], check["improvement"]), ("failed", None))

    def test_offline_remote_deletion_is_unsure(self):
        self.branch("done")
        self.merge("done")
        git, before = gg.Git(str(self.repo)), self.garden()
        copy = next(b for b in before.branches if b.label == "origin/done")
        self.assertEqual(gg.delete_branch(git, copy), "")
        self.assertEqual(gg.verify(git, before, [(copy, "deleted", "")], self.garden(fetch=False))["result"], "unsure")
        self.assertEqual(gg.verify(git, before, [(copy, "deleted", "")], self.garden())["result"], "confirmed")

    def test_history_records_baseline_commands_and_undo(self):
        sha = self.branch("risky", push=False)
        self.run_cli("clean", "risky", "--approve", "risky", "--yes")
        session = self.last_session()
        self.assertIn("refs/heads/risky", [b["ref"] for b in session["before"]["branch_list"]])
        self.assertEqual(session["approved"], ["risky"])
        self.assertEqual(session["actions"][0]["command"], "git branch -D -- risky")
        self.assertEqual(session["actions"][0]["restore"], f"git branch risky {sha}")
        code, out = self.run_cli("history")
        self.assertIn("confirmed", out)
        self.assertIn("undo: git branch risky", self.run_cli("history", session["id"])[1])
        self.assertEqual(self.run_cli("history", "../../config")[0], 2)

    def test_nothing_is_deleted_when_the_baseline_cannot_be_saved(self):
        self.branch("done")
        self.merge("done")
        (self.repo / ".git/gardener").write_text("in the way")
        self.assertEqual(self.run_cli("clean", "--merged", "--yes")[0], 2)
        self.assertTrue(self.exists("done"))

    def test_checkup(self):
        (self.repo / "loose.txt").write_text("x")
        (self.repo / "base").write_text("changed")
        self.git("worktree", "add", "-q", str(self.tmp / "gone"), "-b", "side")
        subprocess.run(["rm", "-rf", str(self.tmp / "gone")], check=True)
        self.git("config", "branch.side.remote", "vanished")
        with mock.patch.object(gg, "BIG_FILE", 4):
            garden = self.garden()
        about = garden.checkup
        self.assertEqual(about["working"], {"changed": 1, "untracked": 1})
        self.assertEqual([t["missing"] for t in about["worktrees"]], [False, True])
        self.assertEqual(about["big_files"][0]["path"], "base")
        self.assertTrue(any("side follows a remote" in p for p in about["problems"]))
        ids = [s["id"] for s in gg.suggestions(garden)]
        self.assertTrue({"worktrees", "uncommitted", "big-files", "config"} <= set(ids), ids)

    def test_every_suggestion_explains_itself(self):
        self.branch("done")
        self.merge("done")
        self.branch("old", days=100)
        found = gg.suggestions(self.garden())
        self.assertEqual([s["id"] for s in found if s["safe"]], ["merged"])
        for s in found:
            self.assertTrue(all(s[k] for k in ("title", "why", "fix", "effect", "risk")), s)

    # actions

    def act(self, kind, label=None, **extra):
        garden = self.garden()
        b = next(b for b in garden.branches if b.label == label) if label else None
        return gg.run_action(gg.Git(str(self.repo)), garden, kind, b, extra)

    def test_rebase_leaves_the_working_folder_and_remote_alone(self):
        old = self.branch("feature", commits=2)
        self.commit("newer")
        self.git("push", "-q")
        (self.repo / "base").write_text("unsaved")
        done = self.act("rebase", "feature")
        self.assertEqual(self.git("merge-base", "feature", "main"), self.git("rev-parse", "main"))
        self.assertEqual(self.git("rev-list", "--count", "main..feature"), "2")
        self.assertEqual((self.repo / "base").read_text(), "unsaved")
        self.assertEqual(self.git("rev-parse", "feature", cwd=self.origin), old)
        self.assertEqual(self.git("worktree", "list").count("\n"), 0)
        subprocess.run(done["undo"], shell=True, cwd=self.repo, check=True, capture_output=True)
        self.assertEqual(self.git("rev-parse", "feature"), old)

    def test_actions_refuse_conflicts_and_protected_branches(self):
        self.git("switch", "-qc", "clash")
        (self.repo / "base").write_text("mine")
        self.git("commit", "-qam", "mine")
        self.git("switch", "-q", "main")
        (self.repo / "base").write_text("theirs")
        self.git("commit", "-qam", "theirs")
        self.git("push", "-q")
        refs = self.git("for-each-ref")
        for kind, label in (("rebase", "clash"), ("merge", "clash"), ("rebase", "main"), ("forward", "clash"), ("worktrees", None)):
            with self.assertRaises(gg.GardenerError, msg=(kind, label)):
                self.act(kind, label)
        self.assertEqual(self.git("for-each-ref"), refs)

    def test_merge_and_undo(self):
        self.branch("feature")
        before = self.git("rev-parse", "main")
        done = self.act("merge", "feature")                        # main is checked out here
        self.assertEqual(self.git("log", "-1", "--format=%s", "main"), "Merge branch 'feature' into main")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("rev-parse", "main", cwd=self.origin), before)       # nothing is pushed
        subprocess.run(done["undo"], shell=True, cwd=self.repo, check=True, capture_output=True)
        self.assertEqual(self.git("rev-parse", "main"), before)
        self.git("switch", "-q", "--detach")
        self.act("merge", "feature")                               # and here it is not
        self.assertEqual(self.git("rev-list", "--count", f"{before}..main"), "2")
        self.assertEqual(self.git("worktree", "list").count("\n"), 0)

    def test_merge_waits_for_uncommitted_work_and_open_prs(self):
        sha = self.branch("feature")
        (self.repo / "base").write_text("unsaved")
        with self.assertRaisesRegex(gg.GardenerError, "uncommitted"):
            self.act("merge", "feature")
        self.assertEqual((self.repo / "base").read_text(), "unsaved")
        self.set_prs({"number": 3, "state": "OPEN", "headRefName": "feature", "headRefOid": sha})
        with self.assertRaisesRegex(gg.GardenerError, "#3 is open"):
            self.act("merge", "feature")

    def test_fast_forward_and_keep(self):
        sha = self.branch("late", commits=2)
        self.git("branch", "-f", "late", "late~1")
        self.act("forward", "late")
        self.assertEqual(self.git("rev-parse", "late"), sha)
        self.act("keep", "late")
        self.assertEqual(self.scan()["late"].protected, "matches 'late'")
        self.act("unkeep", "late")
        self.assertFalse(self.scan()["late"].protected)

    def test_compare(self):
        self.branch("feature", commits=2)
        self.commit("newer")
        garden = self.garden()
        found = gg.compare_branch(gg.Git(str(self.repo)), next(b for b in garden.branches if b.label == "feature"))
        self.assertEqual([c["subject"] for c in found["commits"]], ["feature-1", "feature-0"])
        self.assertEqual({f["path"] for f in found["files"]}, {"feature-0", "feature-1"})
        self.assertIn("+feature-0", found["diff"])

    def test_create_and_rename(self):
        sha = self.branch("feature")
        self.act("create", "feature", name="copy")
        self.assertEqual(self.git("rev-parse", "copy"), sha)
        done = self.act("rename", "copy", name="better")
        self.assertFalse(self.exists("copy"))
        self.assertEqual(done["expect"], {"refs/heads/better": sha, "refs/heads/copy": None})
        for kind, label, name in (("create", "feature", "feature"), ("create", "feature", "feature/x"), ("create", "feature", "-f"),
                                  ("create", "feature", "a b"), ("rename", "main", "x"), ("rename", "origin/feature", "x")):
            with self.assertRaises(gg.GardenerError, msg=(kind, label, name)):
                self.act(kind, label, name=name)

    def test_tag_and_worktree_removal(self):
        self.branch("side")
        self.git("tag", "-a", "v1", "-m", "first")
        sha = self.git("rev-parse", "refs/tags/v1")
        done = self.act("tag", name="v1")
        self.assertEqual(self.git("tag"), "")
        subprocess.run(done["undo"], shell=True, cwd=self.repo, check=True)
        self.assertEqual(self.git("rev-parse", "refs/tags/v1"), sha)           # the annotated tag itself, not a copy
        self.git("worktree", "add", "-q", str(self.tmp / "extra"), "side")
        (self.tmp / "extra" / "note").write_text("unsaved")
        with self.assertRaisesRegex(gg.GardenerError, "untracked"):
            self.act("worktree", name="extra")
        self.assertTrue((self.tmp / "extra" / "note").exists())
        (self.tmp / "extra" / "note").unlink()
        self.act("worktree", name="extra")
        self.assertFalse((self.tmp / "extra").exists())
        self.assertTrue(self.exists("side") and self.repo.exists())
        with self.assertRaises(gg.GardenerError):
            self.act("worktree", name="work")                                  # the main folder

    def test_resolve_conflicts(self):
        for name in ("one", "two", "three"):
            (self.repo / name).write_text("start\n")
        self.commit("files")
        self.git("push", "-q")
        self.git("switch", "-qc", "clash")
        for name in ("one", "two"):
            (self.repo / name).write_text("branch\n")
        (self.repo / "three").unlink()
        self.git("add", "-A")
        self.git("commit", "-qm", "branch side")
        self.git("switch", "-q", "main")
        for name in ("one", "two", "three"):
            (self.repo / name).write_text("base\n")
        self.git("commit", "-qam", "base side")
        self.git("push", "-q")
        garden = self.garden()
        b = next(b for b in garden.branches if b.label == "clash")
        files = {f["path"]: f for f in gg.read_conflicts(gg.Git(str(self.repo)), b)}
        self.assertEqual(sorted(files), ["one", "three", "two"])
        self.assertIn("<<<<<<<", files["one"]["text"])
        self.assertEqual((files["three"]["in_branch"], files["three"]["in_base"]), (False, True))
        old, main = b.sha, self.git("rev-parse", "main")
        for choices in ({}, {"one": {"text": files["one"]["text"]}, "two": {"side": "base"}, "three": {"side": "branch"}}):
            with self.assertRaises(gg.GardenerError):
                self.act("resolve", "clash", choices=choices)
            self.assertEqual(self.git("rev-parse", "clash"), old)
        done = self.act("resolve", "clash", choices={"one": {"text": "both\n"}, "two": {"side": "base"}, "three": {"side": "branch"}})
        self.assertEqual((self.git("show", "clash:one"), self.git("show", "clash:two")), ("both", "base"))
        self.assertNotIn("three", self.git("ls-tree", "--name-only", "clash").split())
        self.assertEqual(self.git("rev-parse", "main"), main)
        self.assertNotIn("conflicts", self.scan()["clash"].states)
        self.git("push", "-q", "-u", "origin", f"{old}:refs/heads/clash")             # an older copy with the conflict
        self.git("branch", "-q", "--set-upstream-to=origin/clash", "clash")
        found = gg.limbs(self.garden().branches)["clash"]
        self.assertEqual((found.status, found.health), ("active", 1))                  # the newer local copy counts
        subprocess.run(done["undo"], shell=True, cwd=self.repo, check=True, capture_output=True)
        self.assertEqual(self.git("rev-parse", "clash"), old)

    def test_rebase_of_a_local_only_branch_is_confirmed(self):
        self.branch("feature", push=False)
        self.commit("newer")
        before = self.garden()
        done = self.act("rebase", "feature")
        git = gg.Git(str(self.repo))
        self.assertEqual(gg.verify(git, before, [], self.garden(), done["expect"])["result"], "confirmed")
        self.git("branch", "-f", "feature", "main")
        self.assertEqual(gg.verify(git, before, [], self.garden(), done["expect"])["result"], "failed")

    def test_suggestion_mode_never_changes_anything(self):
        self.branch("done")
        self.merge("done")
        self.branch("risky", push=False)
        self.git("tag", "v1")
        other = self.tmp / "other"
        self.git("clone", "-q", str(self.origin), str(other), cwd=self.tmp)       # somebody else pushes
        for name in ("done", "brand-new"):
            self.git("switch", "-q", *(["-c"] if name == "brand-new" else []), name, cwd=other)
            self.git("commit", "-q", "--allow-empty", "-m", "new", cwd=other)
            self.git("push", "-q", "origin", name, cwd=other)

        def everything():
            return {str(p.relative_to(self.tmp)): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for root in (self.repo, self.origin) for p in sorted(root.rglob("*"))}

        before = everything()
        board, port = self.dashboard("suggest")
        state = self.wait_for(board)
        self.assertEqual((state["mode"], state["phase"]), ("suggest", "ready"))
        self.assertIn("2 remote branches changed since your last fetch", state["warnings"][0])
        advice = {b["branch"]: b["recommendation"] for b in state["branches"]}
        self.assertEqual((advice["done"], advice["origin/done"]), ("delete", "review"))   # the remote has newer work
        self.assertTrue(all(b["command"] for b in state["branches"] if b["status"] != "protected"))
        merged = next(s for s in state["suggestions"] if s["id"] == "unpushed")
        self.assertTrue(merged["commands"][0]["does"])
        auth = {"X-Gardener-Token": board.token}
        items = [{"ref": b["ref"], "sha": b["sha"]} for b in state["branches"]]
        target = next(i for i in items if i["ref"] == "refs/heads/risky")
        for path, body in (("/api/clean", {"items": items, "remote": True, "approved": [i["ref"] for i in items]}),
                           ("/api/settings", {"stale_days": 1, "dead_days": 2}),
                           *(("/api/act", {**target, "kind": kind, "name": "v1"}) for kind in
                             ("rebase", "merge", "forward", "keep", "create", "rename", "tag", "worktree", "worktrees", "resolve"))):
            status, text = self.ask(port, "POST", path, body, **auth)
            self.assertEqual(status, 409, (path, body, text))
            self.assertIn("never changes the repository", text)
        for path, body in (("/api/compare", target), ("/api/conflicts", target), ("/api/plan", {**target, "kind": "rebase"}),
                           ("/api/export", {"format": "html"}), ("/api/scan", {})):
            self.assertEqual(self.ask(port, "POST", path, body, **auth)[0], 200, path)
        self.wait_for(board)
        self.assertEqual(self.ask(port, "GET", "/api/history", **auth)[0], 200)
        self.assertEqual(everything(), before)

    def test_modes(self):
        board, port = self.dashboard("suggest")
        self.wait_for(board)
        auth = {"X-Gardener-Token": board.token}
        self.assertEqual(gg.Dashboard(gg.Git(str(self.repo)), {}).mode, "suggest")        # the safe one is the default
        status, text = self.ask(port, "POST", "/api/mode", {"mode": "auto"}, **auth)
        self.assertEqual(status, 409)
        self.assertIn("in progress", text)
        self.assertEqual(self.ask(port, "POST", "/api/mode", {"mode": "guided"}, **auth)[0], 409)
        self.assertEqual(self.ask(port, "POST", "/api/mode", {"mode": "manual"})[0], 403)
        self.assertEqual(board.mode, "suggest")
        self.assertEqual(self.ask(port, "POST", "/api/mode", {"mode": "manual"}, **auth)[0], 200)
        self.assertEqual(self.wait_for(board)["mode"], "manual")

    def test_csv_is_safe_for_spreadsheets(self):
        self.branch("=1+1")
        path = self.tmp / "r.csv"
        self.assertEqual(self.run_cli("report", "-o", str(path))[0], 0)
        self.assertIn("\n'=1+1,active", path.read_text())

    def test_dashboard_actions_are_planned_verified_and_recorded(self):
        self.branch("feature")
        self.commit("newer")
        self.git("push", "-q")
        board, port = self.dashboard()
        state = self.wait_for(board)
        b = next(b for b in state["branches"] if b["branch"] == "feature")
        auth, body = {"X-Gardener-Token": board.token}, {"kind": "rebase", "ref": b["ref"], "sha": b["sha"]}
        status, text = self.ask(port, "POST", "/api/plan", body, **auth)
        self.assertEqual((status, json.loads(text)["blocked"]), (200, ""))
        self.assertEqual(self.git("rev-parse", "feature"), b["sha"])                # a plan changes nothing
        self.assertEqual(self.ask(port, "POST", "/api/compare", body, **auth)[0], 200)
        self.assertEqual(self.ask(port, "POST", "/api/act", body, **auth)[0], 200)
        state = self.wait_for(board)
        self.assertNotEqual(self.git("rev-parse", "feature"), b["sha"])
        self.assertEqual(state["check"]["result"], "confirmed")
        status, text = self.ask(port, "GET", "/api/history", **auth)
        self.assertEqual([s["kind"] for s in json.loads(text)["sessions"]], ["rebase"])
        self.assertEqual(self.ask(port, "POST", "/api/act", body, **auth)[0], 409)    # the old commit is refused
        for path in ("/api/act", "/api/plan", "/api/compare", "/api/settings", "/api/export"):
            self.assertEqual(self.ask(port, "POST", path, body)[0], 403, path)
        self.assertEqual(self.ask(port, "GET", "/api/history")[0], 403)
        self.assertEqual(self.ask(port, "POST", "/api/settings", {"stale_days": 5, "dead_days": 9}, **auth)[0], 200)
        self.assertEqual((self.wait_for(board)["stale_days"], board.garden.dead_days), (5, 9))
        self.assertEqual(self.ask(port, "POST", "/api/export", {"format": "csv"}, **auth)[0], 200)

    # cleaning

    def test_dry_run_deletes_nothing(self):
        self.branch("feature")
        self.merge("feature")
        for extra in (["--dry-run", "--yes"], []):    # without --yes, a script gets only the dry run
            code, out = self.run_cli("clean", "--merged", *extra)
            self.assertEqual(code, 0)
            self.assertIn("Would delete 1 branch:", out)
            self.assertTrue(self.exists("feature"))

    def test_yes_deletes_merged_and_keeps_risky(self):
        self.branch("done", days=50)
        self.merge("done")
        self.branch("risky", days=50)
        code, out = self.run_cli("clean", "--merged", "--stale", "--yes")
        self.assertEqual(code, 0, out)
        self.assertFalse(self.exists("done"))
        self.assertTrue(self.exists("done", remote=True))      # remotes are opt-in
        self.assertTrue(self.exists("risky"))
        self.assertIn("1 deleted, 1 kept", out)

    def test_approve_one_branch_and_restore_from_report(self):
        sha = self.branch("risky", push=False)
        self.branch("other", push=False)
        code, out = self.run_cli("clean", "risky", "other", "--approve", "risky", "--yes")
        self.assertEqual(code, 0, out)
        self.assertFalse(self.exists("risky"))
        self.assertTrue(self.exists("other"))
        report = next((self.repo / ".git/gardener").glob("*.md")).read_text()
        restore = next(line for line in report.splitlines() if line.startswith("git branch"))
        subprocess.run(restore, shell=True, cwd=self.repo, check=True)
        self.assertEqual(self.git("rev-parse", "risky"), sha)

    def test_remote_delete_and_restore(self):
        sha = self.branch("feature")
        self.merge("feature")
        code, out = self.run_cli("clean", "--merged", "--scope", "all", "--yes",
                                 "--report", str(self.tmp / "r.json"))
        self.assertEqual(code, 0, out)
        self.assertFalse(self.exists("feature") or self.exists("feature", remote=True))
        cleanup = json.loads((self.tmp / "r.json").read_text())["cleanup"]
        for item in cleanup:
            subprocess.run(item["restore"], shell=True, cwd=self.repo, check=True, capture_output=True)
        self.assertEqual(self.git("rev-parse", "feature", cwd=self.origin), sha)

    def test_remote_that_moved_after_the_scan_is_kept(self):
        self.branch("feature")
        self.merge("feature")
        git = gg.Git(str(self.repo))
        b = next(b for b in gg.scan(git).branches if b.label == "origin/feature")
        other = self.tmp / "other"
        self.git("clone", "-q", "-b", "feature", str(self.origin), str(other), cwd=self.tmp)
        self.git("commit", "-q", "--allow-empty", "-m", "new work", cwd=other)
        self.git("push", "-q", cwd=other)
        self.assertIn("rejected", gg.delete_branch(git, b))
        self.assertTrue(self.exists("feature", remote=True))

    def test_local_branch_that_moved_after_the_scan_is_kept(self):
        self.branch("feature")
        self.merge("feature")
        git = gg.Git(str(self.repo))
        b = next(b for b in gg.scan(git).branches if b.label == "feature")
        self.git("switch", "-q", "feature")
        self.commit("new")
        self.git("switch", "-q", "main")
        self.assertIn("changed", gg.delete_branch(git, b))
        self.assertTrue(self.exists("feature"))

    def test_interactive_flow(self):
        self.branch("done")
        self.merge("done")
        self.branch("risky")
        self.branch("wanted")
        # Order shown: done, risky, wanted. Approve only 'risky', then confirm.
        code, out = self.run_cli("clean", answers=["9", "1-3", "risky", "", "delete"])
        self.assertEqual(code, 0, out)
        self.assertIn("outside 1-3", out)
        self.assertEqual([self.exists(n) for n in ("done", "risky", "wanted")], [False, False, True])

    def test_interactive_cancel(self):
        self.branch("done")
        self.merge("done")
        code, out = self.run_cli("clean", answers=["safe", "no"])
        self.assertIn("Cancelled", out)
        self.assertTrue(self.exists("done"))

    def test_reports_escape_names(self):
        self.branch("a<b>|c")
        for suffix, expected in ((".html", "a&lt;b&gt;|c"), (".md", "a<b>\\|c"), (".json", "a<b>|c")):
            path = self.tmp / f"out{suffix}"
            self.assertEqual(self.run_cli("report", "-o", str(path))[0], 0)
            self.assertIn(expected, path.read_text())

    def test_unreachable_remote_and_bad_input(self):
        self.git("remote", "set-url", "origin", str(self.tmp / "missing.git"))
        code, out = self.run_cli("scan")
        self.assertEqual(code, 0)
        self.assertIn("Could not refresh remote 'origin'", out)
        self.assertEqual(self.run_cli("clean", "nope", "--yes")[0], 2)
        self.assertEqual(self.run_cli("clean", "--yes")[0], 2)
        self.assertEqual(self.run_cli("scan", "--base", "nope")[0], 2)

    # undo, and the commands that only look

    def everything(self):
        """All references here and on the server, and the branch settings."""
        refs = "for-each-ref", "--format=%(refname) %(objectname)"
        return self.git(*refs), self.git(*refs, cwd=self.origin), sorted(self.git("config", "--local", "--list").splitlines())

    def test_undo_brings_back_exactly_what_was_deleted(self):
        self.branch("done")
        self.merge("done")
        self.branch("lost", days=50)
        self.git("push", "-q", "origin", "--delete", "lost")
        self.git("update-ref", "refs/remotes/origin/lost", "lost")            # a leftover reference
        self.branch("mine", push=False)
        before, facts = self.everything(), {k: b.as_dict() for k, b in self.scan().items()}
        code, out = self.run_cli("clean", "done", "origin/done", "lost", "origin/lost", "mine", "--yes",
                                 *(f"--approve={n}" for n in ("lost", "origin/lost", "mine")))
        self.assertIn("5 deleted", out)
        code, out = self.run_cli("undo", "--yes", "--remote")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.everything(), before)
        after = {k: b.as_dict() for k, b in self.scan().items()}
        for name in facts:                        # a deleted reflog does not come back, so activity may look older
            self.assertEqual((after[name]["status"], after[name]["sha"]), (facts[name]["status"], facts[name]["sha"]))
        entry = self.last_session()
        self.assertEqual((entry["kind"], entry["verification"]["result"]), ("undo", "confirmed"))
        self.assertIn("The remote has its branches again", out)
        self.assertIn("Nothing to undo", self.run_cli("undo", "--yes")[1])

    def test_undo_needs_consent_and_asks_separately_for_the_remote(self):
        self.branch("done")
        self.merge("done")
        self.run_cli("clean", "--merged", "--scope", "all", "--yes")
        for args, answers in ((["--dry-run", "--yes"], None), ([], None), ([], ["n", "n"]), ([], ["", ""])):
            before = self.everything()
            self.assertIn("Nothing was changed", self.run_cli("undo", *args, answers=answers)[1])
            self.assertEqual(self.everything(), before)
        code, out = self.run_cli("undo", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("Add --remote", out)
        self.assertTrue(self.exists("done"))
        self.assertFalse(self.exists("done", remote=True))
        code, out = self.run_cli("undo", answers=["y"])                       # only the remote copy is left to ask about
        self.assertEqual(code, 0, out)
        self.assertTrue(self.exists("done", remote=True))

    def test_undo_never_replaces_a_branch(self):
        for name in ("one", "two"):
            self.branch(name)
            self.merge(name)
        self.run_cli("clean", "--merged", "--scope", "all", "--yes")
        self.git("branch", "one", "main~1")
        self.git("push", "-q", "origin", "main~1:refs/heads/two")
        code, out = self.run_cli("undo", "--yes", "--remote")
        self.assertEqual(out.count("another branch has this name now"), 2, out)
        self.assertEqual(self.git("rev-parse", "one"), self.git("rev-parse", "main~1"))
        self.assertEqual(self.git("rev-parse", "two", cwd=self.origin), self.git("rev-parse", "main~1"))
        self.assertTrue(self.exists("two") and self.exists("one", remote=True))

    def test_undo_is_refused_when_a_name_is_taken_in_the_meantime(self):
        sha = self.branch("feature", push=False)
        git, other = gg.Git(str(self.repo)), self.git("rev-parse", "main")
        self.git("branch", "-f", "feature", other)
        self.git("push", "-q", "origin", "main:refs/heads/feature")
        self.git("update-ref", "refs/remotes/origin/old", other)
        for ref, remote, gone in (("refs/heads/feature", None, False), ("refs/remotes/origin/feature", "origin", False),
                                  ("refs/remotes/origin/old", "origin", True)):
            b = gg.Branch(ref=ref, name=ref.split("/")[-1], sha=sha, last_commit=0, author="", remote=remote, gone=gone)
            self.assertTrue(gg.restore_branch(git, b), ref)
            self.assertEqual(self.git("rev-parse", ref), other)
        self.assertEqual(self.git("rev-parse", "feature", cwd=self.origin), other)

    def test_undo_says_when_git_has_cleared_out_the_work(self):
        self.branch("gone", push=False)
        self.run_cli("clean", "gone", "--approve", "gone", "--yes")
        self.git("reflog", "expire", "--expire=now", "--all")
        self.git("gc", "-q", "--prune=now")
        code, out = self.run_cli("undo", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("already cleared out its commits", out)
        self.assertFalse(self.exists("gone"))

    def test_undo_walks_back_and_refuses_other_entries(self):
        for name in ("first", "second"):
            self.branch(name, push=False)
            self.run_cli("clean", name, "--approve", name, "--yes")
        oldest = gg.read_history(gg.Git(str(self.repo)))["sessions"][-1]["id"]
        self.run_cli("undo", "--yes")
        self.assertEqual((self.exists("first"), self.exists("second")), (False, True))
        self.assertIn("Only cleanups", self.run_cli("undo", self.last_session()["id"], "--yes")[1])
        path = self.repo / ".git/gardener/history" / f"{oldest}.json"
        good = path.read_text()
        for change in ({"ref": "refs/heads/main"}, {"sha": "--all"}, {"remote": "--upload-pack=x"}, {"upstream": None}):
            entry = json.loads(good)
            entry["actions"][0].update(change)
            path.write_text(json.dumps(entry))
            code, out = self.run_cli("undo", oldest, "--yes")
            self.assertEqual(code, 2, change)
            self.assertIn("cannot be undone automatically", out)
        path.write_text(good)
        self.assertEqual(self.run_cli("undo", oldest, "--yes")[0], 0)
        self.assertTrue(self.exists("first"))

    def test_undo_changes_nothing_when_it_cannot_be_recorded(self):
        self.branch("risky", push=False)
        self.run_cli("clean", "risky", "--approve", "risky", "--yes")
        with mock.patch.object(gg, "save_session", side_effect=gg.GardenerError("disk full")):
            code, out = self.run_cli("undo", "--yes")
        self.assertEqual(code, 2)
        self.assertFalse(self.exists("risky"))

    # sync

    def colleague(self, name, file, text="theirs", *git):
        """Somebody else pushes a commit to a branch, from another clone."""
        other = self.tmp / "other"
        if not other.exists():
            self.git("clone", "-q", str(self.origin), str(other), cwd=self.tmp)
        self.git("fetch", "-q", cwd=other)
        self.git("switch", "-q", "-C", name, f"origin/{name}", cwd=other)
        (other / file).write_text(text)
        self.git("add", ".", cwd=other)
        self.git("commit", "-qm", f"colleague: {file}", *git, cwd=other)
        self.git("push", "-q", "--force", "origin", name, cwd=other)
        return self.git("rev-parse", "HEAD", cwd=other)

    def commit_on(self, name, file, text="mine"):
        self.git("switch", "-q", name)
        (self.repo / file).write_text(text)
        self.git("add", ".")
        self.git("commit", "-qm", f"mine: {file}")
        self.git("switch", "-q", "main")
        return self.git("rev-parse", name)

    def test_sync_merges_both_sides_and_never_pushes(self):
        self.branch("both")
        self.branch("late")
        theirs, late = self.colleague("both", "their-file"), self.colleague("late", "new-file")
        mine = self.commit_on("both", "my-file")
        server = self.everything()[1]
        code, out = self.run_cli("sync", "--yes")
        self.assertEqual(code, 0, out)
        for sha in (mine, theirs):
            self.git("merge-base", "--is-ancestor", sha, "both")
        self.assertEqual(self.git("rev-parse", "late"), late)
        self.assertEqual(self.everything()[1], server)
        self.assertEqual((self.git("status", "--porcelain"), self.git("worktree", "list").count("\n")), ("", 0))
        self.assertIn("git push origin both\n", out)
        self.assertNotIn("git push origin late", out)
        entry = self.last_session()
        self.assertEqual((entry["kind"], entry["verification"]["result"]), ("sync", "confirmed"))
        undo = next(a["restore"] for a in entry["actions"] if a["branch"] == "both")
        subprocess.run(undo, shell=True, cwd=self.repo, check=True, capture_output=True)
        self.assertEqual(self.git("rev-parse", "both"), mine)

    def test_sync_of_the_open_branch_needs_a_clean_folder(self):
        theirs = self.colleague("main", "their-file")
        self.commit("my-file")
        (self.repo / "base").write_text("unsaved")
        mine = self.git("rev-parse", "main")
        code, out = self.run_cli("sync", "main", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("uncommitted changes", out)
        self.assertEqual((self.git("rev-parse", "main"), (self.repo / "base").read_text()), (mine, "unsaved"))
        self.git("restore", "base")
        self.assertEqual(self.run_cli("sync", "main", "--yes")[0], 0)
        self.git("merge-base", "--is-ancestor", theirs, "main")
        self.assertEqual((self.repo / "their-file").read_text(), "theirs")

    def test_main_that_left_its_remote_copy_is_noticed(self):
        self.colleague("main", "their-file")
        self.assertIn("behind-upstream", self.scan()["main"].states)
        self.commit("my-file")
        garden = self.garden()
        main = next(b for b in garden.branches if b.label == "main")
        self.assertIn("diverged", main.states)
        self.assertEqual((main.recommendation, main.health), ("keep", 0.5))
        self.assertIn("diverged", [s["id"] for s in gg.suggestions(garden)])
        self.git("switch", "-qc", "topic", "origin/main")                     # tracks main, but is no copy of it
        self.assertFalse({"diverged", "behind-upstream"} & set(self.scan()["topic"].states))

    def test_sync_asks_first_and_stops_at_conflicts(self):
        for name in ("clash", "fine"):
            self.branch(name)
            self.colleague(name, "shared")
        self.commit_on("clash", "shared")
        self.commit_on("fine", "other")
        self.git("fetch", "-q")
        before, objects = self.everything(), self.git("count-objects", "-v")
        for args, answers in ((["--dry-run", "--yes"], None), ([], None), ([], ["n"]), ([], [""])):
            out = self.run_cli("sync", *args, answers=answers)[1]
            self.assertIn("Both sides changed shared differently", out)
            self.assertEqual((self.everything(), self.git("count-objects", "-v")), (before, objects))
        code, out = self.run_cli("sync", answers=["y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.scan()["clash"].upstream_behind, 1)
        self.assertEqual(self.scan()["fine"].upstream_behind, 0)
        self.assertEqual(self.run_cli("sync", "clash", "--yes")[0], 1)

    def test_sync_does_not_bring_back_rewritten_commits(self):
        for name in ("amended", "forced", "copied"):
            self.branch(name)
        self.git("switch", "-q", "amended")
        (self.repo / "amended-0").write_text("better")
        self.git("commit", "-qa", "--amend", "-m", "better")
        self.git("switch", "-q", "main")
        self.git("fetch", "-q")
        self.colleague("forced", "forced-0", "better", "--amend")
        self.git("switch", "-q", "copied")                                    # the same change under another id, and no reflog
        self.git("commit", "-q", "--amend", "-m", "reworded")
        self.git("switch", "-q", "main")
        (self.repo / ".git/logs/refs/heads/copied").unlink()
        before = self.git("for-each-ref", "refs/heads")
        code, out = self.run_cli("sync", "--yes")
        self.assertEqual(code, 1, out)
        for text in ("You rewrote it here", "origin/forced was rewritten by a force-push", "same changes under different commit ids"):
            self.assertIn(text, out)
        self.assertEqual(self.git("for-each-ref", "refs/heads"), before)
        garden = self.garden()
        plan = gg.plan_action(gg.Git(str(self.repo)), garden, "sync", next(b for b in garden.branches if b.label == "amended"))
        self.assertNotIn("git merge", " ".join(plan["commands"]))
        push = next(line for line in out.splitlines() if "You rewrote it here" in line).split("run: ")[1]
        late = self.colleague("amended", "surprise")                          # the printed push must not delete newer work
        self.assertNotEqual(subprocess.run(push, shell=True, cwd=self.repo, capture_output=True).returncode, 0)
        self.assertEqual(self.git("rev-parse", "amended", cwd=self.origin), late)

    def test_sync_leaves_a_branch_that_is_being_rebased(self):
        self.branch("busy", commits=2)
        self.colleague("busy", "their-file")
        self.git("switch", "-q", "busy")
        mine = self.git("rev-parse", "busy")
        with mock.patch.dict(os.environ, GIT_SEQUENCE_EDITOR="sed -i 1s/pick/edit/"):
            subprocess.run(["git", "rebase", "-qi", "HEAD~1"], cwd=self.repo, capture_output=True, check=True)
        code, out = self.run_cli("sync", "busy", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("busy is being rebased now", out)
        self.assertEqual(self.git("rev-parse", "busy"), mine)

    def test_sync_with_nothing_to_do_or_a_wrong_name(self):
        self.branch("feature")
        self.assertIn("Nothing to sync", self.run_cli("sync", "--yes")[1])
        self.assertEqual(self.run_cli("sync", "nope", "--yes")[0], 2)
        with self.assertRaisesRegex(gg.GardenerError, "nothing that is missing"):
            self.act("sync", "feature")

    def test_tree_why_and_check(self):
        self.branch("done", days=40)
        self.merge("done")
        self.branch("busy")
        before = self.everything()
        code, out = self.run_cli("tree")
        lines = out.splitlines()
        self.assertEqual(code, 0)
        self.assertLess(next(i for i, l in enumerate(lines) if "busy" in l), next(i for i, l in enumerate(lines) if "done" in l))
        self.assertIn("safe to delete; merged into origin/main", out)
        self.assertIn("┴ main", out)
        code, out = self.run_cli("why", "done")
        self.assertEqual(code, 0)
        self.assertIn("done: Safe to delete", out)
        self.assertIn("done and origin/done", out)
        self.assertIn("garden clean done", out)
        self.assertNotIn("Delete it", self.run_cli("why", "origin/busy")[1])
        self.assertIn("Keep it", self.run_cli("why", "main")[1])
        code, out = self.run_cli("why", "dnoe")
        self.assertEqual(code, 2)
        self.assertIn("Did you mean done?", out)
        code, out = self.run_cli("check")                                     # 2 of 3 branches are healthy
        self.assertEqual(code, 1)
        self.assertIn("health 66 of 100, at least 70 needed", out)
        self.assertIn("merged and no longer needed: done", out)
        self.assertEqual(self.run_cli("check", "--min-health", "66")[0], 0)
        self.assertEqual(self.run_cli("check", "--min-health", "101")[0], 2)
        self.assertEqual(self.everything(), before)

    def test_garden_command_works_through_a_link(self):
        link, page = self.tmp / "bin/garden", self.tmp / "tree.html"
        link.symlink_to(Path(gg.__file__).resolve())
        done = subprocess.run(["garden", "dashboard", "--save", page], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Git Gardener", page.read_text())
        self.assertIn("usage: garden ", subprocess.run(["garden", "-h"], capture_output=True, text=True).stdout)

    # dashboard

    def dashboard(self, mode="manual"):
        board = gg.Dashboard(gg.Git(str(self.repo)), {})
        board.mode = mode
        server = gg.make_server(board)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.wait_for, board)
        board.start_scan()
        return board, server.server_port

    def wait_for(self, board):
        for _ in range(400):
            if board.phase != "scanning" and not board.busy.locked():
                return board.state()
            time.sleep(0.025)
        self.fail("the scan did not finish")

    def ask(self, port, method, path, body=None, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        self.addCleanup(connection.close)
        connection.request(method, path, body and json.dumps(body), headers)
        response = connection.getresponse()
        return response.status, response.read().decode()

    def test_dashboard_scans_and_cleans(self):
        self.branch("done")
        self.merge("done")
        self.branch("risky")
        board, port = self.dashboard()
        state = self.wait_for(board)
        self.assertEqual((state["phase"], state["bases"]), ("ready", ["main"]))
        items = [{"ref": b["ref"], "sha": b["sha"]} for b in state["branches"]]    # everything, main included
        auth = {"X-Gardener-Token": board.token}
        status, text = self.ask(port, "POST", "/api/clean", {"items": items}, **auth)
        self.assertEqual(status, 200, text)
        outcome = {r["branch"]: r["outcome"] for r in json.loads(text)["results"]}
        self.assertEqual({b for b, o in outcome.items() if o == "deleted"}, {"done"})
        self.assertTrue(self.exists("done", remote=True) and self.exists("risky") and self.exists("main"))
        names = [b["branch"] for b in self.wait_for(board)["branches"]]
        self.assertEqual(sorted(names), ["main", "origin/done", "origin/main", "origin/risky", "risky"])
        remote = [i for i in items if i["ref"] in ("refs/remotes/origin/done", "refs/heads/risky")]
        status, text = self.ask(port, "POST", "/api/clean",
                                {"items": remote, "remote": True, "approved": ["refs/heads/risky"]}, **auth)
        self.assertEqual(status, 200, text)
        self.assertFalse(self.exists("done", remote=True) or self.exists("risky"))

    def test_dashboard_refuses_a_changed_branch(self):
        self.branch("done")
        self.merge("done")
        board, port = self.dashboard()
        self.wait_for(board)
        status, text = self.ask(port, "POST", "/api/clean", {"items": [{"ref": "refs/heads/done", "sha": "0" * 40}]},
                                **{"X-Gardener-Token": board.token})
        self.assertEqual(status, 409, text)
        self.assertTrue(self.exists("done"))
        self.assertFalse(board.busy.locked())

    def test_dashboard_needs_the_token_and_a_local_host(self):
        board, port = self.dashboard()
        good = {"X-Gardener-Token": board.token}
        self.assertEqual(self.ask(port, "GET", "/api/state", **good)[0], 200)
        self.assertEqual(self.ask(port, "GET", f"/?token={board.token}")[0], 200)
        for method, path, headers in (("GET", "/", {}), ("GET", "/api/state", {}), ("POST", "/api/clean", {}),
                                      ("GET", "/api/state", {**good, "Host": "evil.test"})):
            self.assertEqual(self.ask(port, method, path, **headers)[0], 403, path)

    # setup problems

    def test_git_that_is_missing_or_too_old(self):
        folder = self.tmp / "old-git"
        folder.mkdir()
        for version, code in (("git version 2.34.1", 2), ("git version 2.37.0.windows.1", 2), ("git version 1.9", 2), (None, 2)):
            if version:
                (folder / "git").write_text(f"#!/bin/sh\necho '{version}'\n")
                (folder / "git").chmod(0o755)
            else:
                (folder / "git").unlink()
            done = subprocess.run([sys.executable, gg.__file__, "tree"], cwd=self.repo, env={**os.environ, "PATH": str(folder)},
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, code)
            self.assertIn("2.38 or newer" if version else "Git is not installed", done.stderr)
            self.assertIn("#install-python-and-git", done.stderr)
            self.assertNotIn("Traceback", done.stderr)
        for version in ("git version 2.38.0", "git version 2.39.5 (Apple Git-154)", "git version 3.0.1", "something else"):
            with mock.patch("gitgardener.subprocess.run", return_value=mock.Mock(stdout=version)):
                gg.check_git()

    def test_python_that_is_too_old(self):
        code = ("import sys, runpy; sys.version_info = (3, 9, 6); sys.version = '3.9.6 (default)'; "
                f"runpy.run_path({gg.__file__!r}, run_name='__main__')")
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn("needs Python 3.10 or newer, and this is 3.9.6", done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    def test_a_console_without_emoji(self):
        env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
        done = subprocess.run([sys.executable, gg.__file__, "tree", "--no-pr"], cwd=self.repo, env=env, capture_output=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    # choosing a repository

    def chooser(self):
        board = gg.Dashboard(None, {})
        server = gg.make_server(board)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.wait_for, board)
        port = server.server_port

        def post(path, body, **headers):
            status, text = self.ask(port, "POST", path, body, **{"X-Gardener-Token": board.token, **headers})
            return status, json.loads(text)
        return board, port, post

    def test_choose_a_repository_and_change_it(self):
        self.branch("feature")
        board, port, post = self.chooser()
        auth = {"X-Gardener-Token": board.token}
        self.assertEqual(json.loads(self.ask(port, "GET", "/api/state", **auth)[1])["phase"], "choose")
        for path in ("/api/scan", "/api/mode", "/api/clean", "/api/act"):          # nothing works before the choice
            self.assertEqual(post(path, {"mode": "manual", "items": []}), (409, {"error": "Choose a repository first."}))
        self.assertEqual(self.ask(port, "GET", "/api/history", **auth)[0], 409)
        self.assertEqual(post("/api/open", {"path": f'  "{self.repo}/" '}), (200, {"opened": True}))
        state = self.wait_for(board)
        self.assertEqual((state["phase"], state["mode"], state["path"]), ("ready", "suggest", str(self.repo)))
        self.assertIn("feature", [b["name"] for b in state["branches"]])

        twin = self.tmp / "twin"                                                   # a second clone has the same commits
        self.git("clone", "-q", str(self.origin), str(twin), cwd=self.tmp)
        self.git("branch", "feature", "origin/feature", cwd=twin)
        old = {"X-Gardener-Opened": str(state["opened"])}
        self.assertTrue(post("/api/open", {"path": str(twin)})[1]["opened"])
        self.assertEqual(self.wait_for(board)["path"], str(twin))
        self.assertEqual(post("/api/mode", {"mode": "manual"})[0], 200)
        self.wait_for(board)
        feature = {"items": [{"ref": "refs/heads/feature", "sha": self.git("rev-parse", "feature")}], "approved": ["refs/heads/feature"]}
        status, answer = post("/api/clean", feature, **old)                        # the page of the first one is still open
        self.assertEqual((status, "Another repository" in answer["error"]), (409, True))
        self.assertTrue(self.git("branch", "--list", "feature", cwd=twin))
        self.assertTrue(post("/api/open", {"path": str(self.repo)})[1]["opened"])
        self.assertEqual(self.wait_for(board)["mode"], "suggest")                  # never manual without asking again

    def test_choosing_something_else_is_explained(self):
        empty, plain, broken = (self.tmp / n for n in ("empty", "plain", "broken"))
        for folder in (empty, plain, broken / ".git"):
            folder.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", empty], check=True)
        board, _, post = self.chooser()
        for path, reason in (("", "Enter the path"), ("   ", "Enter the path"), (f"{self.tmp}/missing", "no such folder"),
                             (f"{self.repo}/base", "a file, not a folder"), (str(plain), "not a Git repository"),
                             (str(empty), "no commits yet"), (str(broken), "damaged"), ("repo", "full path"),
                             ("https://github.com/a/b.git", "web address"), ("git@github.com:a/b.git", "web address"),
                             ("/x\0y", "not a valid path"), ("/" + "x" * 5000, "not a valid path"),
                             ("~nobody-here/x", "not a valid path")):
            status, answer = post("/api/open", {"path": path})
            self.assertEqual(status, 409, path[:40])
            self.assertIn(reason, answer["error"])
        for body in ({}, {"path": 5}, {"path": None}):
            self.assertEqual(post("/api/open", body)[0], 400)
        self.assertEqual((board.git, board.phase, board.busy.locked()), (None, "choose", False))

    @unittest.skipIf(not hasattr(os, "geteuid") or os.geteuid() == 0, "needs a user without full rights")
    def test_choosing_a_locked_folder(self):
        locked = self.tmp / "locked"
        locked.mkdir(mode=0)
        self.addCleanup(locked.chmod, 0o700)
        _, _, post = self.chooser()
        for route in ("/api/open", "/api/folders"):
            self.assertIn("no permission", post(route, {"path": str(locked)})[1]["error"])

    def test_choosing_near_a_repository_offers_the_right_one(self):
        (self.repo / "src").mkdir()
        board, _, post = self.chooser()
        for path in (self.repo / "src", self.repo / ".git"):
            answer = post("/api/open", {"path": str(path)})[1]
            self.assertEqual((answer["opened"], answer["instead"]), (False, [str(self.repo)]))
        answer = post("/api/open", {"path": str(self.repo.parent)})[1]
        self.assertFalse(answer["opened"])
        self.assertIn(str(self.repo), answer["instead"])
        self.assertIsNone(board.git)

    def test_folder_list(self):
        for name in ("b-plain", "a-plain", ".hidden", "z-repo/.git"):
            (self.tmp / "work" / name).mkdir(parents=True)
        (self.tmp / "work/file").write_text("x")
        _, port, post = self.chooser()
        status, found = post("/api/folders", {"path": str(self.tmp / "work")})
        self.assertEqual([(f["name"], f["repo"]) for f in found["folders"]], [("z-repo", True), ("a-plain", False), ("b-plain", False)])
        self.assertEqual((found["parent"], post("/api/folders", {"path": "/"})[1]["parent"]), (str(self.tmp), ""))
        self.assertEqual(self.ask(port, "POST", "/api/folders", {"path": "/"})[0], 403)       # not without the token

    def test_first_suggestion(self):
        with mock.patch("gitgardener.Path.cwd", return_value=self.repo):
            self.assertEqual(gg.starting_point(), (str(self.repo), self.repo.parent))
            with mock.patch("gitgardener.HERE", self.repo):                                   # Git Gardener's own folder
                self.assertEqual(gg.starting_point(), ("", self.repo.parent))
        with mock.patch("gitgardener.Path.cwd", return_value=self.tmp):
            self.assertEqual(gg.starting_point(), ("", self.tmp))

    def test_starting_without_a_command_or_a_repository(self):
        with mock.patch("gitgardener.serve_dashboard", return_value=0) as serve:
            self.assertEqual(gg.main([]), 0)
            self.assertIsNone(serve.call_args.args[0])
            with contextlib.chdir(self.tmp) if hasattr(contextlib, "chdir") else contextlib.nullcontext():
                if hasattr(contextlib, "chdir"):
                    self.assertEqual(gg.main(["dashboard"]), 0)
                    self.assertIsNone(serve.call_args.args[0])
            self.assertEqual(gg.main(["dashboard", "-C", str(self.repo)]), 0)
            self.assertEqual(serve.call_args.args[0].path, str(self.repo))
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(gg.main(["dashboard", "-C", str(self.tmp)]), 2)

    def test_dashboard_reports_a_failed_scan(self):
        self.git("config", "gardener.staleDays", "soon")
        board, _ = self.dashboard()
        state = self.wait_for(board)
        self.assertEqual(state["phase"], "error")
        self.assertIn("must be a number", state["error"])

    def test_saved_dashboard_escapes_names(self):
        self.branch("x</script><b>")
        path = self.tmp / "tree.html"
        self.assertEqual(self.run_cli("dashboard", "--save", str(path))[0], 0)
        page = path.read_text()
        self.assertEqual(page.count("</script>"), 1)
        self.assertIn("x\\u003c/script>", page)
        self.assertEqual(self.run_cli("dashboard", "--save", str(self.tmp / "tree.md"))[0], 2)


if __name__ == "__main__":
    unittest.main()
