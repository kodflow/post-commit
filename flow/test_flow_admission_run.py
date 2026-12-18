"""Develop admission over a whole run: several merges, isolated failures, bounded work.

Every fake here is loud: an endpoint it does not serve fails the test, so a
code path that starts reading something new cannot pass by accident.
"""

import json
import re
import unittest
from unittest.mock import patch

from flow_api import APIError
from flow_controller import Controller, MAX_MERGES
from flow_core import Verdict
from flow_git import GitError
from test_flow_admission import GREEN, POLICY, RULES, FakeSimulation, feature


class FleetAPI:
    """Open pull requests, their merge endpoint and the develop rules, nothing else."""

    def __init__(self, prs, *, put=None, check_runs=None, rules=None):
        self.prs = {pr["number"]: pr for pr in prs}
        self.put = put or {}
        self.check_runs = GREEN if check_runs is None else check_runs
        self.rules = RULES if rules is None else rules
        self.merged, self.listings = [], 0

    def pages(self, endpoint, field=None, parameters=None):
        if endpoint == "repos/a/b/pulls":
            self.listings += 1
            return [pr for pr in self.prs.values() if not pr["merged"]]
        if endpoint == "repos/a/b/rules/branches/develop":
            return self.rules
        if endpoint == "repos/a/b/actions/runs":
            self.assert_field(field, "workflow_runs")
            if not re.fullmatch(r"h\d+", (parameters or {}).get("head_sha", "")):
                raise AssertionError("runs must be filtered by head_sha")
            return [{"id": 77}]
        if endpoint == "repos/a/b/actions/runs/77/jobs":
            if isinstance(self.check_runs, Exception):
                raise self.check_runs
            self.assert_field(field, "jobs")
            return self.check_runs
        if re.fullmatch(r"repos/a/b/commits/h\d+/statuses", endpoint):
            return []
        raise AssertionError("unexpected listing: " + endpoint)

    @staticmethod
    def assert_field(field, expected):
        if field != expected:
            raise AssertionError(f"listing field {field!r}, expected {expected!r}")

    def request(self, method, endpoint, payload=None, **kwargs):
        match = re.fullmatch(r"repos/a/b/pulls/(\d+)(/merge)?", endpoint)
        if not match:
            raise AssertionError(f"unexpected request: {method} {endpoint}")
        pr = self.prs[int(match[1])]
        if method == "GET" and not match[2]:
            return dict(pr)
        if method == "PUT" and match[2]:
            behaviour = self.put.get(pr["number"])
            if behaviour == "merge-then-timeout":
                pr["merged"] = True
                raise TimeoutError("gh api timed out")
            if isinstance(behaviour, BaseException):
                raise behaviour
            pr["merged"] = True
            self.merged.append(pr["number"])
            return {"merged": True}
        raise AssertionError(f"unexpected request: {method} {endpoint}")


class RunHarness:
    """One Controller.run with the policy, rules, freshness and labels settled."""

    def __init__(self, test, api, verdicts, *, keep=True, apply=True, **options):
        self.test, self.api, self.verdicts = test, api, verdicts
        self.controller = Controller(api, "a/b", apply=apply, **options)
        self.keep = keep
        self.after_evaluate = lambda pr: None
        self.label = lambda *args, **kwargs: True

    def evaluate(self, pr, open_prs, policy):
        verdict = self.verdicts.get(pr["number"], Verdict(True, "within-budget"))
        if isinstance(verdict, BaseException):
            raise verdict
        context = "flow-promotion" if pr["base"]["ref"] == "main" else "flow-admission"
        self.after_evaluate(pr)
        return context, verdict, ("m", "d")

    def run(self):
        controller = self.controller
        with patch("flow_controller.contents", return_value=(json.dumps(POLICY).encode(), "blob")) as contents, \
                patch("flow_controller.checkout_objects"), \
                patch.object(controller, "writer_locked", return_value=True), \
                patch.object(controller, "evaluate", side_effect=self.evaluate) as evaluate, \
                patch.object(controller, "status") as status, patch.object(controller, "fresh", return_value=True), \
                patch.object(controller, "keep_develop", return_value=self.keep,
                             side_effect=self.keep if isinstance(self.keep, BaseException) else None) as keep, \
                patch("flow_controller.authorized_label", side_effect=self.label), \
                patch("flow_controller.time.sleep"):
            results = controller.run()
        self.contents, self.evaluated, self.kept = contents, [c.args[0]["number"] for c in evaluate.call_args_list], keep
        self.statuses = [c.args for c in status.call_args_list]
        return {r["pr"]: r for r in results if "pr" in r}, results


class AdmissionRunTests(unittest.TestCase):
    def test_every_admissible_feature_merges_in_one_run(self):
        api = FleetAPI([feature(1), feature(2), feature(3)])
        by_pr, _ = RunHarness(self, api, {}).run()
        self.assertEqual(api.merged, [1, 2, 3])
        self.assertTrue(all(by_pr[n]["merged"] for n in (1, 2, 3)))

    def test_open_pull_requests_are_relisted_after_each_merge_only(self):
        api = FleetAPI([feature(1), feature(2)])
        harness = RunHarness(self, api, {})
        harness.run()
        # One snapshot at the start, one refresh after each merge for the freeze.
        self.assertEqual(api.listings, 3)
        self.assertEqual(harness.evaluated, [1, 2])

    def test_conflicting_second_feature_does_not_stop_the_third(self):
        api = FleetAPI([feature(1), feature(2), feature(3)])
        by_pr, _ = RunHarness(self, api, {2: Verdict(False, "merge-conflict")}).run()
        self.assertEqual(api.merged, [1, 3])
        self.assertEqual(by_pr[2]["reason"], "merge-conflict")

    def test_evaluation_failure_is_recorded_and_the_next_pr_is_evaluated(self):
        for error in (GitError("fetch"), APIError("repos/a/b/x", 502), OSError("disk")):
            api = FleetAPI([feature(1), feature(2)])
            by_pr, _ = RunHarness(self, api, {1: error}).run()
            self.assertEqual(by_pr[1]["reason"], "error:" + type(error).__name__)
            self.assertFalse(by_pr[1]["merged"])
            self.assertEqual(api.merged, [2], error)

    def test_refused_merge_is_a_verdict_and_the_run_goes_on(self):
        for code in (405, 409, 422):
            api = FleetAPI([feature(1), feature(2), feature(3)],
                           put={2: APIError("repos/a/b/pulls/2/merge", code)})
            by_pr, _ = RunHarness(self, api, {}).run()
            self.assertEqual(by_pr[2]["reason"], f"merge-refused-{code}")
            self.assertFalse(by_pr[2]["merged"])
            self.assertEqual(api.merged, [1, 3], code)

    def test_lost_merge_answer_is_settled_by_reading_the_pr_again(self):
        api = FleetAPI([feature(1), feature(2)], put={1: "merge-then-timeout"})
        by_pr, _ = RunHarness(self, api, {}).run()
        self.assertTrue(by_pr[1]["merged"])
        self.assertEqual(api.merged, [2])

    def test_unknown_merge_outcome_stops_the_repository(self):
        for error in (TimeoutError("gh api timed out"), APIError("repos/a/b/pulls/1/merge", None),
                      APIError("repos/a/b/pulls/1/merge", 502)):
            api = FleetAPI([feature(1), feature(2)], put={1: error})
            harness = RunHarness(self, api, {})
            by_pr, _ = harness.run()
            self.assertEqual(by_pr[1]["reason"], "merge-outcome-unknown")
            self.assertEqual(api.merged, [], error)
            self.assertEqual(harness.evaluated, [1], error)

    def test_pending_required_check_holds_the_merge(self):
        running = [dict(GREEN[0], status="in_progress", conclusion=None)]
        api = FleetAPI([feature(1)], check_runs=running)
        harness = RunHarness(self, api, {})
        by_pr, _ = harness.run()
        self.assertEqual(api.merged, [])
        self.assertEqual(by_pr[1]["reason"], "required-checks-pending")
        # One pending status, never a success that the next line takes back.
        self.assertEqual(harness.statuses, [("h1", "flow-admission", "pending", "required-checks-pending")])

    def test_failed_required_check_holds_the_merge(self):
        api = FleetAPI([feature(1)], check_runs=[dict(GREEN[0], conclusion="failure")])
        by_pr, _ = RunHarness(self, api, {}).run()
        self.assertEqual(by_pr[1]["reason"], "required-checks-failed")

    def test_unreadable_required_checks_hold_the_merge(self):
        api = FleetAPI([feature(1), feature(2)],
                       check_runs=APIError("repos/a/b/actions/runs/77/jobs", 403))
        by_pr, _ = RunHarness(self, api, {}).run()
        self.assertEqual(by_pr[1]["reason"], "required-checks-unreadable")
        self.assertEqual(api.merged, [])

    def test_context_of_another_app_is_unreadable_and_never_merged(self):
        rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": [
            {"context": "external", "integration_id": 42}]}}]
        api = FleetAPI([feature(1)], rules=rules)
        by_pr, _ = RunHarness(self, api, {}).run()
        self.assertEqual(by_pr[1]["reason"], "required-checks-unreadable")
        self.assertEqual(api.merged, [])

    def test_other_errors_reading_required_checks_are_the_pr_own(self):
        api = FleetAPI([feature(1), feature(2)], check_runs=APIError("repos/a/b/actions/runs/77/jobs", 502))
        by_pr, _ = RunHarness(self, api, {}).run()
        self.assertEqual(by_pr[1]["reason"], "error:APIError")
        self.assertEqual(by_pr[2]["reason"], "error:APIError")
        self.assertEqual(api.merged, [])

    def test_promotion_then_features_in_the_same_run(self):
        api = FleetAPI([feature(2), feature(1, base="main")])
        harness = RunHarness(self, api, {})
        by_pr, _ = harness.run()
        self.assertEqual(api.merged, [1, 2])
        harness.kept.assert_called_once_with("h1")
        self.assertTrue(by_pr[1]["develop_restored"])
        # main's policy is read again after the promotion, before any feature.
        self.assertGreaterEqual(harness.contents.call_count, 2)

    def test_promotion_merge_does_not_read_develop_required_checks(self):
        api = FleetAPI([feature(1, base="main")], check_runs=APIError("not for promotions", 500))
        RunHarness(self, api, {}).run()
        self.assertEqual(api.merged, [1])

    def test_develop_not_restored_stops_the_repository(self):
        api = FleetAPI([feature(2), feature(1, base="main")])
        harness = RunHarness(self, api, {}, keep=False)
        by_pr, results = harness.run()
        self.assertEqual(api.merged, [1])
        self.assertFalse(by_pr[1]["develop_restored"])
        self.assertEqual(harness.evaluated, [1])

    def test_promotion_comes_before_features_and_features_rotate(self):
        prs = [feature(1), feature(2), feature(3), feature(9, base="main")]
        orders = []
        for cursor in (0, 1, 2, 3):
            harness = RunHarness(self, FleetAPI(prs), {n: Verdict(False, "x") for n in (1, 2, 3, 9)},
                                 cursor=cursor)
            harness.run()
            orders.append(harness.evaluated)
        self.assertEqual(orders, [[9, 1, 2, 3], [9, 2, 3, 1], [9, 3, 1, 2], [9, 1, 2, 3]])

    def test_exhausted_budget_stops_before_the_next_evaluation(self):
        now = {"t": 0.0}
        api = FleetAPI([feature(1), feature(2)])
        harness = RunHarness(self, api, {}, deadline=100.0, clock=lambda: now["t"])
        harness.after_evaluate = lambda pr: now.update(t=200.0)
        by_pr, results = harness.run()
        self.assertEqual(harness.evaluated, [1])
        self.assertEqual(results[-1]["reason"], "budget-exhausted")

    def test_merge_cap(self):
        api = FleetAPI([feature(n) for n in range(1, MAX_MERGES + 3)])
        _, results = RunHarness(self, api, {}).run()
        self.assertEqual(len(api.merged), MAX_MERGES)
        self.assertEqual(results[-1]["reason"], "merge-cap-reached")

    def test_results_gathered_before_an_abort_are_kept(self):
        api = FleetAPI([feature(1), feature(2)])
        harness = RunHarness(self, api, {2: ValueError("policy changed during evaluation")})
        with self.assertRaises(ValueError):
            harness.run()
        # The PR under evaluation when the run aborted is listed, unmerged.
        self.assertEqual([(r["pr"], r["merged"]) for r in harness.controller.results], [(1, True), (2, False)])

    def test_run_passes_the_remaining_budget_to_the_fetch(self):
        api = FleetAPI([feature(1)])
        controller = Controller(api, "a/b", deadline=100.0, clock=lambda: 30.0)
        with patch("flow_controller.contents", return_value=(json.dumps(POLICY).encode(), "blob")), \
                patch("flow_controller.authorized_label", return_value=False), \
                patch("flow_controller.checkout_objects") as checkout, \
                patch("flow_controller.Repository", FakeSimulation):
            FakeSimulation.conflict = False
            controller.run()
        self.assertLessEqual(checkout.call_args.kwargs["timeout"], 70.0)
        self.assertGreater(checkout.call_args.kwargs["timeout"], 0)


    def test_one_bare_repository_is_shared_by_the_whole_run(self):
        api = FleetAPI([feature(1), feature(2)])
        controller = Controller(api, "a/b")
        with patch("flow_controller.contents", return_value=(json.dumps(POLICY).encode(), "blob")), \
                patch("flow_controller.authorized_label", return_value=False), \
                patch("flow_controller.checkout_objects") as checkout, \
                patch("flow_controller.Repository", FakeSimulation):
            FakeSimulation.conflict = False
            controller.run()
        directories = [call.args[0] for call in checkout.call_args_list]
        self.assertEqual(len(directories), 2)
        self.assertEqual(directories[0], directories[1])
        self.assertIsNone(controller.workdir)


if __name__ == "__main__":
    unittest.main()
