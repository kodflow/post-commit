import io
import json
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

from flow_controller import Controller, validation_receipt
from flow_core import Review, Verdict, Volume
from test_flow_policy import example_policy


class ValidationAPI:
    def __init__(self):
        self.receipt = {"version": 1, "pr": 1, "head": "h", "base": "b", "merge": "m", "run_id": 9, "attempt": 1}
        self.run_status = "completed"
        self.jobs = [{"name": name, "status": "completed", "conclusion": "success"}
                     for name in ("ci-lint", "ci-unit", "ci-heavy")]

    def pages(self, endpoint, field=None, parameters=None):
        if endpoint.endswith("/runs"):
            return [{"id": 9, "path": ".github/workflows/ci.yml", "status": self.run_status}]
        if endpoint.endswith("artifacts"):
            return [{"id": 4, "name": "flow-candidate-1", "expired": False, "size_in_bytes": 500}]
        return self.jobs

    def request(self, method, endpoint, payload=None, **kwargs):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("flow-candidate.json", json.dumps(self.receipt))
        return stream.getvalue()


class ControllerTests(unittest.TestCase):
    def pr(self, number=1, base="develop"):
        return {"number": number, "state": "open", "draft": False, "base": {"ref": base, "sha": "b"},
                "head": {"sha": "h", "ref": "feature", "repo": {"full_name": "a/b"}}, "merge_commit_sha": "m"}

    def test_receipt_binds_ci_to_head_base_merge_and_attempt(self):
        api = ValidationAPI()
        policy = example_policy() | {"qualification_workflow": ".github/workflows/ci.yml"}
        checks, error = validation_receipt(api, "a/b", self.pr(), policy)
        self.assertFalse(error)
        self.assertEqual(checks["ci-heavy"], "success")
        for field in ("base", "head", "merge", "attempt", "run_id", "pr"):
            original = api.receipt[field]
            api.receipt[field] = "old"
            self.assertEqual(validation_receipt(api, "a/b", self.pr(), policy)[1], "stale-validation")
            api.receipt[field] = original

    def test_latest_running_validation_does_not_reuse_old_success(self):
        api = ValidationAPI()
        api.run_status = "in_progress"
        api.request = lambda *args, **kwargs: self.fail("a running run's receipt is read without review_after_checks")
        policy = example_policy() | {"qualification_workflow": ".github/workflows/ci.yml"}
        self.assertEqual(validation_receipt(api, "a/b", self.pr(), policy), ({}, "validation-running"))

    def test_green_local_summaries_do_not_bypass_external_e2e(self):
        api = ValidationAPI()
        policy = example_policy() | {"qualification_workflow": ".github/workflows/ci.yml", "external_e2e": {"context": "external"}}
        with patch("flow_controller.external_e2e_receipt", return_value="external-e2e-not-completed") as gate:
            self.assertEqual(validation_receipt(api, "a/b", self.pr(), policy), ({}, "external-e2e-not-completed"))
            self.assertEqual(gate.call_args.args[2], "m")

    def test_duplicate_or_skipped_summary_is_not_success(self):
        api = ValidationAPI()
        api.jobs[0]["conclusion"] = "skipped"
        api.jobs.append(dict(api.jobs[1]))
        policy = example_policy() | {"qualification_workflow": ".github/workflows/ci.yml"}
        checks, _ = validation_receipt(api, "a/b", self.pr(), policy)
        self.assertEqual(checks["ci-lint"], "skipped")
        self.assertNotIn("ci-unit", checks)

    def test_running_validation_reports_finished_summaries_only_when_early_review_is_declared(self):
        api = ValidationAPI()
        api.run_status = "in_progress"
        api.jobs[2]["status"] = "in_progress"
        api.jobs[2]["conclusion"] = None
        policy = example_policy() | {"qualification_workflow": ".github/workflows/ci.yml",
                                     "review_after_checks": ["ci-lint", "ci-unit"]}
        checks, error = validation_receipt(api, "a/b", self.pr(), policy)
        self.assertEqual(error, "validation-running")
        self.assertEqual(checks, {"ci-lint": "success", "ci-unit": "success"})
        api.receipt["head"] = "old"
        self.assertEqual(validation_receipt(api, "a/b", self.pr(), policy), ({}, "stale-validation"))

    def test_no_status_or_merge_mutation_in_dry_run(self):
        class NoWrites:
            def request(self, method, endpoint, payload=None):
                if method != "GET":
                    raise AssertionError("unexpected write")
        self.assertIsNone(Controller(NoWrites(), "a/b").status("sha", "flow-admission", "success", "ok"))

    def test_reviews_requested_once_per_head_base_pair(self):
        class Requests:
            def __init__(self):
                self.comments = []
            def request(self, method, endpoint, payload=None):
                self.comments.append({"user": {"login": "kodflow-ci[bot]"}, "body": payload["body"]})
        api = Requests()
        controller = Controller(api, "a/b", apply=True)
        pr = self.pr()
        both = ("qodo", "coderabbit")
        controller.request_reviews(pr, [], both)
        self.assertEqual(len(api.comments), 2)
        controller.request_reviews(pr, api.comments, both)
        self.assertEqual(len(api.comments), 2)
        pr["head"]["sha"] = "new-head"
        controller.request_reviews(pr, api.comments, both)
        self.assertEqual(len(api.comments), 4)

    def test_only_declared_reviewers_are_requested(self):
        class Requests:
            def __init__(self):
                self.comments = []
            def request(self, method, endpoint, payload=None):
                self.comments.append({"user": {"login": "kodflow-ci[bot]"}, "body": payload["body"]})
        api = Requests()
        controller = Controller(api, "a/b", apply=True)
        controller.request_reviews(self.pr(), [], ("coderabbit",))
        self.assertEqual(len(api.comments), 1)
        self.assertIn("@coderabbitai full review", api.comments[0]["body"])
        self.assertNotIn("qodo", api.comments[0]["body"])
        self.assertNotIn("/agentic_review", api.comments[0]["body"])

    def test_dry_run_never_posts_review_commands(self):
        class NoWrites:
            def request(self, *args, **kwargs):
                raise AssertionError("unexpected write")
        Controller(NoWrites(), "a/b").request_reviews(self.pr(), [], ("coderabbit", "qodo"))

    def test_only_one_merge_per_snapshot_then_fleet_state_is_refetched(self):
        policy = example_policy() | {"managed_files": {}, "qualification_workflow": ".github/workflows/ci.yml"}
        first, second = self.pr(1), self.pr(2)
        class Merges:
            def __init__(self):
                self.merged = []
            def pages(self, endpoint, **kwargs):
                return [first, second]
            def request(self, method, endpoint, payload=None):
                if method == "PUT":
                    self.merged.append(endpoint)
                    return {"merged": True}
                return first if endpoint.endswith("/1") else second
        api = Merges()
        controller = Controller(api, "a/b", apply=True)
        with patch("flow_controller.contents", return_value=(json.dumps(policy).encode(), "blob")), \
                patch.object(controller, "writer_locked", return_value=True), \
                patch.object(controller, "evaluate", return_value=("flow-admission", Verdict(True, "within-budget"), ("m", "d"))) as evaluate, \
                patch.object(controller, "status"), patch.object(controller, "fresh", return_value=True), \
                patch("flow_controller.authorized_label", return_value=True):
            result = controller.run()
        self.assertEqual(len(api.merged), 1)
        self.assertEqual(evaluate.call_count, 1)
        self.assertTrue(result[0]["merged"])

    def test_promotion_merge_keeps_develop_feature_merge_does_not_touch_it(self):
        policy = example_policy() | {"managed_files": {}, "qualification_workflow": ".github/workflows/ci.yml"}
        promotion = self.pr(1, base="main") | {"head": {"sha": "h", "ref": "develop", "repo": {"full_name": "a/b"}}}
        for pr, kept in ((promotion, True), (self.pr(2), False)):
            class Merges:
                def pages(self, endpoint, **kwargs):
                    return [pr]
                def request(self, method, endpoint, payload=None):
                    return {"merged": True} if method == "PUT" else pr
            controller = Controller(Merges(), "a/b", apply=True)
            with patch("flow_controller.contents", return_value=(json.dumps(policy).encode(), "blob")), \
                    patch.object(controller, "writer_locked", return_value=True), \
                    patch.object(controller, "evaluate", return_value=("flow-promotion", Verdict(True, "qualified"), ("m", "d"))), \
                    patch.object(controller, "status"), patch.object(controller, "fresh", return_value=True), \
                    patch.object(controller, "keep_develop", return_value=True) as keep, \
                    patch("flow_controller.authorized_label", return_value=True):
                result = controller.run()
            self.assertTrue(result[0]["merged"])
            self.assertEqual(keep.called, kept)
            if kept:
                keep.assert_called_once_with("h")

    def test_missing_exclusive_writer_rule_prevents_merging(self):
        class Empty:
            def pages(self, endpoint):
                return []
        self.assertFalse(Controller(Empty(), "a/b").writer_locked(example_policy()))

    def test_writer_bypass_must_not_bypass_other_rules(self):
        policy = example_policy()
        class Wrong:
            def pages(self, endpoint):
                return [{"type": "update", "ruleset_id": 1, "ruleset_source_type": "Repository"}]
            def request(self, method, endpoint, payload=None):
                return {"name": "flow-writer", "enforcement": "active", "bypass_actors": [{
                    "actor_type": "Integration", "actor_id": policy["merger_app_id"], "bypass_mode": "pull_request"}],
                    "rules": [{"type": "update"}, {"type": "required_status_checks"}]}
        self.assertFalse(Controller(Wrong(), "a/b").writer_locked(policy))

    def test_writer_lock_holds_when_bypass_actors_are_hidden(self):
        # The App's token (Administration: read) is never shown bypass_actors.
        def ruleset(can_bypass):
            class Hidden:
                def pages(self, endpoint):
                    return [{"type": "update", "ruleset_id": 1, "ruleset_source_type": "Repository"}]
                def request(self, method, endpoint, payload=None):
                    return {"name": "flow-writer", "enforcement": "active", "rules": [{"type": "update"}],
                            "current_user_can_bypass": can_bypass}
            return Hidden()
        policy = example_policy()
        self.assertTrue(Controller(ruleset("pull_requests_only"), "a/b").writer_locked(policy))
        for can_bypass in ("always", "never", "exempt", None):
            self.assertFalse(Controller(ruleset(can_bypass), "a/b").writer_locked(policy), can_bypass)

    def test_visible_bypass_actors_must_match_exactly(self):
        policy = example_policy()
        class Extra:
            def pages(self, endpoint):
                return [{"type": "update", "ruleset_id": 1, "ruleset_source_type": "Repository"}]
            def request(self, method, endpoint, payload=None):
                return {"name": "flow-writer", "enforcement": "active", "rules": [{"type": "update"}],
                        "current_user_can_bypass": "pull_requests_only",
                        "bypass_actors": [
                            {"actor_type": "Integration", "actor_id": policy["merger_app_id"], "bypass_mode": "pull_request"},
                            {"actor_type": "RepositoryRole", "actor_id": 5, "bypass_mode": "always"}]}
        self.assertFalse(Controller(Extra(), "a/b").writer_locked(policy))

    def test_freshness_rechecks_freeze_before_develop_merge(self):
        pr = self.pr()
        promotion = self.pr(2, "main")
        promotion["head"]["ref"] = "develop"
        class Fresh:
            def request(self, method, endpoint, payload=None):
                if "/pulls/" in endpoint:
                    return pr
                return {"object": {"sha": "main" if endpoint.endswith("main") else "develop"}}
            def pages(self, endpoint, **kwargs):
                return [promotion]
        with patch("flow_controller.authorized_label", side_effect=lambda a, r, p, label: label == "flow:merge"):
            self.assertFalse(Controller(Fresh(), "a/b").fresh(pr, "main", "develop"))


class FakeGit:
    """The candidate checkout of a promotion: develop at h, main at b."""

    def __init__(self, directory):
        pass

    def commit(self, ref):
        return {"main": "b", "develop": "h", "candidate": "h"}[ref]

    def git(self, *args):
        return SimpleNamespace(stdout=b"mb\n" if args[0] == "merge-base" else b"a.go\0")

    def metrics(self, base, head, patterns):
        return Volume(1, 1, 1, 1)


class PromotionAPI:
    """Records the review commands and statuses the controller posts."""

    def __init__(self):
        self.comments, self.writes = [], []

    def pages(self, endpoint, field=None, parameters=None):
        return list(self.comments) if endpoint.endswith("/comments") else []

    def request(self, method, endpoint, payload=None, **kwargs):
        self.writes.append((method, endpoint))
        if endpoint.endswith("/comments"):
            self.comments.append({"user": {"login": "kodflow-ci[bot]"}, "body": payload["body"]})
            return {}
        return payload | {"created_at": "2026-12-18T10:00:00Z", "creator": {"login": "kodflow-ci[bot]"}}


class EarlyReviewTests(unittest.TestCase):
    """review_after_checks moves the paid review request, never the merge."""

    FAST = {"ci-lint": "success", "ci-unit": "success"}
    ALL = FAST | {"ci-heavy": "success"}

    def promotion(self):
        return {"number": 7, "state": "open", "draft": False, "mergeable": True,
                "base": {"ref": "main", "sha": "b"}, "merge_commit_sha": "m",
                "head": {"sha": "h", "ref": "develop", "repo": {"full_name": "a/b"}}}

    def evaluate(self, policy, receipt, api=None):
        """One controller pass on a promotion whose reviews are already complete.

        A complete review is planted so that CI is the only thing left that
        can hold the merge: the verdict then shows exactly what CI decides.
        """
        api = api or PromotionAPI()
        policy = policy | {"managed_files": {}, "qualification_workflow": ".github/workflows/ci.yml"}
        done = Review("h", "b", True, True, 0)
        with patch("flow_controller.contents", return_value=(json.dumps(policy).encode(), "blob")), \
                patch("flow_controller.authorized_label", return_value=False), \
                patch("flow_controller.checkout_objects"), \
                patch("flow_controller.Repository", FakeGit), \
                patch("flow_controller.validation_receipt", return_value=receipt), \
                patch("flow_controller.unresolved_threads", return_value={"qodo": [], "coderabbit": []}), \
                patch("flow_controller.evidence", return_value=done):
            _, verdict, _ = Controller(api, "a/b", apply=True).evaluate(self.promotion(), [], policy)
        return verdict, api

    def early(self):
        return example_policy() | {"review_after_checks": ["ci-lint", "ci-unit"]}

    def requests(self, api):
        return [c["body"].split("\n")[0] for c in api.comments]

    def test_review_requested_while_the_slow_lane_still_runs(self):
        verdict, api = self.evaluate(self.early(), (dict(self.FAST), "validation-running"))
        self.assertEqual(sorted(self.requests(api)), ["/agentic_review", "@coderabbitai full review"])
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.reason, "validation-running")

    def test_completed_run_with_slow_lane_red_requests_review_but_refuses_merge(self):
        verdict, api = self.evaluate(self.early(), (self.FAST | {"ci-heavy": "failure"}, ""))
        self.assertEqual(len(api.comments), 2)
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.reason, "validation-incomplete")

    def test_no_review_while_a_fast_check_is_red_or_absent(self):
        for checks in ({"ci-lint": "failure", "ci-unit": "success"}, {"ci-lint": "success"},
                       {"ci-lint": "success", "ci-unit": "skipped"}, {}):
            verdict, api = self.evaluate(self.early(), (checks, "validation-running"))
            self.assertEqual(api.comments, [], checks)
            self.assertFalse(verdict.allowed, checks)

    def test_receipt_errors_other_than_running_never_request_review(self):
        for error in ("stale-validation", "candidate-receipt-missing", "validation-not-started"):
            verdict, api = self.evaluate(self.early(), (dict(self.FAST), error))
            self.assertEqual(api.comments, [], error)
            self.assertEqual(verdict.reason, error)

    def test_end_of_ci_never_requests_a_second_review(self):
        api = PromotionAPI()
        self.evaluate(self.early(), (dict(self.FAST), "validation-running"), api)
        self.assertEqual(len(api.comments), 2)
        verdict, api = self.evaluate(self.early(), (dict(self.ALL), ""), api)
        self.assertEqual(len(api.comments), 2)
        self.assertTrue(verdict.allowed)
        self.assertEqual(verdict.reason, "qualified")

    def test_without_the_option_review_waits_for_all_of_ci(self):
        for receipt in ((dict(self.FAST), "validation-running"), ({}, "validation-running"),
                        (self.FAST | {"ci-heavy": "failure"}, "")):
            verdict, api = self.evaluate(example_policy(), receipt)
            self.assertEqual(api.comments, [], receipt)
            self.assertFalse(verdict.allowed)
        verdict, api = self.evaluate(example_policy(), (dict(self.ALL), ""))
        self.assertEqual(len(api.comments), 2)
        self.assertTrue(verdict.allowed)

    def test_merge_waits_for_every_required_check(self):
        # The run reached its end, every review is complete, and only the
        # slow summary is missing or not green: nothing may merge.
        for heavy in ("failure", "cancelled", "skipped", None):
            checks = dict(self.FAST) if heavy is None else self.FAST | {"ci-heavy": heavy}
            for error in ("", "validation-running"):
                verdict, _ = self.evaluate(self.early(), (checks, error))
                self.assertFalse(verdict.allowed, (heavy, error))

    def test_refused_promotion_is_never_merged(self):
        pr = self.promotion()
        class Merges(PromotionAPI):
            def pages(self, endpoint, field=None, parameters=None):
                return [pr] if endpoint.endswith("/pulls") else super().pages(endpoint)
            def request(self, method, endpoint, payload=None, **kwargs):
                if method == "PUT":
                    raise AssertionError("merged before every required check passed")
                return pr if method == "GET" else super().request(method, endpoint, payload)
        api = Merges()
        policy = self.early() | {"managed_files": {}, "qualification_workflow": ".github/workflows/ci.yml"}
        controller = Controller(api, "a/b", apply=True)
        verdict, _ = self.evaluate(self.early(), (dict(self.FAST), "validation-running"))
        with patch("flow_controller.contents", return_value=(json.dumps(policy).encode(), "blob")), \
                patch.object(controller, "writer_locked", return_value=True), \
                patch.object(controller, "evaluate", return_value=("flow-promotion", verdict, ("b", "h"))), \
                patch.object(controller, "fresh", return_value=True), \
                patch("flow_controller.authorized_label", return_value=True):
            result = controller.run()
        self.assertEqual(result[0]["merged"], False)
        self.assertEqual(result[0]["reason"], "validation-running")


if __name__ == "__main__":
    unittest.main()
