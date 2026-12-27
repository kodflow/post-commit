"""GitHub recreates the trial merge commit: a receipt stands on its tree."""

import io
import json
import unittest
import zipfile

from flow_api import APIError
from flow_controller import review_gate, validation_receipt
from test_flow_policy import example_policy

BASE, HEAD, OTHER = "b" * 40, "d" * 40, "e" * 40
TESTED, CURRENT = "1" * 40, "2" * 40
TREE, OTHER_TREE = "a" * 40, "c" * 40
GREEN = {name: "success" for name in ("ci-lint", "ci-unit", "ci-heavy")}
STALE = ({}, "stale-validation")
EXTERNAL = {"dispatch_job": "dispatch", "context": "e2e/external", "bot_login": "bot[bot]",
            "repository": "a/external", "workflow": ".github/workflows/e2e.yml"}
POLICY = example_policy() | {"qualification_workflow": ".github/workflows/ci.yml"}
STATUSES = "repos/a/b/commits/{}/statuses"


def commit(sha, tree=TREE, parents=(BASE, HEAD)):
    return {"sha": sha, "tree": {"sha": tree}, "parents": [{"sha": parent} for parent in parents]}


def git(sha):
    return "repos/a/b/git/commits/" + sha


class TrialAPI:
    """Every endpoint is listed; any other one fails the test."""

    def __init__(self):
        self.receipt = {"version": 1, "pr": 1, "head": HEAD, "base": BASE, "merge": TESTED, "run_id": 9, "attempt": 1}
        self.commits = {TESTED: commit(TESTED), CURRENT: commit(CURRENT)}
        # The external proof was posted on the commit the CI tested.
        self.statuses = {TESTED: [{"id": 1, "context": EXTERNAL["context"], "state": "success",
                                   "creator": {"login": EXTERNAL["bot_login"]}, "created_at": "2026-12-27T10:05:00Z",
                                   "target_url": "https://github.com/a/external/actions/runs/99"}], CURRENT: []}
        self.git_calls, self.status_calls = [], []

    def pages(self, endpoint, field=None, parameters=None):
        if endpoint == "repos/a/b/actions/runs":
            return [{"id": 9, "path": ".github/workflows/ci.yml", "status": "completed", "run_attempt": 1,
                     "created_at": "2026-12-27T10:00:00Z"}]
        if endpoint == "repos/a/b/actions/runs/9/artifacts":
            return [{"id": 4, "name": "flow-candidate-1", "expired": False, "size_in_bytes": 500}]
        if endpoint == "repos/a/b/actions/runs/9/attempts/1/jobs":
            return [{"name": name, "status": "completed", "conclusion": "success"} for name in (*GREEN, "dispatch")]
        for sha, statuses in self.statuses.items():
            if endpoint == STATUSES.format(sha):
                self.status_calls.append(sha)
                return statuses
        raise AssertionError("unexpected listing: " + endpoint)

    def request(self, method, endpoint, payload=None, *, raw=False):
        if method != "GET" or payload is not None:
            raise AssertionError("unexpected write: " + endpoint)
        if endpoint == "repos/a/b/actions/artifacts/4/zip" and raw:
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as archive:
                archive.writestr("flow-candidate.json", json.dumps(self.receipt))
            return stream.getvalue()
        if endpoint == "repos/a/external/actions/runs/99":
            return {"event": "repository_dispatch", "path": EXTERNAL["workflow"], "status": "completed",
                    "conclusion": "success", "created_at": "2026-12-27T10:01:00Z"}
        for sha, answer in self.commits.items():
            if endpoint == git(sha):
                self.git_calls.append(sha)
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError("unexpected request: " + endpoint)


class ReceiptTreeTests(unittest.TestCase):
    def setUp(self):
        self.api = TrialAPI()
        self.pr = {"number": 1, "base": {"sha": BASE}, "head": {"sha": HEAD}, "merge_commit_sha": CURRENT}

    def read(self, **policy):
        return validation_receipt(self.api, "a/b", self.pr, POLICY | policy)

    def refused(self, calls=None):
        """Refused with the external proof in place, whose statuses stay unread."""
        self.api.git_calls.clear()
        self.assertEqual(self.read(external_e2e=EXTERNAL), STALE)
        self.assertEqual(self.api.status_calls, [])
        self.assertEqual(review_gate(POLICY, *STALE), (False, "stale-validation"))
        if calls is not None:
            self.assertEqual(self.api.git_calls, calls)

    def test_a_recreated_trial_commit_of_the_same_tree_is_accepted(self):
        self.assertEqual(self.read(), (GREEN, ""))
        self.assertEqual(self.api.git_calls, [TESTED, CURRENT])

    def test_another_tree_is_stale(self):
        for sha in (TESTED, CURRENT):
            with self.subTest(sha=sha):
                self.api.commits = {TESTED: commit(TESTED), CURRENT: commit(CURRENT)} | {sha: commit(sha, OTHER_TREE)}
                self.refused([TESTED, CURRENT])

    def test_the_other_fields_stay_exact_whatever_the_tree(self):
        for field, value in (("head", OTHER), ("base", OTHER), ("pr", 2), ("run_id", 8), ("attempt", 2), ("version", 2)):
            with self.subTest(receipt=field):
                self.api.receipt = TrialAPI().receipt | {field: value}
                self.refused([])
        self.api.receipt = TrialAPI().receipt | {"tree": TREE}
        self.refused([])
        # The pull request moved since: same tree, no longer the same candidate.
        self.api.receipt = TrialAPI().receipt
        for side in ("base", "head"):
            with self.subTest(pull_request=side):
                original = self.pr[side]
                self.pr[side] = {"sha": OTHER}
                self.refused([])
                self.pr[side] = original

    def test_parents_other_than_the_base_then_the_head_are_stale(self):
        for parents in ((), (BASE,), (HEAD,), (HEAD, BASE), (BASE, OTHER), (OTHER, HEAD), (BASE, BASE),
                        (BASE, HEAD, OTHER), (OTHER, BASE, HEAD), (BASE, HEAD, HEAD)):
            for sha in (TESTED, CURRENT):
                with self.subTest(sha=sha, parents=parents):
                    self.api.commits = {TESTED: commit(TESTED), CURRENT: commit(CURRENT)} | {
                        sha: commit(sha, parents=parents)}
                    self.refused()

    def test_an_unreadable_commit_is_stale(self):
        failures = (APIError("x", 404), APIError("x", 403), APIError("x", 502), APIError("x"), OSError("gh"),
                    json.JSONDecodeError("not JSON", "", 0))
        for sha in (TESTED, CURRENT):
            for failure in failures:
                with self.subTest(sha=sha, failure=repr(failure)):
                    self.api.commits = {TESTED: commit(TESTED), CURRENT: commit(CURRENT)} | {sha: failure}
                    self.refused()
        # Both unreadable: two unknown trees are not the same tree.
        self.api.commits = {TESTED: APIError("x", 404), CURRENT: APIError("x", 404)}
        self.refused()

    def test_a_malformed_commit_is_stale(self):
        def broken(sha):
            valid = commit(sha)
            yield from (None, [], "text", {}, {"sha": sha}, valid | {"sha": OTHER})
            yield from (valid | {"parents": value} for value in (None, "text", [None], [{}, {}], [BASE, HEAD]))
            yield from (valid | {"tree": value} for value in (None, "text", {}, TREE))
        for sha in (TESTED, CURRENT):
            for answer in broken(sha):
                with self.subTest(sha=sha, answer=answer):
                    self.api.commits = {TESTED: commit(TESTED), CURRENT: commit(CURRENT)} | {sha: answer}
                    self.refused()
        # The same malformed tree on both sides proves nothing.
        for tree in (None, "", 0, TREE[:39], TREE.upper(), TREE + "\n", [TREE]):
            with self.subTest(tree=tree):
                self.api.commits = {sha: commit(sha, tree) for sha in (TESTED, CURRENT)}
                self.refused()

    def test_only_a_full_commit_id_reaches_an_api_path(self):
        for merge in (None, "", 1, True, [TESTED], {"sha": TESTED}, "main", TESTED[:7], TESTED[:39], TESTED + "1",
                      "A" * 40, "g" * 40, TESTED + "\n", " " + TESTED[1:], TESTED + "/../" + CURRENT,
                      TESTED + "?x=1", "１" * 40):
            with self.subTest(receipt=merge):
                self.api.receipt["merge"] = merge
                self.refused([])
        del self.api.receipt["merge"]
        self.refused([])
        self.api.receipt = [self.api.receipt]
        self.refused([])

    def test_a_missing_or_malformed_current_trial_commit_is_stale(self):
        for current in (None, "", "main", CURRENT[:39], CURRENT + "\n"):
            # An equal value in the receipt does not stand for a commit either.
            for merge in ((TESTED, current) if not current else (TESTED,)):
                with self.subTest(current=current, receipt=merge):
                    self.pr["merge_commit_sha"], self.api.receipt["merge"] = current, merge
                    self.refused()
        del self.pr["merge_commit_sha"]
        self.refused([])

    def test_external_statuses_are_read_on_the_tested_commit(self):
        self.assertEqual(self.read(external_e2e=EXTERNAL), (GREEN, ""))
        self.assertEqual(self.api.status_calls, [TESTED])
        # A status on the recreated commit does not stand for the tested one.
        self.api.statuses = {CURRENT: self.api.statuses[TESTED], TESTED: []}
        self.assertEqual(self.read(external_e2e=EXTERNAL), ({}, "external-e2e-not-completed"))

    def test_an_unchanged_trial_commit_costs_no_call(self):
        self.pr["merge_commit_sha"], self.api.commits = TESTED, {}
        self.assertEqual(self.read(), (GREEN, ""))
        self.assertEqual(self.read(external_e2e=EXTERNAL), (GREEN, ""))
        self.assertEqual((self.api.git_calls, self.api.status_calls), ([], [TESTED]))


if __name__ == "__main__":
    unittest.main()
