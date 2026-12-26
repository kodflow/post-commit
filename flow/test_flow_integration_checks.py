"""integration_checks: a policy may require more checks on develop.

Runs come from project_fixture: real Git objects, contents(), labels, simulation
and fresh(). The rule the controller reads on develop is the one rulesets()
writes, so a check missing from it cannot go unnoticed.
"""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from flow_api import APIError
from flow_cli import main as flow_cli
from flow_guarantee import guarantee
from flow_policy import rulesets, validate_policy
from flow_rollout import protect
from project_fixture import MANAGED, POLICY_PATH, Project, ProjectAPI, play
from test_flow_admission import GREEN
from test_flow_guarantee import FakeRepo
from test_flow_policy import example_policy

LINT = {"integration_checks": {"[lint]": 15368}}
ADVISORY = ".github/workflows/advisory.yml"


def required(rule):
    """The (context, source) pairs a ruleset requires, in order."""
    checks = next(r for r in rule["rules"] if r["type"] == "required_status_checks")
    return [(c["context"], c["integration_id"]) for c in checks["parameters"]["required_status_checks"]]


class PolicyKeyTests(unittest.TestCase):
    def refuse(self, value, message):
        with self.assertRaisesRegex(ValueError, message, msg=repr(value)):
            validate_policy(example_policy() | {"integration_checks": value})

    def test_the_key_is_optional(self):
        for options in ({}, LINT, {"integration_checks": {"[lint]": 15368, "build / linux": 15368}}):
            policy = example_policy() | options
            self.assertEqual(validate_policy(policy), policy)

    def test_only_a_nonempty_object_is_accepted(self):
        for value in (None, {}, [], ["[lint]"], "[lint]", 15368, True):
            self.refuse(value, "integration_checks must be a nonempty object.*remove the key")

    def test_a_name_is_what_github_shows(self):
        for name in ("", " ", " [lint]", "[lint] ", "[lint]\n", "\t[lint]"):
            self.refuse({name: 15368}, "integration_checks: .*space")

    def test_the_controller_own_contexts_are_reserved(self):
        for name in ("post-commit", "flow-admission", "flow-promotion"):
            self.refuse({"[lint]": 15368, name: 15368}, f"integration_checks: {name} is already .*remove it")

    def test_a_name_nothing_reports_on_develop_is_refused(self):
        # Every pull request would wait for ever, the one removing the key included.
        for name in ("ci-lint", "ci-unit", "ci-heavy"):
            self.refuse({"[lint]": 15368, name: 15368}, f"integration_checks: {name} is a promotion check.*name the job")
        for name in ("[${{ matrix.lane }}]", "${{ matrix.lane }}"):
            self.refuse({name: 15368}, "integration_checks: .*raw name of a matrix.*GitHub shows")

    def test_a_source_is_a_positive_integer(self):
        for value in (0, -1, "15368", 15368.0, True, None, [15368]):
            self.refuse({"[lint]": value}, r"integration_checks\.\[lint\] must be a positive integer")

    def test_a_source_the_controller_cannot_read_is_refused(self):
        # Its own App included: it posts flow-admission and nothing else on develop.
        for app in (1, 42, example_policy()["gate_app_id"]):
            self.refuse({"[lint]": app}, r"integration_checks\.\[lint\]: .*15368")


class RuleTests(unittest.TestCase):
    OWN = [("post-commit", 15368), ("flow-admission", 100)]

    def test_absent_the_rule_is_the_one_of_before(self):
        self.assertEqual(required(rulesets(example_policy())[0]), self.OWN)

    def test_declared_checks_follow_the_two_contexts_in_a_stable_order(self):
        for names in (("[lint]", "[audit]", "build"), ("build", "[audit]", "[lint]")):
            policy = example_policy() | {"integration_checks": dict.fromkeys(names, 15368)}
            self.assertEqual(required(rulesets(policy)[0]),
                             self.OWN + [("[audit]", 15368), ("[lint]", 15368), ("build", 15368)])

    def test_nothing_else_moves(self):
        before, after = rulesets(example_policy()), rulesets(example_policy() | LINT)
        self.assertEqual(json.dumps(after[1:]), json.dumps(before[1:]))
        checks = next(r for r in after[0]["rules"] if r["type"] == "required_status_checks")
        self.assertEqual(checks["parameters"]["required_status_checks"].pop(),
                         {"context": "[lint]", "integration_id": 15368})
        self.assertEqual(json.dumps(after[0]), json.dumps(before[0]))


class API(ProjectAPI):
    """develop carries the rule of the project's policy; runs maps a workflow run
    (id, path) to its jobs, every attempt included. As GitHub does, a listing
    returns the last attempt unless filter=all asks for them all."""

    def __init__(self, project):
        super().__init__(project)
        self.runs, self.job_queries = {(1, ".github/workflows/post-commit.yml"): GREEN}, []

    @staticmethod
    def attempt(jobs):
        return max((job.get("run_attempt", 1) for job in jobs), default=1)

    def pages(self, endpoint, field=None, parameters=None):
        if endpoint == "repos/a/b/rules/branches/develop":
            return rulesets(self.project.policy)[0]["rules"]
        if endpoint == "repos/a/b/actions/runs":
            return [{"id": number, "path": path, "run_attempt": self.attempt(jobs)}
                    for (number, path), jobs in self.runs.items()]
        for (number, _), jobs in self.runs.items():
            if endpoint == f"repos/a/b/actions/runs/{number}/jobs":
                self.job_queries.append(parameters)
                return [{"run_id": number, "run_attempt": 1} | job for job in jobs
                        if parameters == {"filter": "all"} or job.get("run_attempt", 1) == self.attempt(jobs)]
        return super().pages(endpoint, field, parameters)


def lint(number, conclusion, status="completed", attempt=1):
    return {"id": number, "name": "[lint]", "status": status, "conclusion": conclusion, "run_attempt": attempt}


class ControllerTests(unittest.TestCase):
    def lot(self, *runs, **options):
        project = Project(self, **{"promotion_review": False} | options)
        project.commit("lot", {"feature": "a\n"}, "develop")
        api = API(project).propose(1, "lot")
        for number, jobs in enumerate(runs, 2):
            api.runs[(number, ADVISORY)] = jobs
        return api

    def verdict(self, *runs, **options):
        api = self.lot(*runs, **options)
        result = play(api)[0][1]
        self.assertEqual(result["merged"], api.merged == [1])
        return result["reason"], result["merged"]

    MERGED = ("no-volume-ceiling", True)
    FAILED, PENDING, UNREADABLE = (("required-checks-" + word, False) for word in ("failed", "pending", "unreadable"))

    def test_the_declared_check_decides(self):
        for expected, jobs in (
                (self.MERGED, [lint(5, "success")]),
                (self.FAILED, [lint(5, "failure")]),
                (self.FAILED, [lint(5, "cancelled")]),
                (self.FAILED, [lint(5, "timed_out")]),
                (self.PENDING, []),
                (self.PENDING, [lint(5, None, "in_progress")]),
                (self.PENDING, [lint(5, None, "queued")]),
                # Another attempt: the latest job decides, in both directions.
                (self.MERGED, [lint(5, "failure"), lint(6, "success", attempt=2)]),
                (self.FAILED, [lint(5, "success"), lint(6, "failure", attempt=2)]),
                (self.PENDING, [lint(5, "failure"), lint(6, None, "in_progress", attempt=2)])):
            with self.subTest(jobs=jobs):
                self.assertEqual(self.verdict(jobs, **LINT), expected)

    def test_a_skipped_job_proves_nothing(self):
        # A title edit or a draft starts a run whose jobs are all skipped. It is
        # the latest one, and must neither hide a red nor stand for a green.
        skipped = [lint(9, "skipped")]
        for expected, first in ((self.PENDING, []), (self.FAILED, [lint(5, "failure")]),
                                (self.MERGED, [lint(5, "success")]),
                                (self.PENDING, [lint(5, None, "in_progress")])):
            with self.subTest(first=first):
                self.assertEqual(self.verdict(first, skipped, **LINT), expected)

    def test_a_red_survives_a_new_attempt_that_skips_the_job(self):
        # GitHub lists the last attempt only, where the red is no longer.
        rerun = [lint(20, "failure"), lint(30, "skipped", attempt=2)]
        self.assertEqual(self.verdict([lint(10, "success")], rerun, **LINT), self.FAILED)
        self.assertEqual(self.verdict(rerun, **LINT), self.FAILED)

    def test_a_green_copied_by_a_partial_rerun_does_not_hide_a_later_red(self):
        # Re-running the failed jobs copies the others: new id, old started_at.
        created, before, after = ("2026-12-26T08:50:23Z", "2026-12-26T07:59:43Z", "2026-12-26T08:51:05Z")
        for expected, started in ((self.FAILED, before), (self.MERGED, after), (self.MERGED, created),
                                  (self.MERGED, None)):
            again = lint(30, "success", attempt=2) | {"created_at": created, "started_at": started}
            with self.subTest(started=started):
                self.assertEqual(self.verdict([lint(10, "success"), again], [lint(20, "failure")], **LINT), expected)
        # A job without a start is read, and waited for.
        waiting = lint(30, None, "queued", attempt=2) | {"created_at": created, "started_at": None}
        self.assertEqual(self.verdict([lint(10, "success"), waiting], **LINT), self.PENDING)

    def test_other_names_only_read_the_last_attempt(self):
        def post_commit(number, conclusion, attempt):
            return dict(GREEN[0], id=number, conclusion=conclusion, run_attempt=attempt)
        for expected, jobs in (
                (self.MERGED, [post_commit(1, "failure", 1), post_commit(2, "success", 2)]),
                # The new attempt does not list it yet: the old green is not read.
                (self.PENDING, [post_commit(1, "success", 1), dict(GREEN[0], id=2, name="other", run_attempt=2)])):
            for options in ({}, LINT):
                with self.subTest(expected=expected, **options):
                    api = self.lot([lint(5, "success")], **options)
                    api.runs[(1, ".github/workflows/post-commit.yml")] = jobs
                    result = play(api)[0][1]
                    self.assertEqual((result["reason"], result["merged"]), expected)

    def test_every_attempt_is_only_asked_for_with_the_key(self):
        for options, query in (({}, None), (LINT, {"filter": "all"})):
            api = self.lot([lint(5, "success")], **options)
            play(api)
            self.assertEqual(api.job_queries, [query, query])

    def test_two_jobs_of_that_name_in_one_attempt_are_unreadable(self):
        for one, other in (("failure", "success"), ("success", "failure"), ("success", "success")):
            jobs = [lint(5, one), lint(6, other)]
            with self.subTest(one=one, other=other):
                self.assertEqual(self.verdict(jobs, **LINT), self.UNREADABLE)
                self.assertEqual(self.verdict(jobs), self.MERGED)
        # Skipped jobs prove nothing, so they do not compete either.
        self.assertEqual(self.verdict([lint(5, "success"), lint(6, "skipped")], **LINT), self.MERGED)
        # post-commit keeps today's reading: the latest job decides.
        api = self.lot([lint(5, "success")], **LINT)
        api.runs[(1, ".github/workflows/post-commit.yml")] = [dict(GREEN[0], conclusion="failure"), dict(GREEN[0], id=2)]
        self.assertEqual(play(api)[0][1]["reason"], self.MERGED[0])

    def test_two_runs_of_one_workflow_are_not_two_jobs(self):
        self.assertEqual(self.verdict([lint(5, "failure")], [lint(6, "success")], **LINT), self.MERGED)
        self.assertEqual(self.verdict([lint(5, "success")], [lint(6, "failure")], **LINT), self.FAILED)

    def test_two_workflows_reporting_it_are_unreadable(self):
        api = self.lot([lint(5, "success")], **LINT)
        api.runs[(8, ".github/workflows/added.yml")] = [lint(6, "success")]
        self.assertEqual(play(api)[0][1]["reason"], self.UNREADABLE[0])

    def test_the_qualification_workflow_cannot_report_it(self):
        api = self.lot(**LINT)
        api.runs[(8, MANAGED)] = [lint(6, "success")]
        self.assertEqual(play(api)[0][1]["reason"], self.PENDING[0])

    def test_without_the_key_the_same_red_is_merged(self):
        for conclusion in ("failure", "skipped", "success"):
            self.assertEqual(self.verdict([lint(5, conclusion)]), self.MERGED)

    def test_post_commit_skipped_still_passes_with_or_without_the_key(self):
        for options in ({}, LINT):
            api = self.lot([lint(5, "success")], **options)
            api.runs[(1, ".github/workflows/post-commit.yml")] = [dict(GREEN[0], conclusion="skipped")]
            self.assertEqual(play(api)[0][1]["reason"], self.MERGED[0])

    def test_a_promotion_does_not_read_it(self):
        for jobs in ([lint(5, "failure")], [], [lint(5, "success")]):
            api = API(Project(self, promotion_review=False, **LINT)).propose(1, "develop", "main")
            api.runs[(2, ADVISORY)] = jobs
            self.assertEqual((play(api)[0][1]["reason"], api.merged), ("qualified-by-ci", [1]))
            self.assertNotIn("LIST repos/a/b/rules/branches/develop", api.calls)


class GuaranteeTests(unittest.TestCase):
    """The daily run follows main's policy, in both directions."""

    def test_the_rule_follows_the_key_there_and_back(self):
        repo = FakeRepo()
        guarantee(repo, "a/b", apply=True)
        installed = json.loads(repo.files["main"][POLICY_PATH])
        def develop():
            return next(required(r) for r in repo.rules.values() if r["name"] == "flow-develop")
        for policy, expected in ((installed | LINT, [*RuleTests.OWN, ("[lint]", 15368)]), (installed, RuleTests.OWN)):
            repo.files["main"][POLICY_PATH] = json.dumps(policy)
            self.assertEqual(guarantee(repo, "a/b")["drift"], ["ruleset-altered:flow-develop"])
            self.assertEqual(guarantee(repo, "a/b", apply=True)["state"], "repaired")
            self.assertEqual(develop(), expected)
            self.assertEqual(guarantee(repo, "a/b")["state"], "conform")


class Organization:
    """An organization whose flow-develop already covers a neighbour."""

    def __init__(self, status=None):
        self.status, self.mutations = status, []
        self.shared = rulesets(example_policy(), ["neighbour"])[0]

    def pages(self, endpoint, field=None, parameters=None):
        if endpoint.endswith("/labels"):
            return [{"name": name} for name in ("flow:merge", "flow:correction", "flow:policy", "flow:volume")]
        if endpoint == "orgs/a/rulesets":
            if self.status:
                raise APIError(endpoint, self.status)
            return [{"id": 1, "name": "flow-develop", "source_type": "Organization"}]
        if endpoint == "repos/a/b/rulesets":
            return []
        raise AssertionError(endpoint)

    def request(self, method, endpoint, payload=None):
        if method != "GET":
            self.mutations.append((method, endpoint, payload))
            return {}
        return {"repos/a/b": {"owner": {"type": "Organization"}}, "orgs/a/rulesets/1": self.shared}[endpoint]


class OrganizationTests(unittest.TestCase):
    def test_a_shared_rule_never_carries_one_repository_key(self):
        for apply in (False, True):
            api = Organization()
            with self.assertRaisesRegex(ValueError, "integration_checks.*organization.*remove the key"):
                protect(api, "a/b", example_policy() | LINT, apply=apply)
            self.assertEqual(api.mutations, [])

    def test_without_the_key_the_shared_rule_is_reconciled_as_before(self):
        api = Organization()
        self.assertEqual(protect(api, "a/b", example_policy(), apply=True)["scope"], "organization")
        self.assertEqual(api.mutations[0][2]["conditions"]["repository_name"]["include"], ["b", "neighbour"])

    def test_repository_rules_of_an_organization_concern_it_alone(self):
        for status in (403, 404):
            api = Organization(status)
            self.assertEqual(protect(api, "a/b", example_policy() | LINT, apply=True)["scope"], "repository")
            self.assertEqual({endpoint for _, endpoint, _ in api.mutations}, {"repos/a/b/rulesets"})
            self.assertIn(("[lint]", 15368), required(api.mutations[0][2]))

    def test_the_offline_command_refuses_it_too(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            path.write_text(json.dumps(example_policy() | LINT))
            for extra, code in (([], 0), (["--organization-repositories", "b"], 2)):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(flow_cli(["rulesets", "--policy", str(path), *extra]), code)


if __name__ == "__main__":
    unittest.main()
