"""flow:volume: an administrator lifts the volume ceilings of one pull request.

Runs go through Controller.run with the real authorized_label and the real
fresh(): only Git objects, the CI receipt and the review evidence are planted.
The fake API is loud: an endpoint it does not serve fails the test.
"""

import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from flow_controller import Controller
from flow_core import VOLUME_EXCEPTION, Limits, Review, Verdict, Volume, admit_integration, admit_promotion
from flow_git import MergeConflict, Snapshot
from test_flow_admission import GREEN, POLICY, RULES


MANAGED = ".github/workflows/ci.yml"
GUARDED = POLICY | {"managed_files": {MANAGED: "pinned"}}
# The ceilings of POLICY are 80/100 files; every other measure stays small.
SMALL, SOFT, HARD = (Volume(files, 10, 10, 10) for files in (5, 90, 120))
ADMIN, WRITER = "admin-user", "writer-user"
CI = {"ci-lint": "success", "ci-unit": "success", "ci-heavy": "success"}
REVIEWED = Review("d", "m", True, True, 0)


class LabelAPI:
    """Pull requests, label events, permissions, develop's jobs and merges."""

    def __init__(self):
        self.prs, self.events, self.merged, self.statuses = {}, {}, [], []
        self.jobs = GREEN

    def open(self, number, base="develop", draft=False):
        head = {"sha": "d" if base == "main" else f"h{number}", "repo": {"full_name": "a/b"},
                "ref": "develop" if base == "main" else f"feature-{number}"}
        self.prs[number] = {"number": number, "state": "open", "draft": draft, "mergeable": True, "merged": False,
                            "base": {"ref": base, "sha": "m"}, "head": head, "labels": []}
        self.events[number] = []
        return self

    def label(self, number, name, actor):
        self.prs[number]["labels"].append({"name": name})
        self.events[number].append({"event": "labeled", "label": {"name": name}, "actor": {"login": actor}})
        return self

    def unlabel(self, number, name, actor=ADMIN):
        self.prs[number]["labels"] = [item for item in self.prs[number]["labels"] if item["name"] != name]
        self.events[number].append({"event": "unlabeled", "label": {"name": name}, "actor": {"login": actor}})
        return self

    def pages(self, endpoint, field=None, parameters=None):
        if endpoint == "repos/a/b/pulls":
            return [json.loads(json.dumps(pr)) for pr in self.prs.values() if not pr["merged"]]
        if match := re.fullmatch(r"repos/a/b/issues/(\d+)/(events|comments)", endpoint):
            return list(self.events[int(match[1])]) if match[2] == "events" else []
        if endpoint == "repos/a/b/rules/branches/develop":
            return RULES
        if endpoint == "repos/a/b/actions/runs":
            return [{"id": 77, "path": ".github/workflows/post-commit.yml"}]
        if endpoint == "repos/a/b/actions/runs/77/jobs":
            return self.jobs
        if re.fullmatch(r"repos/a/b/(commits/\w+/statuses|pulls/\d+/reviews)", endpoint):
            return []
        raise AssertionError("unexpected listing: " + endpoint)

    def request(self, method, endpoint, payload=None, **kwargs):
        if match := re.fullmatch(r"repos/a/b/collaborators/([\w-]+)/permission", endpoint):
            return {"permission": {ADMIN: "admin", WRITER: "write"}[match[1]]}
        if match := re.fullmatch(r"repos/a/b/git/ref/heads/(main|develop)", endpoint):
            return {"object": {"sha": match[1][0]}}
        if method == "POST" and re.fullmatch(r"repos/a/b/issues/\d+/comments", endpoint):
            return {}
        if method == "POST" and re.fullmatch(r"repos/a/b/statuses/\w+", endpoint):
            self.statuses.append((payload["context"], payload["state"], payload["description"]))
            return payload | {"created_at": "2026-01-01T00:00:00Z", "creator": {"login": "kodflow-ci[bot]"}}
        match = re.fullmatch(r"repos/a/b/pulls/(\d+)(/merge)?", endpoint)
        if match and method == "GET" and not match[2]:
            return json.loads(json.dumps(self.prs[int(match[1])]))
        if match and method == "PUT" and match[2]:
            self.prs[int(match[1])]["merged"] = True
            self.merged.append(int(match[1]))
            return {"merged": True}
        raise AssertionError(f"unexpected request: {method} {endpoint}")


class Case:
    """One run. before/after: develop's volume; promotion: the promotion's."""

    def __init__(self, api, *, before=SMALL, after=SMALL, promotion=SMALL, conflict=False, managed="pinned",
                 checks=CI, review=REVIEWED, before_land=lambda: None):
        self.api, self.before, self.after, self.promotion = api, before, after, promotion
        self.conflict, self.managed, self.checks, self.review = conflict, managed, checks, review
        self.before_land, self.candidate = before_land, None

    def contents(self, api, repo, path, ref):
        if path == ".github/flow-policy.json":
            return json.dumps(GUARDED).encode(), "policy-blob"
        return b"", self.managed

    def checkout(self, directory, repo, number, token, timeout):
        self.candidate = self.api.prs[number]["head"]["sha"]

    def repository(self, directory):
        def simulate(main, develop, head, providers):
            if self.conflict:
                raise MergeConflict("conflict")
            return Snapshot(main, develop, head, "tree", {name: self.before for name in providers},
                            {name: self.after for name in providers})
        return SimpleNamespace(
            commit=lambda ref: {"main": "m", "develop": "d", "candidate": self.candidate}[ref],
            is_ancestor=lambda older, newer: True, simulate=simulate,
            metrics=lambda base, head, patterns: self.promotion,
            git=lambda *args: SimpleNamespace(
                stdout=b"mb\n" if args[0] == "merge-base" else b"" if self.managed == "pinned" else b"a.go\0"))

    def run(self):
        controller = self.controller = Controller(self.api, "a/b", apply=True)
        land = controller.land
        def landing(*args):
            self.before_land()
            return land(*args)
        with patch("flow_controller.contents", side_effect=self.contents), \
                patch("flow_controller.checkout_objects", side_effect=self.checkout), \
                patch("flow_controller.Repository", side_effect=self.repository), \
                patch("flow_controller.validation_receipt", side_effect=lambda *args: (dict(self.checks), "")), \
                patch("flow_controller.unresolved_threads", return_value={"coderabbit": [], "qodo": []}), \
                patch("flow_controller.evidence", side_effect=lambda *args, **kwargs: self.review), \
                patch.object(controller, "writer_locked", return_value=True), \
                patch.object(controller, "keep_develop", return_value=True), \
                patch.object(controller, "land", side_effect=landing):
            return {result["pr"]: result for result in controller.run()}


def labelled(base, actor=ADMIN):
    api = LabelAPI().open(1, base).label(1, "flow:merge", WRITER)
    return api.label(1, "flow:volume", actor) if actor else api


# Above the hard limit, on either target.
OVER = {"develop": {"after": HARD}, "main": {"promotion": HARD}}


class AuthorizationTests(unittest.TestCase):
    def test_administrator_lifts_the_hard_limit_on_both_targets(self):
        for base, volume in OVER.items():
            with self.subTest(base):
                api = labelled(base)
                case = Case(api, **volume)
                result = case.run()[1]
                self.assertEqual((result["merged"], result["reason"]), (True, VOLUME_EXCEPTION))
                self.assertEqual(result["violations"], ("coderabbit.files",))
                self.assertEqual(case.controller.authorizations[1], {"flow:volume"})
                self.assertIn(("success", VOLUME_EXCEPTION), [status[1:] for status in api.statuses])

    def test_writer_or_absent_label_has_no_effect(self):
        for base, volume in OVER.items():
            for actor in (WRITER, None):
                with self.subTest(base=base, actor=actor):
                    api = labelled(base, actor)
                    case = Case(api, **volume)
                    self.assertEqual(case.run()[1]["reason"], "hard-limit")
                    self.assertEqual((api.merged, case.controller.authorizations[1]), ([], set()))

    def test_removed_label_has_no_effect(self):
        for base, volume in OVER.items():
            with self.subTest(base):
                api = labelled(base).unlabel(1, "flow:volume")
                self.assertEqual(Case(api, **volume).run()[1]["reason"], "hard-limit")

    def test_label_applied_again_by_a_writer_loses_the_administrator(self):
        for base, volume in OVER.items():
            with self.subTest(base):
                api = labelled(base).unlabel(1, "flow:volume", WRITER).label(1, "flow:volume", WRITER)
                self.assertEqual(Case(api, **volume).run()[1]["reason"], "hard-limit")

    def test_removed_between_evaluation_and_merge_stops_the_merge(self):
        for base, volume in OVER.items():
            with self.subTest(base):
                api = labelled(base)
                result = Case(api, **volume, before_land=lambda api=api: api.unlabel(1, "flow:volume")).run()[1]
                self.assertEqual((api.merged, result["allowed"], result["reason"]), ([], False, "base-or-head-changed"))
                self.assertEqual(api.statuses[-1][1], "pending")

    def test_handed_to_a_writer_between_evaluation_and_merge_stops_the_merge(self):
        for base, volume in OVER.items():
            with self.subTest(base):
                api = labelled(base)
                swap = lambda api=api: api.unlabel(1, "flow:volume").label(1, "flow:volume", WRITER)
                self.assertFalse(Case(api, **volume, before_land=swap).run()[1]["merged"])
                self.assertEqual(api.merged, [])

    def test_unused_when_the_volume_fits(self):
        for base, reason in (("develop", "within-budget"), ("main", "qualified")):
            with self.subTest(base):
                api = labelled(base)
                # Removing a label nothing relied on does not stop the merge.
                case = Case(api, before_land=lambda api=api: api.unlabel(1, "flow:volume"))
                result = case.run()[1]
                self.assertEqual((result["merged"], result["reason"], result["violations"]), (True, reason, ()))
                self.assertEqual(case.controller.authorizations[1], set())

    def test_unused_when_the_ordinary_rules_already_admit_the_excess(self):
        # Same volume above soft, then a shrinking develop above hard.
        for before, after, reason in ((SOFT, SOFT, "within-budget"), (Volume(130, 10, 10, 10), HARD, "recovering")):
            with self.subTest(reason):
                case = Case(labelled("develop"), before=before, after=after)
                self.assertEqual(case.run()[1]["reason"], reason)
                self.assertEqual(case.controller.authorizations[1], set())


class NothingElseTests(unittest.TestCase):
    """Every other refusal holds with the exception in force."""

    def refused(self, api, reason, **options):
        result = Case(api, **options).run()[1]
        self.assertEqual((api.merged, result["allowed"], result["reason"]), ([], False, reason))

    def test_open_promotion_still_freezes(self):
        self.refused(labelled("develop").open(2, "main"), "promotion-frozen", after=HARD)

    def test_promotion_opened_after_the_evaluation_still_freezes(self):
        api = labelled("develop")
        self.refused(api, "base-or-head-changed", after=HARD, before_land=lambda: api.open(2, "main"))

    def test_correction_lifts_the_freeze_and_volume_the_ceiling(self):
        api = labelled("develop").label(1, "flow:correction", WRITER).open(2, "main")
        case = Case(api, after=HARD)
        self.assertEqual(case.run()[1]["reason"], VOLUME_EXCEPTION)
        self.assertEqual(api.merged, [1])
        self.assertEqual(case.controller.authorizations[1], {"flow:volume", "flow:correction"})

    def test_correction_alone_covers_the_reserve_without_the_exception(self):
        case = Case(labelled("develop").label(1, "flow:correction", WRITER), after=SOFT)
        self.assertEqual(case.run()[1]["reason"], "within-budget")
        self.assertEqual(case.controller.authorizations[1], {"flow:correction"})

    def test_conflict_still_blocks(self):
        self.refused(labelled("develop"), "merge-conflict", after=HARD, conflict=True)
        api = labelled("main")
        api.prs[1]["mergeable"] = False
        self.refused(api, "draft-conflicting-or-mergeability-pending", promotion=HARD)

    def test_draft_still_blocks(self):
        for base, volume in OVER.items():
            api = labelled(base)
            api.prs[1]["draft"] = True
            self.refused(api, "draft-conflicting-or-mergeability-pending", **volume)

    def test_managed_file_is_still_refused(self):
        for base, volume in OVER.items():
            self.refused(labelled(base), "managed-policy-file-changed", managed="edited", **volume)

    def test_red_ci_still_blocks(self):
        api = labelled("develop")
        api.jobs = [dict(GREEN[0], conclusion="failure")]
        self.refused(api, "required-checks-failed", after=HARD)
        self.refused(labelled("main"), "validation-incomplete", promotion=HARD,
                     checks=CI | {"ci-heavy": "failure"})

    def test_missing_or_stale_review_still_blocks(self):
        self.refused(labelled("main"), "review-incomplete", promotion=HARD, review=Review("d", "m", False, False, 0))
        self.refused(labelled("main"), "stale-review", promotion=HARD, review=Review("old", "m", True, True, 0))

    def test_nothing_merges_without_flow_merge(self):
        for base, volume in OVER.items():
            api = LabelAPI().open(1, base).label(1, "flow:volume", ADMIN)
            result = Case(api, **volume).run()[1]
            self.assertEqual((api.merged, result["reason"], result["merged"]), ([], VOLUME_EXCEPTION, False))

    def test_the_exception_does_not_reach_the_promotion(self):
        api = labelled("develop")
        self.assertTrue(Case(api, after=HARD).run()[1]["merged"])
        api.open(2, "main").label(2, "flow:merge", WRITER)
        self.assertEqual(Case(api, promotion=HARD).run()[2]["reason"], "hard-limit")
        self.assertEqual(api.merged, [1])
        api.label(2, "flow:volume", ADMIN)
        self.assertEqual(Case(api, promotion=HARD).run()[2]["reason"], VOLUME_EXCEPTION)
        self.assertEqual(api.merged, [1, 2])


class CoreTests(unittest.TestCase):
    caps = {name: Limits(Volume(8, 80, 800, 400), Volume(10, 100, 1000, 500)) for name in ("one", "two")}

    def admit(self, before, after, authorized=True, **options):
        return admit_integration({"one": before, "two": SMALL}, {"one": after, "two": SMALL}, self.caps,
                                 **{"promotion_open": False, "correction_authorized": False,
                                    "volume_authorized": authorized} | options)

    def test_every_volume_refusal_is_lifted_and_names_its_measures(self):
        for reason, before, after, measures in (
                ("soft-limit", SMALL, Volume(9, 10, 10, 10), ("one.files",)),
                ("hard-limit", SMALL, Volume(9, 101, 10, 10), ("one.files", "one.lines")),
                ("hard-limit-recovery-must-not-grow", Volume(11, 10, 10, 10), Volume(12, 10, 10, 10), ("one.files",)),
                # Back under every ceiling, yet refused for one more line.
                ("hard-limit-recovery-must-not-grow", Volume(11, 10, 10, 10), Volume(2, 11, 10, 10), ("one.files",))):
            with self.subTest(reason=reason, after=after):
                self.assertEqual(self.admit(before, after, False).reason, reason)
                self.assertEqual(self.admit(before, after), Verdict(True, VOLUME_EXCEPTION, measures))

    def test_other_integration_refusals_come_first(self):
        for options, reason in (({"governance_passed": False}, "governance-failed"),
                                ({"conflicts": True}, "merge-conflict"),
                                ({"promotion_open": True}, "promotion-frozen")):
            self.assertEqual(self.admit(SMALL, HARD, **options), Verdict(False, reason))

    def test_every_promotion_refusal_after_the_volume_still_decides(self):
        good = Review("h", "b", True, True, 0)
        arguments = dict(head="h", base="b", source_repository="a/b", repository="a/b", source_branch="develop",
                         volumes={"one": HARD, "two": SMALL}, limits=self.caps, reviews={"one": good, "two": good},
                         checks={"unit": "success"}, required_checks=("unit",), volume_authorized=True)
        self.assertEqual(admit_promotion(**arguments), Verdict(True, VOLUME_EXCEPTION, ("one.files",)))
        for change, reason in (({"volume_authorized": False}, "hard-limit"),
                               ({"source_branch": "topic"}, "invalid-promotion-source"),
                               ({"conflicts": True}, "candidate-not-ready"),
                               ({"draft": True}, "candidate-not-ready"),
                               ({"reviews": {}}, "missing-review-evidence"),
                               ({"checks": {"unit": "failure"}}, "validation-incomplete"),
                               ({"reviews": {"one": good, "two": Review("x", "b", True, True, 0)}}, "stale-review"),
                               ({"reviews": {"one": good, "two": Review("h", "b", True, True, 1)}}, "review-incomplete")):
            with self.subTest(reason=reason):
                verdict = admit_promotion(**arguments | change)
                self.assertEqual((verdict.allowed, verdict.reason), (False, reason))


if __name__ == "__main__":
    unittest.main()
