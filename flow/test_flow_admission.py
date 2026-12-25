"""Develop admission, per PR: evaluation, freshness, required checks, checkout.

Every fake here is loud: an endpoint it does not serve fails the test, so a
code path that starts reading something new cannot pass by accident.
"""

import json
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from flow_api import APIError
from flow_controller import Controller, checkout_objects, required_state
from flow_core import Verdict, Volume
from flow_git import GitError, MergeConflict, Snapshot
from test_flow_policy import example_policy


POLICY = example_policy(("coderabbit",)) | {"managed_files": {}, "qualification_workflow": ".github/workflows/ci.yml"}
RULES = [{"type": "required_status_checks", "parameters": {"required_status_checks": [
    {"context": "post-commit", "integration_id": 15368},
    {"context": "flow-admission", "integration_id": 5136597}]}}]
# Actions jobs of the head's runs: how the post-commit check run is read
# without Checks: read.
GREEN = [{"id": 1, "name": "post-commit", "status": "completed", "conclusion": "success"}]

def feature(number, base="develop"):
    head = {"sha": f"h{number}", "ref": f"feature-{number}", "repo": {"full_name": "a/b"}}
    if base == "main":
        head = {"sha": f"h{number}", "ref": "develop", "repo": {"full_name": "a/b"}}
    return {"number": number, "state": "open", "draft": False, "mergeable": None, "merged": False,
            "base": {"ref": base, "sha": "old-base"}, "head": head, "labels": [{"name": "flow:merge"}]}


class FakeSimulation:
    """A develop admission's candidate checkout: develop has moved past the PR base."""

    conflict = False

    def __init__(self, directory):
        pass

    def commit(self, ref):
        return {"main": "m", "develop": "d-now", "candidate": "h1"}[ref]

    def simulate(self, main, develop, head, providers):
        if FakeSimulation.conflict:
            raise MergeConflict("candidate conflicts with the integration branch")
        volume = {name: Volume(1, 1, 1, 1) for name in providers}
        return Snapshot(main, develop, head, "tree", volume, volume)

    def git(self, *args):
        return SimpleNamespace(stdout=b"")

class EvaluateTests(unittest.TestCase):
    def evaluate(self, pr, conflict=False):
        FakeSimulation.conflict = conflict
        api = SimpleNamespace(pages=lambda *a, **k: [], request=MagicMock())
        controller = Controller(api, "a/b")
        with patch("flow_controller.contents", return_value=(json.dumps(POLICY).encode(), "blob")), \
                patch("flow_controller.authorized_label", return_value=False), \
                patch("flow_controller.checkout_objects"), \
                patch("flow_controller.Repository", FakeSimulation):
            return controller.evaluate(pr, [], POLICY)

    def test_feature_with_an_old_base_and_unknown_mergeability_is_admitted(self):
        context, verdict, refs = self.evaluate(feature(1))
        self.assertEqual((context, verdict.reason), ("flow-admission", "within-budget"))
        self.assertEqual(refs, ("m", "d-now"))

    def test_merge_tree_conflict_is_a_verdict(self):
        _, verdict, _ = self.evaluate(feature(1), conflict=True)
        self.assertEqual(verdict, Verdict(False, "merge-conflict"))

    def test_promotion_keeps_mergeability_and_base_checks(self):
        promotion = feature(1, base="main")
        self.assertEqual(self.evaluate(promotion)[1].reason, "draft-conflicting-or-mergeability-pending")
        promotion["mergeable"] = True
        self.assertEqual(self.evaluate(promotion)[1].reason, "base-changed")

    def test_draft_feature_is_not_admitted(self):
        self.assertFalse(self.evaluate(feature(1) | {"draft": True})[1].allowed)


class FreshTests(unittest.TestCase):
    def test_revoked_policy_or_correction_label_blocks_the_merge(self):
        pr = feature(1)
        class Fresh:
            def request(self, method, endpoint, payload=None):
                if "/pulls/" in endpoint:
                    return pr
                return {"object": {"sha": "m" if endpoint.endswith("main") else "d"}}
            def pages(self, endpoint, **kwargs):
                return [pr]
        for revoked in ("flow:policy", "flow:correction"):
            controller = Controller(Fresh(), "a/b")
            controller.authorizations[1] = {"flow:policy", "flow:correction"}
            def label(api, repo, current, name, admin_only=False, revoked=revoked):
                if name == "flow:policy" and not admin_only:
                    raise AssertionError("flow:policy is rechecked for an administrator")
                return name != revoked
            with patch("flow_controller.authorized_label", side_effect=label):
                self.assertFalse(controller.fresh(pr, "m", "d"), revoked)
            with patch("flow_controller.authorized_label", return_value=True):
                self.assertTrue(controller.fresh(pr, "m", "d"))


class RequiredStateTests(unittest.TestCase):
    def run_(self, **fields):
        return dict(GREEN[0], **fields)

    def test_table(self):
        cases = [
            ([self.run_()], [], ""),
            ([self.run_(conclusion="skipped")], [], ""),
            ([self.run_(conclusion="neutral")], [], ""),
            ([], [], "required-checks-pending"),
            ([self.run_(status="queued", conclusion=None)], [], "required-checks-pending"),
            ([self.run_(conclusion="failure")], [], "required-checks-failed"),
            ([self.run_(conclusion="cancelled")], [], "required-checks-failed"),
            ([self.run_(conclusion="timed_out")], [], "required-checks-failed"),
            # Another job name is not the required check.
            ([self.run_(name="post-commit-x")], [], "required-checks-pending"),
            # A commit status cannot stand for a context pinned to Actions.
            ([], [{"id": 1, "context": "post-commit", "state": "success"}], "required-checks-pending"),
            # The latest job decides.
            ([self.run_(conclusion="failure"), self.run_(id=2)], [], ""),
            ([self.run_(), self.run_(id=2, conclusion="failure")], [], "required-checks-failed"),
        ]
        for jobs, statuses, expected in cases:
            self.assertEqual(required_state(RULES, jobs, statuses), expected, (jobs, statuses))

    def test_context_pinned_to_another_app_is_unreadable(self):
        rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": [
            {"context": "external", "integration_id": 42}]}}]
        self.assertEqual(required_state(rules, [dict(GREEN[0], name="external")], []), "required-checks-unreadable")
        failing = rules[0]["parameters"]["required_status_checks"] + [{"context": "lint"}]
        rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": failing}}]
        self.assertEqual(required_state(rules, [], [{"id": 1, "context": "lint", "state": "failure"}]),
                         "required-checks-failed")

    def test_unpinned_context_may_be_an_actions_job(self):
        rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "post-commit"}]}}]
        self.assertEqual(required_state(rules, GREEN, []), "")

    def test_unpinned_context_may_be_a_commit_status(self):
        rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "lint"}]}}]
        for state, expected in (("success", ""), ("pending", "required-checks-pending"),
                                ("failure", "required-checks-failed"), ("error", "required-checks-failed")):
            self.assertEqual(required_state(rules, [], [{"id": 3, "context": "lint", "state": state}]), expected)

    def test_flow_admission_is_the_controller_own_and_never_waited_for(self):
        self.assertEqual(required_state(RULES, GREEN, []), "")

    def test_failure_outranks_pending(self):
        rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": [
            {"context": "a"}, {"context": "b"}]}}]
        statuses = [{"id": 1, "context": "a", "state": "failure"}]
        self.assertEqual(required_state(rules, [], statuses), "required-checks-failed")


class CheckoutTests(unittest.TestCase):
    def test_one_bare_repository_per_run_and_bounded_fetches(self):
        calls = []
        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            return SimpleNamespace(returncode=0)
        with patch("flow_controller.subprocess.run", side_effect=fake_run), \
                patch("flow_controller.Path.exists", side_effect=[False, True]):
            checkout_objects("/x", "a/b", 1, None, timeout=42)
            checkout_objects("/x", "a/b", 2, None, timeout=7)
        commands = [args[args.index("-C") + 2] for args, _ in calls]
        self.assertEqual(commands, ["init", "fetch", "fetch"])
        self.assertEqual([kwargs["timeout"] for _, kwargs in calls], [42, 42, 7])
        for args, _ in calls[1:]:
            self.assertIn("gc.auto=0", args)
            self.assertIn("maintenance.auto=false", args)
        self.assertIn("+refs/pull/2/head:refs/heads/candidate", calls[2][0])

    def test_checkout_timeout_is_a_git_error(self):
        def slow(args, **kwargs):
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        with patch("flow_controller.subprocess.run", side_effect=slow), \
                patch("flow_controller.Path.exists", return_value=True):
            with self.assertRaises(GitError):
                checkout_objects("/x", "a/b", 1, None, timeout=1)


class MergeRefusalTests(unittest.TestCase):
    """A develop PR whose merge GitHub refuses must not stop the repository."""

    def run_with(self, refusal):
        prs = [feature(1), feature(2)]
        merged = []
        class Merges:
            def pages(self, endpoint, field=None, parameters=None):
                return prs if endpoint.endswith("/pulls") else []
            def request(self, method, endpoint, payload=None):
                number = int(endpoint.split("/pulls/")[1].split("/")[0])
                if method == "PUT":
                    if number == 1:
                        raise refusal
                    merged.append(number)
                    return {"merged": True}
                return prs[number - 1]
        controller = Controller(Merges(), "a/b", apply=True)
        with patch("flow_controller.contents", return_value=(json.dumps(POLICY).encode(), "blob")), \
                patch.object(controller, "writer_locked", return_value=True), \
                patch.object(controller, "evaluate", return_value=("flow-admission", Verdict(True, "within-budget"), ("m", "d"))), \
                patch.object(controller, "status") as status, patch.object(controller, "fresh", return_value=True), \
                patch("flow_controller.authorized_label", return_value=True):
            return controller.run(), merged, status

    def test_refused_merge_is_a_verdict_and_the_next_pr_is_merged(self):
        for code in (405, 409, 422):
            results, merged, status = self.run_with(APIError("repos/a/b/pulls/1/merge", code))
            self.assertEqual([(r["pr"], r["reason"], r["merged"]) for r in results],
                             [(1, f"merge-refused-{code}", False), (2, "within-budget", True)])
            self.assertFalse(results[0]["allowed"])
            self.assertEqual(merged, [2])
            status.assert_any_call("h1", "flow-admission", "pending", f"merge-refused-{code}")

    def test_other_merge_errors_still_stop_the_repository(self):
        for refusal in (APIError("repos/a/b/pulls/1/merge", 502), OSError("connection reset")):
            results, merged, _ = self.run_with(refusal)
            self.assertEqual([(r["pr"], r["reason"]) for r in results], [(1, "merge-outcome-unknown")])
            self.assertEqual(merged, [])

    def test_promotion_merge_refusal_is_a_verdict_too(self):
        promotion = feature(1, base="main") | {"head": {"sha": "h1", "ref": "develop", "repo": {"full_name": "a/b"}}}
        class Refuses:
            def pages(self, endpoint, field=None, parameters=None):
                return [promotion] if endpoint.endswith("/pulls") else []
            def request(self, method, endpoint, payload=None):
                if method == "PUT":
                    raise APIError(endpoint, 405)
                return promotion
        controller = Controller(Refuses(), "a/b", apply=True)
        with patch("flow_controller.contents", return_value=(json.dumps(POLICY).encode(), "blob")), \
                patch.object(controller, "writer_locked", return_value=True), \
                patch.object(controller, "evaluate", return_value=("flow-promotion", Verdict(True, "qualified"), ("m", "d"))), \
                patch.object(controller, "status"), patch.object(controller, "fresh", return_value=True), \
                patch("flow_controller.authorized_label", return_value=True):
            results = controller.run()
        self.assertEqual([(r["pr"], r["reason"], r["merged"]) for r in results], [(1, "merge-refused-405", False)])


class BudgetTests(unittest.TestCase):
    def evaluate(self, remaining):
        api = SimpleNamespace(pages=lambda *a, **k: [], request=MagicMock())
        controller = Controller(api, "a/b", deadline=100.0, clock=lambda: 100.0 - remaining)
        with patch("flow_controller.contents", return_value=(json.dumps(POLICY).encode(), "blob")), \
                patch("flow_controller.authorized_label", return_value=False), \
                patch("flow_controller.checkout_objects") as checkout, \
                patch("flow_controller.Repository", FakeSimulation):
            FakeSimulation.conflict = False
            _, verdict, refs = controller.evaluate(feature(1), [], POLICY)
        if not checkout.called:
            return verdict, refs, checkout
        return checkout.call_args.kwargs["timeout"], refs, checkout

    def test_exhausted_budget_never_starts_a_checkout(self):
        for remaining in (0.0, -0.25):
            verdict, refs, checkout = self.evaluate(remaining)
            self.assertEqual(verdict, Verdict(False, "budget-exhausted"), remaining)
            self.assertIsNone(refs)
            checkout.assert_not_called()

    def test_timeout_never_exceeds_the_remaining_budget(self):
        self.assertEqual(self.evaluate(0.25)[0], 0.25)
        self.assertEqual(self.evaluate(42.0)[0], 42.0)
        self.assertEqual(self.evaluate(1000.0)[0], 300.0)

    def test_no_deadline_keeps_the_default_timeout(self):
        api = SimpleNamespace(pages=lambda *a, **k: [], request=MagicMock())
        with patch("flow_controller.contents", return_value=(json.dumps(POLICY).encode(), "blob")), \
                patch("flow_controller.authorized_label", return_value=False), \
                patch("flow_controller.checkout_objects") as checkout, \
                patch("flow_controller.Repository", FakeSimulation):
            FakeSimulation.conflict = False
            Controller(api, "a/b").evaluate(feature(1), [], POLICY)
        self.assertEqual(checkout.call_args.kwargs["timeout"], 300)


if __name__ == "__main__":
    unittest.main()
