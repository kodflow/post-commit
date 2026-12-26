"""promotion_review: a policy may let the CI alone qualify a promotion.

Runs come from project_fixture: real Git objects, contents(), labels, simulation
and fresh(), and an API that fails the test when a review or comment is read.
"""

import contextlib
import io
import json
import unittest
from unittest.mock import patch

from flow_cli import main as flow_cli
from flow_controller import validation_receipt
from flow_core import Limits, Verdict, admit_integration, admit_promotion
from flow_policy import validate_policy
from project_fixture import MANAGED, POLICY_PATH, Project, ProjectAPI, play
from test_flow_admission import GREEN
from test_flow_controller import ValidationAPI
from test_flow_policy import example_policy
from test_flow_volume import ADMIN, CI, SMALL, WRITER


class PolicyKeyTests(unittest.TestCase):
    def test_a_boolean_is_accepted_and_the_key_is_optional(self):
        for options in ({}, {"promotion_review": True}, {"promotion_review": False}):
            policy = example_policy() | options
            self.assertEqual(validate_policy(policy), policy)

    def test_anything_else_is_refused(self):
        for value in (None, 0, 1, "false", "", [], {}):
            with self.assertRaisesRegex(ValueError, "promotion_review", msg=repr(value)):
                validate_policy(example_policy() | {"promotion_review": value})

    def test_reviewers_stay_required(self):
        with self.assertRaises(ValueError):
            validate_policy(example_policy(()) | {"promotion_review": False})


class LotTests(unittest.TestCase):
    def lot(self, files=None, **options):
        project = Project(self, **{"promotion_review": False} | options)
        project.commit("lot", files or {"feature": "a\nb\nc\n"}, "develop")
        return ProjectAPI(project).propose(1, "lot")

    def refused(self, api, reason, **options):
        result = play(api, **options)[0][1]
        self.assertEqual((api.merged, result["allowed"], result["reason"]), ([], False, reason))

    def test_every_ceiling_is_gone_and_nothing_is_measured(self):
        api = self.lot()
        results, controller = play(api)
        self.assertEqual((results[1]["reason"], results[1]["violations"], api.merged), ("no-volume-ceiling", (), [1]))
        self.assertEqual(api.statuses, [("flow-admission", "success", "no-volume-ceiling")])
        self.assertEqual(controller.authorizations, {1: set()})

    def test_the_same_lot_is_refused_without_the_key(self):
        self.refused(self.lot(promotion_review=True), "hard-limit-recovery-must-not-grow", measured=True)

    def test_flow_volume_has_nothing_to_lift(self):
        api = self.lot().label(1, "flow:volume", ADMIN)
        results, controller = play(api, before_land=lambda: api.unlabel(1, "flow:volume"))
        self.assertEqual((results[1]["reason"], api.merged), ("no-volume-ceiling", [1]))
        self.assertEqual(controller.authorizations, {1: set()})
        # Not even read: nobody asks whether the account is an administrator.
        self.assertNotIn(f"GET repos/a/b/collaborators/{ADMIN}/permission", api.calls)

    def test_conflict_still_blocks(self):
        api = self.lot({"work": "lot\n"})
        api.project.commit("develop", {"work": "develop\n"})
        self.refused(api, "merge-conflict")

    def test_managed_file_still_blocks(self):
        self.refused(self.lot({MANAGED: "edited\n"}), "managed-policy-file-changed")

    def test_promotion_freeze_still_blocks_and_correction_lifts_it(self):
        api = self.lot().propose(2, "develop", "main", merge=False)
        self.refused(api, "promotion-frozen")
        api.label(1, "flow:correction", WRITER)
        results, controller = play(api)
        self.assertEqual((results[1]["reason"], api.merged), ("no-volume-ceiling", [1]))
        self.assertEqual(controller.authorizations[1], {"flow:correction"})

    def test_required_checks_still_block(self):
        api = self.lot()
        api.jobs = [dict(GREEN[0], conclusion="failure")]
        self.refused(api, "required-checks-failed")

    def test_flow_merge_and_fresh_still_decide(self):
        api = self.lot().unlabel(1, "flow:merge")
        self.assertFalse(play(api)[0][1]["merged"])
        api = self.lot()
        self.refused(api, "base-or-head-changed", before_land=lambda: api.unlabel(1, "flow:merge"))
        api = self.lot()
        self.refused(api, "base-or-head-changed",
                     before_land=lambda: api.project.commit("develop", {"other": "x\n"}))


class PromotionTests(unittest.TestCase):
    def promotion(self, **options):
        return ProjectAPI(Project(self, **{"promotion_review": False} | options)).propose(1, "develop", "main")

    refused = LotTests.refused

    def test_ci_alone_qualifies_and_no_review_is_asked_or_read(self):
        # ProjectAPI fails on any comment, review or thread; metrics fails too.
        api = self.promotion().label(1, "flow:volume", ADMIN)
        results, controller = play(api, before_land=lambda: api.unlabel(1, "flow:volume"))
        self.assertEqual((results[1]["reason"], results[1]["violations"], api.merged), ("qualified-by-ci", (), [1]))
        self.assertEqual(api.statuses, [("flow-promotion", "success", "qualified-by-ci")])
        self.assertEqual(controller.authorizations, {1: set()})

    def test_every_promotion_check_must_succeed(self):
        api = self.promotion()
        for name in CI:
            for conclusion in ("failure", "cancelled", "skipped", "neutral", None):
                with self.subTest(name=name, conclusion=conclusion):
                    self.refused(api, "validation-incomplete", receipt=(CI | {name: conclusion}, ""))

    def test_a_receipt_error_refuses_even_when_every_check_is_green(self):
        api = self.promotion()
        for error in ("validation-running", "stale-validation", "candidate-receipt-missing"):
            self.refused(api, error, receipt=(CI, error))

    def test_review_after_checks_is_accepted_and_ignored(self):
        early = {"review_after_checks": ["ci-lint", "ci-unit"]}
        partial = {"ci-lint": "success", "ci-unit": "success"}
        self.refused(self.promotion(**early), "validation-running", receipt=(partial, "validation-running"))
        # The receipt of a running run is not even read.
        api = ValidationAPI()
        api.run_status = "in_progress"
        api.request = lambda *args, **kwargs: self.fail("a running run's receipt is read")
        pr = {"number": 1, "base": {"sha": "b"}, "head": {"sha": "h"}, "merge_commit_sha": "m"}
        policy = example_policy() | early | {"qualification_workflow": MANAGED, "promotion_review": False}
        self.assertEqual(validation_receipt(api, "a/b", pr, policy), ({}, "validation-running"))

    def test_source_base_head_and_mergeability_still_decide(self):
        for change, reason in ((lambda pr: pr.update(mergeable=False), "draft-conflicting-or-mergeability-pending"),
                               (lambda pr: pr.update(mergeable=None), "draft-conflicting-or-mergeability-pending"),
                               (lambda pr: pr.update(draft=True), "draft-conflicting-or-mergeability-pending"),
                               (lambda pr: pr["base"].update(sha="old"), "base-changed"),
                               (lambda pr: pr["head"].update(repo={"full_name": "x/b"}), "retargeted-to-develop")):
            api = self.promotion()
            change(api.prs[1])
            request = api.request
            api.request = lambda method, *args, **kwargs: {} if method == "PATCH" else request(method, *args, **kwargs)
            self.refused(api, reason)
        api = self.promotion()
        api.project.commit("other", {"x": "x\n"}, "develop")
        api.branches[1] = "other"
        self.refused(api, "candidate-changed")

    def test_managed_file_still_blocks(self):
        api = self.promotion()
        api.project.commit("develop", {MANAGED: "edited\n"})
        self.refused(api.propose(1, "develop", "main"), "managed-policy-file-changed")

    def test_flow_merge_and_fresh_still_decide(self):
        api = self.promotion().unlabel(1, "flow:merge")
        self.assertFalse(play(api)[0][1]["merged"])
        api = self.promotion()
        self.refused(api, "base-or-head-changed", before_land=lambda: api.unlabel(1, "flow:merge"))
        api = self.promotion()
        self.refused(api, "base-or-head-changed", before_land=lambda: api.project.commit("main", {"y": "y\n"}))


class CoreTests(unittest.TestCase):
    caps = {"one": Limits(SMALL, SMALL)}

    def test_integration(self):
        def admit(**options):
            return admit_integration({}, {}, self.caps, **{"promotion_open": False, "correction_authorized": False,
                                                           "volume_ceiling": False} | options)
        self.assertEqual(admit(), Verdict(True, "no-volume-ceiling"))
        self.assertEqual(admit(governance_passed=False).reason, "governance-failed")
        self.assertEqual(admit(conflicts=True).reason, "merge-conflict")
        self.assertEqual(admit(promotion_open=True).reason, "promotion-frozen")
        with self.assertRaises(ValueError):
            admit(volume_ceiling=True)

    def test_promotion(self):
        arguments = dict(head="h", base="b", source_repository="a/b", repository="a/b", source_branch="develop",
                         volumes={}, limits=self.caps, reviews={}, checks={"unit": "success"},
                         required_checks=("unit",), review_required=False)
        self.assertEqual(admit_promotion(**arguments), Verdict(True, "qualified-by-ci"))
        for change, reason in (({"review_required": True}, "missing-review-evidence"),
                               ({"source_branch": "topic"}, "invalid-promotion-source"),
                               ({"base": "h"}, "invalid-candidate"),
                               ({"conflicts": True}, "candidate-not-ready"), ({"draft": True}, "candidate-not-ready"),
                               ({"checks": {}}, "validation-incomplete")):
            verdict = admit_promotion(**arguments | change)
            self.assertEqual((verdict.allowed, verdict.reason), (False, reason))


class SimulateCommandTests(unittest.TestCase):
    def test_the_command_answers_like_the_controller(self):
        for options in ({}, {"promotion_review": True}, {"promotion_review": False}):
            for frozen in (False, True):
                with self.subTest(frozen=frozen, **options):
                    project = Project(self, **options)
                    project.commit("lot", {"feature": "a\n"}, "develop")
                    api = ProjectAPI(project).propose(1, "lot")
                    if frozen:
                        api.propose(2, "develop", "main", merge=False)
                    unmeasured = options.get("promotion_review") is False
                    expected = play(api, measured=not unmeasured, receipt=({}, "validation-running"))[0][1]
                    project.git("checkout", "-q", "main")
                    output, seen = io.StringIO(), AssertionError("volume measured") if unmeasured else None
                    measure = patch("flow_git.Repository.metrics", side_effect=seen) if seen else contextlib.nullcontext()
                    with contextlib.redirect_stdout(output), measure:
                        code = flow_cli(["simulate", "--policy", str(project.path / POLICY_PATH), "--repo",
                                         str(project.path), "--head", "lot"] + ["--promotion-open"] * frozen)
                    verdict = json.loads(output.getvalue())["verdict"]
                    self.assertEqual((verdict["allowed"], verdict["reason"], tuple(verdict["violations"]), code),
                                     (expected["allowed"], expected["reason"], expected["violations"],
                                      0 if expected["allowed"] else 1))


if __name__ == "__main__":
    unittest.main()
