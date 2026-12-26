"""integration_checks: a policy may require more checks on develop.

Runs come from project_fixture: real Git objects, contents(), labels, simulation
and fresh(). The rule the controller reads on develop is the one rulesets()
writes, so a check missing from it cannot go unnoticed.
"""

import unittest

from flow_policy import rulesets
from project_fixture import MANAGED, Project, ProjectAPI, play
from test_flow_admission import GREEN
from test_flow_integration_policy import LINT

ADVISORY = ".github/workflows/advisory.yml"


class API(ProjectAPI):
    """develop carries the rule of the project's policy; runs maps a workflow run
    (id, path) to its jobs, every attempt included. As GitHub does, a listing
    returns the last attempt unless filter=all asks for them all."""

    def __init__(self, project):
        super().__init__(project)
        self.runs, self.job_queries = {(1, ".github/workflows/post-commit.yml"): GREEN}, []
        # The attempt a run said it was at, when a re-run comes between two readings.
        self.stated = {}

    @staticmethod
    def attempt(jobs):
        return max((job.get("run_attempt", 1) for job in jobs), default=1)

    def pages(self, endpoint, field=None, parameters=None):
        if endpoint == "repos/a/b/rules/branches/develop":
            return rulesets(self.project.policy)[0]["rules"]
        if endpoint == "repos/a/b/actions/runs":
            return [{"id": number, "path": path, "run_attempt": self.stated.get(number, self.attempt(jobs))}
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

    def rerun_between_readings(self, stated, *conclusions):
        api = self.lot([lint(5, "success")], **LINT)
        api.runs[(1, ".github/workflows/post-commit.yml")] = [
            dict(GREEN[0], id=number, conclusion=conclusion, run_attempt=number)
            for number, conclusion in enumerate(conclusions, 1)]
        api.stated[1] = stated
        result = play(api)[0][1]
        return result["reason"], result["merged"]

    def test_a_rerun_between_the_two_readings_lifts_the_old_red(self):
        self.assertEqual(self.rerun_between_readings(1, "failure", "success"), self.MERGED)

    def test_a_rerun_between_the_two_readings_outdates_the_old_green(self):
        self.assertEqual(self.rerun_between_readings(1, "success", "failure"), self.FAILED)

    def test_an_attempt_that_lists_no_job_yet_is_waited_for(self):
        self.assertEqual(self.rerun_between_readings(2, "success"), self.PENDING)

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


if __name__ == "__main__":
    unittest.main()
