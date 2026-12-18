"""review_stage integration: one CodeRabbit review on develop, none on promotion.

The CodeRabbit payloads come from two real promotions of a private fleet
repository (testdata/coderabbit_review_wait.json): only their shape, their
timestamps and CodeRabbit's own boilerplate were kept.
"""

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import flow_evidence
import flow_policy
import flow_reviews
from flow_controller import Controller, review_wait
from flow_core import Limits, Verdict, Volume, admit_promotion
from flow_git import Snapshot
from flow_paths import matches
from test_flow_policy import example_policy


REAL = json.loads((Path(__file__).parent / "testdata/coderabbit_review_wait.json").read_text())


def at(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class ReviewWaitTests(unittest.TestCase):
    def wait(self, number, labeled, now, statuses=(), minutes=20, **override):
        """Replay a real PR as the controller would have read it at now."""
        data = REAL[number] | override
        reviews = [r for r in data["reviews"] if at(r["submitted_at"]) <= at(now)]
        comments = [c for c in data["comments"] if at(c["created_at"]) <= at(now)]
        return review_wait(at(now), labeled, reviews, comments, list(statuses), minutes)

    def test_quota_reply_after_the_label_ends_the_wait(self):
        # 1288: three "included review limit is currently reached" replies.
        self.assertEqual(self.wait("1288", "2026-12-16T09:31:00Z", "2026-12-16T09:40:00Z"), "review-quota")

    def test_nothing_yet_keeps_waiting(self):
        self.assertEqual(self.wait("1288", "2026-12-16T11:30:00Z", "2026-12-16T12:00:00Z", minutes=60),
                         "review-wait")

    def test_summary_comment_modified_after_the_label_never_counts(self):
        # The summary comment was edited at 12:02:26, the review came at 12:02:32.
        self.assertEqual(self.wait("1288", "2026-12-16T11:30:00Z", "2026-12-16T12:02:30Z", minutes=60),
                         "review-wait")
        self.assertEqual(self.wait("1288", "2026-12-16T11:30:00Z", "2026-12-16T12:02:40Z", minutes=60),
                         "review-arrived")

    def test_summary_saying_review_limit_never_counts(self):
        data = json.loads(json.dumps(REAL["1288"]))
        summary = next(c for c in data["comments"] if "summarize by coderabbit.ai" in c["body"])
        summary["body"] += "\nReview limit reached"
        self.assertEqual(self.wait("1288", "2026-12-16T11:30:00Z", "2026-12-16T12:02:30Z", minutes=60,
                                   comments=data["comments"]), "review-wait")

    def test_review_submitted_after_the_label_is_the_arrival(self):
        self.assertEqual(self.wait("1628", "2026-12-18T11:14:00Z", "2026-12-18T11:16:20Z"), "review-arrived")

    def test_review_before_the_label_does_not_count(self):
        self.assertEqual(self.wait("1628", "2026-12-18T11:20:00Z", "2026-12-18T11:30:00Z"), "review-wait")

    def test_timeout(self):
        labeled = "2026-12-18T11:20:00Z"
        self.assertEqual(self.wait("1628", labeled, "2026-12-18T11:39:00Z"), "review-wait")
        self.assertEqual(self.wait("1628", labeled, "2026-12-18T11:41:00Z"), "review-timeout")

    def test_human_command_or_bot_acknowledgement_does_not_end_the_wait(self):
        comments = [
            {"user": {"login": "kodflow"}, "created_at": "2026-12-18T11:21:00Z",
             "updated_at": "2026-12-18T11:21:00Z", "body": "@coderabbitai full review"},
            {"user": {"login": "coderabbitai[bot]"}, "created_at": "2026-12-18T11:21:05Z",
             "updated_at": "2026-12-18T11:21:05Z",
             "body": "<!-- This is an auto-generated reply by CodeRabbit -->\n✅ Actions performed\n\nFull review triggered."},
            # A human quoting the quota sentence is not CodeRabbit.
            {"user": {"login": "kodflow"}, "created_at": "2026-12-18T11:22:00Z",
             "updated_at": "2026-12-18T11:22:00Z", "body": "Your included review limit is currently reached"},
        ]
        self.assertEqual(review_wait(at("2026-12-18T11:30:00Z"), "2026-12-18T11:20:00Z", [], comments, [], 20),
                         "review-wait")

    def test_quota_reply_edited_after_the_label_counts(self):
        comment = next(c for c in REAL["1288"]["comments"] if "review limit" in c["body"])
        edited = dict(comment, created_at="2026-12-16T08:00:00Z", updated_at="2026-12-16T10:00:00Z")
        self.assertEqual(review_wait(at("2026-12-16T10:01:00Z"), "2026-12-16T09:59:00Z", [], [edited], [], 20),
                         "review-quota")

    def test_quota_status_after_the_label_ends_the_wait(self):
        status = {"context": "CodeRabbit", "state": "success", "description": "Review rate limited",
                  "created_at": "2026-12-18T11:25:00Z", "updated_at": "2026-12-18T11:25:00Z"}
        self.assertEqual(review_wait(at("2026-12-18T11:30:00Z"), "2026-12-18T11:20:00Z", [], [], [status], 20),
                         "review-quota")
        old = dict(status, created_at="2026-12-18T11:00:00Z", updated_at="2026-12-18T11:00:00Z")
        self.assertEqual(review_wait(at("2026-12-18T11:30:00Z"), "2026-12-18T11:20:00Z", [], [], [old], 20),
                         "review-wait")
        other = dict(status, context="ci")
        self.assertEqual(review_wait(at("2026-12-18T11:30:00Z"), "2026-12-18T11:20:00Z", [], [], [other], 20),
                         "review-wait")

    def test_review_by_someone_else_is_not_the_arrival(self):
        review = {"user": {"login": "kodflow"}, "state": "APPROVED", "submitted_at": "2026-12-18T11:25:00Z"}
        self.assertEqual(review_wait(at("2026-12-18T11:30:00Z"), "2026-12-18T11:20:00Z", [review], [], [], 20),
                         "review-wait")


def integration(**extra):
    return example_policy() | {"review_stage": "integration", "managed_files": {},
                               "qualification_workflow": ".github/workflows/ci.yml"} | extra


class PolicyTests(unittest.TestCase):
    def test_review_stage_defaults_to_promotion(self):
        self.assertEqual(flow_policy.review_stage(example_policy()), "promotion")
        self.assertEqual(flow_policy.review_stage(flow_policy.validate_policy(integration())), "integration")

    def test_review_wait_defaults_to_twenty_minutes(self):
        self.assertEqual(flow_policy.review_wait_minutes(integration()), 20)
        self.assertEqual(flow_policy.review_wait_minutes(integration(review_wait_minutes=5)), 5)

    def test_invalid_stage_or_wait_is_rejected(self):
        for policy in (example_policy() | {"review_stage": "develop"},
                       example_policy() | {"review_stage": None},
                       integration(review_wait_minutes=0), integration(review_wait_minutes=True),
                       integration(review_wait_minutes="20"), integration(review_wait_minutes=2.5),
                       example_policy() | {"review_wait_minutes": 20},
                       example_policy() | {"review_stage": "promotion", "review_wait_minutes": 20},
                       integration(review_after_checks=["ci-lint"])):
            with self.assertRaises(ValueError, msg=repr(policy)):
                flow_policy.validate_policy(policy)

    def test_protected_paths_are_nonempty_globs(self):
        good = example_policy() | {"protected_paths": ["flow/**", ".github/workflows/**"]}
        self.assertEqual(flow_policy.validate_policy(good)["protected_paths"], ["flow/**", ".github/workflows/**"])
        for value in ([], "flow/**", [""], [1], ["a", "a"], None):
            with self.assertRaises(ValueError, msg=repr(value)):
                flow_policy.validate_policy(example_policy() | {"protected_paths": value})

    def test_qodo_is_no_longer_a_reviewer(self):
        self.assertEqual(flow_policy.REVIEWERS, {"coderabbit"})
        with self.assertRaises(ValueError):
            flow_policy.validate_policy(example_policy(("qodo", "coderabbit")))
        self.assertNotIn("qodo", flow_evidence.PROVIDERS)
        self.assertFalse(hasattr(flow_reviews, "current_qodo_section"))

    def test_the_repository_policy_is_valid_and_guards_the_control_plane(self):
        policy = json.loads((Path(__file__).parent.parent / ".github/flow-policy.json").read_text())
        flow_policy.validate_policy(policy)
        self.assertEqual(policy["review_stage"], "integration")
        for path in ("flow/flow_controller.py", ".github/workflows/flow-control.yml", ".github/flow-policy.json"):
            self.assertTrue(any(matches(path, glob) for glob in policy["protected_paths"]), path)


class CoreTests(unittest.TestCase):
    def args(self):
        caps = {"coderabbit": Limits(Volume(8, 80, 800, 400), Volume(10, 100, 1000, 500))}
        return dict(head="h", base="b", source_repository="o/r", repository="o/r", source_branch="develop",
                    volumes={"coderabbit": Volume(1, 1, 1, 1)}, limits=caps, reviews={},
                    checks={"ci": "success"}, required_checks=("ci",))

    def test_promotion_without_review_when_not_required(self):
        self.assertEqual(admit_promotion(**self.args(), reviews_required=False), Verdict(True, "qualified"))

    def test_reviews_still_required_by_default(self):
        self.assertEqual(admit_promotion(**self.args()).reason, "missing-review-evidence")

    def test_checks_and_limits_still_apply_without_review(self):
        args = self.args() | {"checks": {"ci": "failure"}}
        self.assertEqual(admit_promotion(**args, reviews_required=False).reason, "validation-incomplete")
        args = self.args() | {"volumes": {"coderabbit": Volume(11, 1, 1, 1)}}
        self.assertEqual(admit_promotion(**args, reviews_required=False).reason, "hard-limit")


class FakePromotionGit:
    def __init__(self, directory):
        pass

    def commit(self, ref):
        return {"main": "b", "develop": "h", "candidate": "h"}[ref]

    def git(self, *args):
        return SimpleNamespace(stdout=b"mb\n" if args[0] == "merge-base" else FakePromotionGit.paths)

    def metrics(self, base, head, patterns):
        return Volume(1, 1, 1, 1)

    def simulate(self, main, develop, head, providers):
        volume = {name: Volume(1, 1, 1, 1) for name in providers}
        return Snapshot(main, develop, head, "tree", volume, volume)


FakePromotionGit.paths = b"src/a.go\0"


class ReadOnlyAPI:
    """Serves reads; any write is a failure. Records every endpoint read."""

    def __init__(self, labeled_at=None, reviews=(), comments=()):
        self.reads, self.labeled_at = [], labeled_at
        self.reviews, self.comments = list(reviews), list(comments)

    def pages(self, endpoint, field=None, parameters=None):
        self.reads.append(endpoint)
        if endpoint.endswith("/events"):
            if not self.labeled_at:
                return []
            return [{"event": "labeled", "label": {"name": "flow:merge"}, "created_at": self.labeled_at,
                     "actor": {"login": "kodflow"}}]
        if endpoint.endswith("/reviews"):
            return self.reviews
        if endpoint.endswith("/comments"):
            return self.comments
        if endpoint.endswith("/statuses"):
            return []
        raise AssertionError("unexpected listing: " + endpoint)

    def request(self, method, endpoint, payload=None, **kwargs):
        raise AssertionError(f"unexpected request in a dry run: {method} {endpoint}")


def promotion():
    return {"number": 7, "state": "open", "draft": False, "mergeable": True, "merge_commit_sha": "m",
            "base": {"ref": "main", "sha": "b"}, "labels": [{"name": "flow:merge"}],
            "head": {"sha": "h", "ref": "develop", "repo": {"full_name": "a/b"}}}


def feature():
    return {"number": 8, "state": "open", "draft": False, "mergeable": None, "merge_commit_sha": "m",
            "base": {"ref": "develop", "sha": "old"}, "labels": [{"name": "flow:merge"}],
            "head": {"sha": "h", "ref": "feature", "repo": {"full_name": "a/b"}}}


class ControllerStageTests(unittest.TestCase):
    def evaluate(self, pr, policy, api, *, now="2026-12-18T12:00:00Z", labels=()):
        controller = Controller(api, "a/b", wallclock=lambda: at(now))
        def label(api_, repo, current, name, admin_only=False):
            return name in labels
        def no_review(*args, **kwargs):
            raise AssertionError("integration stage reads no promotion review evidence")
        with patch("flow_controller.contents", return_value=(json.dumps(policy).encode(), "blob")), \
                patch("flow_controller.authorized_label", side_effect=label), \
                patch("flow_controller.checkout_objects"), \
                patch("flow_controller.Repository", FakePromotionGit), \
                patch("flow_controller.validation_receipt", return_value=({c: "success" for c in policy["promotion_checks"]}, "")), \
                patch("flow_controller.evidence", side_effect=no_review), \
                patch("flow_controller.unresolved_threads", side_effect=no_review):
            return controller.evaluate(pr, [], policy)[1]

    def test_green_promotion_is_qualified_without_any_review_activity(self):
        api = ReadOnlyAPI()
        verdict = self.evaluate(promotion(), integration(), api)
        self.assertEqual(verdict, Verdict(True, "qualified"))
        self.assertFalse([e for e in api.reads if e.endswith(("/comments", "/reviews"))])

    def test_promotion_stage_still_waits_for_its_review(self):
        # The promotion-stage path anchors a review first; a dry run cannot.
        policy = integration() | {"review_stage": "promotion"}
        self.assertEqual(self.evaluate(promotion(), policy, ReadOnlyAPI()).reason,
                         "review-anchor-not-created-in-dry-run")

    def test_feature_waits_for_coderabbit_after_its_label(self):
        api = ReadOnlyAPI(labeled_at="2026-12-18T11:50:00Z")
        self.assertEqual(self.evaluate(feature(), integration(), api), Verdict(False, "review-wait"))

    def test_feature_admitted_once_the_review_arrived(self):
        review = {"user": {"login": "coderabbitai[bot]"}, "state": "COMMENTED", "submitted_at": "2026-12-18T11:55:00Z"}
        api = ReadOnlyAPI(labeled_at="2026-12-18T11:50:00Z", reviews=[review])
        self.assertEqual(self.evaluate(feature(), integration(), api), Verdict(True, "within-budget"))

    def test_feature_admitted_when_the_wait_expired(self):
        api = ReadOnlyAPI(labeled_at="2026-12-18T11:30:00Z")
        self.assertEqual(self.evaluate(feature(), integration(), api), Verdict(True, "within-budget"))

    def test_promotion_stage_feature_never_waits(self):
        api = ReadOnlyAPI(labeled_at="2026-12-18T11:59:00Z")
        policy = integration() | {"review_stage": "promotion"}
        self.assertEqual(self.evaluate(feature(), policy, api), Verdict(True, "within-budget"))
        self.assertFalse([e for e in api.reads if e.endswith(("/reviews", "/comments"))])

    def test_protected_path_needs_flow_policy(self):
        FakePromotionGit.paths = b"src/a.go\0flow/flow_controller.py\0"
        self.addCleanup(setattr, FakePromotionGit, "paths", b"src/a.go\0")
        policy = integration(protected_paths=["flow/**"])
        for pr in (feature(), promotion()):
            verdict = self.evaluate(pr, policy, ReadOnlyAPI(labeled_at="2026-12-18T11:00:00Z"))
            self.assertEqual(verdict, Verdict(False, "protected-path-changed", ("flow/flow_controller.py",)))
            verdict = self.evaluate(pr, policy, ReadOnlyAPI(labeled_at="2026-12-18T11:00:00Z"),
                                    labels=("flow:policy",))
            self.assertTrue(verdict.allowed, pr["base"]["ref"])

    def test_unprotected_change_passes(self):
        policy = integration(protected_paths=["flow/**"])
        verdict = self.evaluate(feature(), policy, ReadOnlyAPI(labeled_at="2026-12-18T11:00:00Z"))
        self.assertTrue(verdict.allowed)

    def test_no_qodo_command_is_left_in_the_controller(self):
        source = Path(__file__).with_name("flow_controller.py").read_text()
        self.assertNotIn("/agentic_review", source)
        self.assertNotIn("qodo", source)

if __name__ == "__main__":
    unittest.main()
