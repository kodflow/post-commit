"""One promotion on the version 2 policy: what merges it, and all that does not."""

import base64
import contextlib
import io
import json
import unittest
from unittest.mock import patch

from flow_api import APIError
from flow_controller import blob_sha
from promotion import (BOT_LOGIN, SCAN_CHECK, MERGED, READY, RED, REFUSED, WAITING, branch_name, changed_ci_files, judge,
                       main, on_version_2, settle)
from test_flow_policy import example_policy
from test_flow_policy_v2 import FULL, QUICK, policy_v2

HEAD, TRUNK = "abcdef012345" + "0" * 28, "1" * 40
TRIAL, OURS = "3" * 40, "4" * 40
GATE = ".github/workflows/post-commit.yml"
POLICY = ".github/flow-policy.json"
V1 = {"version": 1, "promotion_checks": ["old"]}


class FakeGitHub:
    """A repository with one open promotion, ready to merge unless a test says otherwise.

    A verdict may not depend on GitHub's rules: reading them fails here until
    the promotion is ready, when they say how it merges.
    """

    def __init__(self):
        self.default_branch, self.trunk_sha = "main", TRUNK
        self.events = [{"event": "labeled", "created_at": "2026-12-28T12:00:00Z"}]
        self.compare = "ahead"
        self.pr = {"number": 7, "state": "open", "merged": False, "draft": False, "mergeable": True,
                   "created_at": "2026-12-28T10:00:00Z", "user": {"login": BOT_LOGIN},
                   "base": {"ref": "main", "sha": TRUNK, "repo": {"node_id": "R"}},
                   "head": {"ref": branch_name(HEAD), "sha": HEAD, "repo": {"full_name": "a/b"}}}
        self.files = {(TRUNK, POLICY): policy_v2(), (HEAD, POLICY): policy_v2()}
        self.runs = [self.run(1, FULL), self.run(2, GATE)]
        self.jobs = {1: [self.job("ci-main"), self.job("test")], 2: [self.job("post-commit"),
                                                                      self.job("block-merge", "skipped")]}
        self.statuses, self.writes = [], []
        self.checks = []
        self.merge_answer = {"merged": True, "sha": "m"}
        self.locked, self.on_trunk = True, set()
        self.pr["merge_commit_sha"] = TRIAL
        self.trial = {"tree": {"sha": "tree"}, "parents": [{"sha": TRUNK}, {"sha": HEAD}]}
        self.on_update = lambda: None

    @staticmethod
    def run(number, path, conclusion="success", **changes):
        return {"id": number, "path": path, "status": "completed", "conclusion": conclusion, "run_attempt": 1,
                "head_branch": branch_name(HEAD), "head_repository": {"full_name": "a/b"},
                "created_at": "2026-12-28T10:00:03Z", **changes}

    @staticmethod
    def job(name, conclusion="success"):
        return {"name": name, "status": "completed" if conclusion else "in_progress", "conclusion": conclusion}

    def pages(self, endpoint, field=None, parameters=None):
        if endpoint == "repos/a/b/actions/runs":
            assert parameters == {"head_sha": HEAD, "event": "pull_request"}
            return self.runs
        if endpoint.endswith("/jobs"):
            number, _, attempt = endpoint.split("/runs/")[1].removesuffix("/jobs").partition("/attempts/")
            run = next(item for item in self.runs if item["id"] == int(number))
            assert int(attempt) == run["run_attempt"], "jobs of another attempt"
            return self.jobs[int(number)]
        if endpoint == "repos/a/b/issues/7/events":
            return self.events
        if endpoint == f"repos/a/b/commits/{HEAD}/statuses":
            return self.statuses
        if endpoint == f"repos/a/b/commits/{HEAD}/check-runs":
            assert (field, parameters) == ("check_runs", {"check_name": SCAN_CHECK})
            if isinstance(self.checks, Exception):
                raise self.checks
            return self.checks
        raise AssertionError("unexpected read " + endpoint)

    def request(self, method, endpoint, payload=None):
        if method != "GET":
            self.writes.append((method, endpoint, payload))
            if endpoint.endswith("/merge"):
                if isinstance(self.merge_answer, Exception):
                    raise self.merge_answer
                return self.merge_answer
            if endpoint == "repos/a/b/git/commits":
                return {"sha": OURS}
            if endpoint == "graphql":
                update = {"name": "refs/heads/" + self.default_branch, "beforeOid": TRUNK, "afterOid": OURS, "force": False}
                assert payload["variables"] == {"input": {"repositoryId": "R", "refUpdates": [update]}}
                self.on_update()
                if self.trunk_sha != update["beforeOid"]:
                    raise APIError(endpoint, message="Something went wrong while executing your query")
                self.trunk_sha, self.on_trunk = OURS, {OURS}
                return {}
            self.statuses.insert(0, {**payload, "creator": {"login": BOT_LOGIN}})
            return {}
        if endpoint == "repos/a/b":
            return {"default_branch": self.default_branch}
        if endpoint == "repos/a/b/pulls/7":
            return self.pr
        if endpoint == f"repos/a/b/branches/{self.default_branch.replace('/', '%2F')}":
            return {"commit": {"sha": self.trunk_sha}}
        if endpoint == f"repos/a/b/git/commits/{TRIAL}":
            return self.trial
        if endpoint == f"repos/a/b/rules/branches/{self.default_branch.replace('/', '%2F')}?per_page=1":
            assert self.statuses[0]["state"] == "success", "a verdict that reads the rules"
            if not self.locked:
                raise APIError(endpoint, 403, message="Upgrade to GitHub Pro or make this repository public")
            return []
        if endpoint == f"repos/a/b/compare/{HEAD}...develop?per_page=1":
            if self.compare is None:
                raise APIError(endpoint, 404)
            return {"status": self.compare}
        if endpoint == f"repos/a/b/compare/{HEAD}...{self.trunk_sha}?per_page=1":
            assert self.trunk_sha != TRUNK, "a read that says nothing"
            return {"status": "ahead" if self.trunk_sha in self.on_trunk else "diverged"}
        if endpoint.startswith("repos/a/b/contents/"):
            path, ref = endpoint.removeprefix("repos/a/b/contents/").split("?ref=")
            return self.content(path, ref, endpoint)
        raise AssertionError("unexpected read " + endpoint)

    def content(self, path, ref, endpoint):
        if (ref, path) in self.files:
            value = self.files[ref, path]
            data = value if isinstance(value, bytes) else json.dumps(value).encode()
            return {"path": path, "encoding": "base64", "content": base64.b64encode(data), "sha": blob_sha(data)}
        inside = [{"path": name, "sha": blob_sha(str(value))} for (at, name), value in self.files.items()
                  if at == ref and name.startswith(path + "/")]
        if not inside:
            raise APIError(endpoint, 404)
        return inside

    @property
    def merges(self):
        return [item for item in self.writes if item[0] == "PUT"]


class PromotionCase(unittest.TestCase):
    def setUp(self):
        self.api = FakeGitHub()

    def verdict(self, outcome, reason=None):
        """The verdict, and that applying it merges only a ready promotion."""
        _, decision = judge(self.api, "a/b", 7)
        self.assertEqual((decision.outcome, decision.reason), (outcome, reason or outcome))
        self.assertEqual(self.api.writes, [])
        settle(self.api, "a/b", 7)
        self.assertEqual(len(self.api.merges), int(outcome == READY))
        return decision


class SourceTests(PromotionCase):
    def test_a_green_promotion_merges_with_its_method_and_its_head(self):
        self.verdict(READY)
        self.assertEqual(self.api.merges, [
            ("PUT", "repos/a/b/pulls/7/merge", {"sha": HEAD, "merge_method": "merge"})])

    def test_only_a_promotion_of_the_app_is_judged(self):
        head = self.api.pr["head"]
        for changes, reason in (
                ({"user": {"login": "someone"}}, "not-opened-by-the-app"),
                ({"user": None}, "not-opened-by-the-app"),
                ({"head": {**head, "repo": {"full_name": "fork/b"}}}, "head-in-another-repository"),
                ({"head": {**head, "repo": None}}, "head-in-another-repository"),
                ({"head": {**head, "ref": "develop"}}, "head-is-not-the-commit-named"),
                ({"head": {**head, "ref": "promote/" + "f" * 12}}, "head-is-not-the-commit-named"),
                ({"head": {**head, "ref": "promote/" + HEAD}}, "head-is-not-the-commit-named"),
                ({"base": {"ref": "develop", "sha": TRUNK}}, "base-is-not-the-trunk"),
                ({"draft": True}, "draft"),
                ({"state": "closed"}, "pull-request-closed")):
            with self.subTest(reason=reason, changes=changes):
                self.api = FakeGitHub()
                self.api.pr.update(changes)
                self.verdict(REFUSED, reason)
                self.assertEqual(self.api.writes, [], "a status on a pull request that is no promotion")

    def test_a_merged_promotion_is_over(self):
        self.api.pr.update(merged=True, state="closed")
        self.verdict(MERGED)
        self.assertEqual(self.api.writes, [])

    def test_the_commit_comes_from_develop(self):
        self.api.compare = "identical"
        self.verdict(READY)
        for status in ("behind", "diverged", None):
            with self.subTest(status=status):
                self.api = FakeGitHub()
                self.api.compare = status
                self.verdict(REFUSED, "commit-not-in-develop")

    def test_the_trunk_has_not_moved_since_the_opening(self):
        self.api.trunk_sha = "2" * 40
        self.api.files["2" * 40, POLICY] = policy_v2()
        self.verdict(REFUSED, "trunk-moved")

    def test_conflict_and_mergeability(self):
        self.api.pr["mergeable"] = None
        self.verdict(WAITING, "mergeability-pending")
        self.api = FakeGitHub()
        self.api.pr["mergeable"] = False
        self.verdict(REFUSED, "merge-conflict")


def scan(conclusion="success", status="completed", app="gitguardian"):
    return {"name": SCAN_CHECK, "status": status, "conclusion": conclusion, "app": {"slug": app},
            "html_url": "https://github.test/scan/1"}


class SecretScanTests(PromotionCase):
    """The check run of the secret scanner, another App, on the promoted commit."""

    def test_a_red_scan_makes_the_promotion_red(self):
        for conclusion in ("failure", "timed_out", "cancelled", "action_required"):
            with self.subTest(conclusion=conclusion):
                self.api = FakeGitHub()
                self.api.checks = [scan(conclusion)]
                self.verdict(RED, f"check-{conclusion.replace('_', '-')}: {SCAN_CHECK}")

    def test_one_red_among_several_is_enough(self):
        self.api.checks = [scan(), scan("failure")]
        self.verdict(RED, f"check-failure: {SCAN_CHECK}")

    def test_a_scan_still_going_on_is_waited_for(self):
        for status in ("queued", "in_progress"):
            with self.subTest(status=status):
                self.api = FakeGitHub()
                self.api.checks = [scan(None, status)]
                self.verdict(WAITING, f"scan-not-concluded: {SCAN_CHECK}")

    def test_a_green_neutral_skipped_or_absent_scan_says_nothing(self):
        for checks in ([], [scan("success")], [scan("neutral")], [scan("skipped")],
                       # Another App under the same name is not the scanner.
                       [scan("failure", app="github-actions")]):
            with self.subTest(checks=checks):
                self.api = FakeGitHub()
                self.api.checks = checks
                self.verdict(READY)

    def test_an_error_of_github_is_not_an_absence(self):
        for error in (APIError("x", 403, message="Resource not accessible by integration"), APIError("x", 404), OSError()):
            with self.subTest(error=error):
                self.api = FakeGitHub()
                self.api.checks = error
                with self.assertRaises(type(error)):
                    settle(self.api, "a/b", 7)
                self.assertEqual(self.api.writes, [])


class CheckTests(PromotionCase):
    def test_each_state_of_a_promotion_check(self):
        api_job, api_run = FakeGitHub.job, FakeGitHub.run
        for jobs, run, outcome, reason in (
                ([api_job("ci-main", "failure")], "failure", RED, "check-failure: ci-main"),
                ([api_job("ci-main", "timed_out")], "failure", RED, "check-timed-out: ci-main"),
                ([api_job("ci-main", "cancelled")], "cancelled", RED, "check-cancelled: ci-main"),
                ([api_job("ci-main", "skipped")], "success", REFUSED, "check-skipped: ci-main"),
                ([api_job("ci-main", "neutral")], "success", REFUSED, "check-neutral: ci-main"),
                ([api_job("other")], "success", REFUSED, "check-missing: ci-main"),
                ([api_job("ci-main")] * 2, "success", REFUSED, "check-duplicated: ci-main"),
                # What a red run left out may come back with its failed jobs.
                ([api_job("ci-main", "skipped")], "failure", RED, "check-skipped: ci-main"),
                ([], "cancelled", RED, "check-missing: ci-main"),
                # Green summary, red run: a job no summary waits for.
                ([api_job("ci-main"), api_job("stray", "failure")], "failure", RED, "full-failure"),
                ([api_job("ci-main")], "skipped", REFUSED, "full-skipped")):
            with self.subTest(reason=reason, run=run):
                self.api = FakeGitHub()
                self.api.runs[0] = api_run(1, FULL, run)
                self.api.jobs[1] = jobs
                self.verdict(outcome, reason)

    def test_an_absent_or_running_full_is_waited_for(self):
        del self.api.runs[0]
        self.verdict(WAITING, "full-not-started")
        for status in ("queued", "in_progress", "waiting"):
            self.api = FakeGitHub()
            self.api.runs[0].update(status=status, conclusion=None)
            self.api.jobs[1] = [self.api.job("test", "failure")]
            self.verdict(WAITING, "full-running")

    def test_red_jobs_are_named(self):
        self.api.runs[0]["conclusion"] = "failure"
        self.api.jobs[1] = [self.api.job("ci-main", "failure"), self.api.job("windows", "failure"),
                            self.api.job("linux")]
        self.assertEqual(self.verdict(RED, "check-failure: ci-main").red_jobs, ("ci-main", "windows"))

    def test_the_last_run_and_its_last_attempt_decide(self):
        self.api.runs.insert(0, self.api.run(9, FULL, "failure", run_attempt=2))
        self.api.jobs[9] = [self.api.job("ci-main", "failure")]
        self.verdict(RED, "check-failure: ci-main")
        self.api = FakeGitHub()
        self.api.runs.append(self.api.run(0, FULL, "failure"))
        self.verdict(READY)

    def test_runs_that_did_not_test_this_promotion_are_ignored(self):
        for changes in ({"head_branch": "develop"}, {"head_repository": {"full_name": "fork/b"}},
                        {"head_repository": None},
                        # An abandoned promotion of the same commit, before this one.
                        {"created_at": "2026-12-28T09:59:59Z"}):
            with self.subTest(changes=changes):
                self.api = FakeGitHub()
                self.api.runs[0].update(changes)
                self.verdict(WAITING, "full-not-started")

    def test_a_run_of_an_earlier_opening_proves_nothing(self):
        # Closed, then reopened: the trunk may have moved in between.
        self.api.events += [{"event": "closed", "created_at": "2026-12-28T10:30:00Z"},
                            {"event": "reopened", "created_at": "2026-12-28T11:00:00Z"}]
        self.verdict(WAITING, "full-not-started; check-not-started: post-commit")
        self.api.writes.clear()
        for run in self.api.runs:
            run["created_at"] = "2026-12-28T11:00:00Z"
        self.verdict(READY)

    def test_post_commit_must_be_green(self):
        gate, job = FakeGitHub.run, FakeGitHub.job
        for run, jobs, outcome, reason in (
                (gate(2, GATE, "failure"), [job("post-commit", "failure")], RED, "check-failure: post-commit"),
                (gate(2, GATE, None, status="in_progress"), [job("post-commit", None)], WAITING,
                 "check-running: post-commit"),
                (gate(2, GATE), [job("post-commit", "skipped")], REFUSED, "check-skipped: post-commit"),
                (gate(2, GATE), [], REFUSED, "check-missing: post-commit"),
                (gate(2, GATE, "cancelled"), [], RED, "check-missing: post-commit"),
                (gate(2, GATE, None, status="queued"), [], WAITING, "check-not-started: post-commit")):
            with self.subTest(reason=reason):
                self.api = FakeGitHub()
                self.api.runs[1], self.api.jobs[2] = run, jobs
                self.verdict(outcome, reason)

    def test_a_gate_that_is_not_listed_yet_is_waited_for(self):
        # It is a workflow of its own: a quick full may end before it is listed.
        for conclusion in ("success", "failure"):
            self.api = FakeGitHub()
            self.api.runs = [self.api.run(1, FULL, conclusion)]
            self.verdict(WAITING, "check-not-started: post-commit")

    def test_a_queued_gate_is_not_an_undeclared_ci(self):
        bare = {"version": 2}
        self.api.files = {(TRUNK, POLICY): bare, (HEAD, POLICY): bare}
        self.api.runs = [self.api.run(2, GATE, None, status="queued")]
        self.api.jobs[2] = []
        self.verdict(WAITING, "check-not-started: post-commit")

    def test_post_commit_reported_twice_is_refused(self):
        self.api.jobs[1].append(self.api.job("post-commit"))
        self.verdict(REFUSED, "check-duplicated: post-commit")

    def test_post_commit_may_be_a_job_of_full(self):
        del self.api.runs[1]
        self.api.jobs[1].append(self.api.job("post-commit"))
        self.verdict(READY)

    def test_waiting_hides_a_red_and_refused_hides_both(self):
        self.api.runs[0].update(status="in_progress", conclusion=None)
        self.api.runs[1]["conclusion"] = "failure"
        self.api.jobs[2] = [self.api.job("post-commit", "failure")]
        self.verdict(WAITING, "full-running")
        self.api = FakeGitHub()
        self.api.runs[0].update(status="in_progress", conclusion=None)
        self.api.compare = "diverged"
        self.verdict(REFUSED, "commit-not-in-develop")


class PolicyTests(PromotionCase):
    def test_the_trunk_policy_wins_over_the_promoted_one(self):
        self.api.files[HEAD, POLICY] = policy_v2(promotion_checks=["easier"])
        self.api.jobs[1] = [self.api.job("easier")]
        self.verdict(REFUSED, "check-missing: ci-main")

    def test_a_trunk_without_version_2_reads_the_promoted_commit(self):
        for trunk in (None, V1):
            with self.subTest(trunk=trunk):
                self.api = FakeGitHub()
                self.api.files.pop((TRUNK, POLICY))
                if trunk:
                    self.api.files[TRUNK, POLICY] = trunk
                self.verdict(READY)
                self.api.jobs[1] = [self.api.job("ci-main", "failure")]
                self.assertEqual(judge(self.api, "a/b", 7)[1].outcome, RED)

    def test_a_policy_nobody_can_apply_is_refused(self):
        for ref, value, message in (
                (TRUNK, b"{", "trunk: "),
                (TRUNK, {"version": 3}, "trunk: policy version must be 2"),
                (TRUNK, policy_v2(more=1), "trunk: unknown policy key: more"),
                (HEAD, policy_v2(more=1), "promoted commit: unknown policy key: more"),
                (HEAD, V1, "promoted commit: policy version must be 2"),
                (HEAD, None, "promoted commit: no policy")):
            with self.subTest(message=message):
                self.api = FakeGitHub()
                self.api.files.pop((ref, POLICY))
                if value is not None:
                    self.api.files[ref, POLICY] = value
                _, decision = judge(self.api, "a/b", 7)
                self.assertEqual(decision.outcome, REFUSED)
                self.assertIn("policy: " + message, decision.reason)

    def test_a_trunk_with_another_name(self):
        named = policy_v2(trunk="release/1.x")
        self.api.default_branch = self.api.pr["base"]["ref"] = "release/1.x"
        self.api.files = {(TRUNK, POLICY): named, (HEAD, POLICY): named}
        self.verdict(READY)
        self.api = FakeGitHub()
        self.api.default_branch = self.api.pr["base"]["ref"] = "master"
        _, decision = judge(self.api, "a/b", 7)
        self.assertEqual(decision.outcome, REFUSED)
        self.assertIn("trunk is main, but the default branch is master", decision.reason)

    def test_without_a_ci_post_commit_alone_decides(self):
        bare = {"version": 2}
        self.api.files = {(TRUNK, POLICY): bare, (HEAD, POLICY): bare}
        del self.api.runs[0]
        self.verdict(READY)
        self.api = FakeGitHub()
        self.api.files = {(TRUNK, POLICY): bare, (HEAD, POLICY): bare}
        self.verdict(REFUSED, "ci-without-full: " + FULL)
        declared = {**bare, "exceptions": [{"rule": "extra-workflow", "workflow": FULL, "reason": "preview"}]}
        self.api = FakeGitHub()
        self.api.files = {(TRUNK, POLICY): declared, (HEAD, POLICY): declared}
        self.verdict(READY)

    def test_version_2_is_told_apart_on_develop(self):
        for value, expected in ((policy_v2(), True), (V1, False), (None, False), (b"{", False)):
            self.api.files = {} if value is None else {("develop", POLICY): value}
            self.assertIs(on_version_2(self.api, "a/b"), expected)

    def test_changed_ci_files_come_from_both_trees(self):
        self.assertEqual(changed_ci_files(self.api, "a/b", TRUNK, HEAD), [])
        self.api.files.update({(TRUNK, FULL): "1", (HEAD, FULL): "2", (TRUNK, QUICK): "1", (HEAD, QUICK): "1",
                               (TRUNK, GATE): "1", (HEAD, ".github/workflows/new.yml"): "1"})
        self.api.files[HEAD, POLICY] = policy_v2(promotion_checks=["x"])
        self.assertEqual(changed_ci_files(self.api, "a/b", TRUNK, HEAD),
                         [POLICY, FULL, ".github/workflows/new.yml", GATE])


class SettleTests(PromotionCase):
    def settle(self):
        return settle(self.api, "a/b", 7)[1]

    def states(self):
        return [item[2]["state"] for item in self.api.writes if "/statuses/" in item[1]]

    def test_the_status_goes_on_before_the_merge(self):
        self.assertEqual(self.settle().outcome, MERGED)
        self.assertEqual([method for method, _, _ in self.api.writes], ["POST", "PUT"])
        self.assertEqual(self.api.writes[0][2], {"context": "flow-promotion", "state": "success",
                                                 "description": "ready"})

    def test_the_status_says_waiting_red_or_refused_once(self):
        self.api.runs[0].update(status="queued", conclusion=None)
        self.settle()
        self.settle()
        self.api.runs[0].update(status="completed", conclusion="failure")
        self.api.jobs[1] = [self.api.job("ci-main", "failure")]
        self.settle()
        self.api.compare = "diverged"
        self.settle()
        self.assertEqual(self.states(), ["pending", "failure", "failure"])

    def test_a_status_of_another_account_is_not_ours(self):
        self.api.statuses = [{"context": "flow-promotion", "state": "success", "description": "ready",
                              "creator": {"login": "someone"}}]
        self.settle()
        self.assertEqual(self.states(), ["success"])

    def test_a_long_reason_fits_a_status(self):
        self.api.files[HEAD, POLICY] = policy_v2(**{"k" * 300: 1})
        self.settle()
        self.assertEqual(len(self.api.writes[0][2]["description"]), 140)

    def test_a_merge_github_refuses(self):
        for status in (403, 404, 405, 409, 422):
            self.api = FakeGitHub()
            self.api.merge_answer = APIError("merge", status, message="Not allowed")
            decision = self.settle()
            self.assertEqual((decision.outcome, decision.reason),
                             (REFUSED, f"merge-refused-{status}: Not allowed"))
            self.assertEqual(self.states(), ["success", "failure"])

    def test_a_merge_without_a_clear_answer_is_looked_at_again(self):
        for answer, reason in (
                (APIError("merge", 403, message="You have exceeded a secondary rate limit"),
                 "merge-to-retry: You have exceeded a secondary rate limit"),
                (APIError("merge", 502), "merge-outcome-unknown"), (APIError("merge"), "merge-outcome-unknown"),
                (OSError(), "merge-outcome-unknown"), ({"merged": False}, "merge-outcome-unknown"),
                (APIError("merge", 405, message="Base branch was modified. Review and try the merge again."),
                 "merge-to-retry: Base branch was modified. Review and try the merge again.")):
            self.api = FakeGitHub()
            self.api.merge_answer = answer
            decision = self.settle()
            self.assertEqual((decision.outcome, decision.reason), (WAITING, reason))
            self.assertEqual(self.states(), ["success", "pending"])

    def test_what_moved_after_the_judgement_stops_the_merge(self):
        for changes, trunk, outcome, reason in (
                ({}, "2" * 40, REFUSED, "trunk-moved"),
                ({"base": {"ref": "develop", "sha": TRUNK}}, TRUNK, REFUSED, "base-is-not-the-trunk"),
                ({"state": "closed"}, TRUNK, REFUSED, "pull-request-closed"),
                ({"state": "closed", "merged": True}, TRUNK, MERGED, "merged")):
            with self.subTest(reason=reason):
                self.api = FakeGitHub()
                original = self.api.request
                def request(method, endpoint, payload=None, api=self.api):
                    result = original(method, endpoint, payload)
                    if method == "POST":
                        api.pr = {**api.pr, **changes}
                        api.trunk_sha = trunk
                    return result
                self.api.request = request
                decision = self.settle()
                self.assertEqual((decision.outcome, decision.reason), (outcome, reason))
                self.assertEqual(self.api.merges, [])


class UnlockedTests(PromotionCase):
    """Where GitHub refuses rules, the trunk itself is moved, never forced."""

    def setUp(self):
        super().setUp()
        self.api.locked = False

    def settle(self):
        return settle(self.api, "a/b", 7)[1]

    def writes(self):
        return [(method, endpoint.removeprefix("repos/a/b/")) for method, endpoint, _ in self.api.writes
                if "/statuses/" not in endpoint]

    def test_the_merge_github_tested_goes_on_the_trunk_that_was_judged(self):
        decision = self.settle()
        self.assertEqual((decision.outcome, decision.reason), (WAITING, "merge-not-shown-yet"))
        self.assertEqual(self.writes(), [("POST", "git/commits"), ("POST", "graphql")])
        self.assertEqual(next(payload for _, endpoint, payload in self.api.writes if endpoint.endswith("git/commits")), {
            "message": f"Merge pull request #7 from a/{branch_name(HEAD)}", "tree": "tree", "parents": [TRUNK, HEAD]})
        # Until GitHub shows the pull request as merged, nothing more is done or said.
        self.api.writes.clear()
        self.assertEqual(self.settle().reason, "merge-not-shown-yet")
        # Nor when somebody has pushed on top of it.
        self.api.trunk_sha = "2" * 40
        self.api.on_trunk.add(self.api.trunk_sha)
        self.assertEqual(self.settle().reason, "merge-not-shown-yet")
        self.api.pr.update(merged=True, state="closed")
        self.assertEqual(self.settle().outcome, MERGED)
        self.assertEqual((self.api.writes, self.api.statuses[0]["state"]), ([], "success"))

    def test_a_trunk_that_moves_at_the_last_moment_refuses_the_merge(self):
        # An ancestor of the promoted commit too: a fast-forward would take it.
        def pushed():
            self.api.trunk_sha = "2" * 40
        self.api.on_update = pushed
        decision = self.settle()
        self.assertEqual((decision.outcome, decision.reason),
                         (REFUSED, "merge-refused: Something went wrong while executing your query"))
        self.assertEqual((self.api.trunk_sha, self.api.statuses[0]["state"]), ("2" * 40, "failure"))

    def test_a_promotion_closed_or_merged_at_the_last_moment_is_not_landed(self):
        for merged, outcome, reason in ((False, REFUSED, "pull-request-closed"), (True, MERGED, "merged")):
            self.api = FakeGitHub()
            self.api.locked = False
            request = self.api.request
            def closing(method, endpoint, payload=None, api=self.api, request=request, merged=merged):
                if "/rules/" in endpoint:
                    api.pr.update(state="closed", merged=merged)
                return request(method, endpoint, payload)
            self.api.request = closing
            decision = self.settle()
            self.assertEqual((decision.outcome, decision.reason), (outcome, reason))
            self.assertEqual(self.writes(), [])

    def test_a_trial_merge_of_something_else_is_waited_for(self):
        for parents in ([TRUNK], [HEAD, TRUNK], ["2" * 40, HEAD], [TRUNK, "2" * 40]):
            self.api.trial["parents"] = [{"sha": item} for item in parents]
            self.assertEqual(self.settle().reason, "mergeability-pending")
        # GitHub is computing it again.
        self.api.pr["merge_commit_sha"] = None
        self.assertEqual(self.settle().reason, "mergeability-pending")
        self.assertEqual(self.writes(), [])

    def test_another_refusal_is_said_and_a_lost_answer_is_looked_at_again(self):
        for error, outcome, reason in (
                (APIError("refs", 403, message="no"), REFUSED, "merge-refused-403: no"),
                (APIError("refs", 403, message="API rate limit exceeded"), WAITING, "merge-to-retry: API rate limit exceeded"),
                (APIError("graphql", message="FORBIDDEN: Resource not accessible by integration"), REFUSED,
                 "merge-refused: FORBIDDEN: Resource not accessible by integration"),
                (APIError("graphql", message="RATE_LIMITED: wait"), WAITING, "merge-to-retry: RATE_LIMITED: wait"),
                (APIError("graphql", message="API rate limit exceeded"), WAITING, "merge-to-retry: API rate limit exceeded"),
                (APIError("graphql"), WAITING, "merge-outcome-unknown"),
                (APIError("refs", 502), WAITING, "merge-outcome-unknown"), (OSError(), WAITING, "merge-outcome-unknown")):
            self.api = FakeGitHub()
            self.api.locked = False
            def fails(error=error):
                raise error
            self.api.on_update = fails
            decision = self.settle()
            self.assertEqual((decision.outcome, decision.reason), (outcome, reason))

    def test_with_rules_the_pull_request_is_merged(self):
        self.api.locked = True
        self.assertEqual(self.settle().outcome, MERGED)
        self.assertEqual(self.writes(), [("PUT", "pulls/7/merge")])


class CommandTests(unittest.TestCase):
    """What the fleet audit asks of the policy a default branch holds."""

    def check(self, policy, trunk="main"):
        raw = policy if isinstance(policy, bytes) else json.dumps(policy).encode()
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO(base64.b64encode(raw).decode())), contextlib.redirect_stdout(output):
            return main(["check-policy", trunk]), output.getvalue().strip()

    def test_both_versions_are_accepted_when_valid(self):
        self.assertEqual(self.check(policy_v2()), (0, ""))
        self.assertEqual(self.check(policy_v2(trunk="master"), "master"), (0, ""))
        self.assertEqual(self.check(example_policy()), (0, ""))

    def test_a_refused_policy_says_why(self):
        self.assertEqual(self.check(policy_v2(), "master"),
                         (1, "trunk is main, but the default branch is master"))
        for policy in (V1, b"{", b"[]", {"version": 3}):
            status, reason = self.check(policy)
            self.assertEqual(status, 1)
            self.assertTrue(reason)


if __name__ == "__main__":
    unittest.main()
