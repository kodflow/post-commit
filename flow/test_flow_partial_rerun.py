"""A partial re-run raises run_attempt without running flow-candidate again."""

import io
import json
import re
import unittest
import zipfile

from flow_controller import review_gate, validation_receipt
from test_flow_policy import example_policy

POLICY = example_policy() | {"qualification_workflow": ".github/workflows/ci.yml"}
PR = {"number": 1, "base": {"sha": "b"}, "head": {"sha": "h"}, "merge_commit_sha": "m"}
GREEN = {name: "success" for name in ("ci-lint", "ci-unit", "ci-heavy")}


class RerunAPI:
    def __init__(self, attempt, artifacts, status="completed", jobs=GREEN):
        self.run = {"id": 9, "path": ".github/workflows/ci.yml", "status": status, "run_attempt": attempt}
        self.artifacts, self.jobs, self.receipts, self.downloaded = [], jobs, {}, []
        for number, (name, options) in enumerate(artifacts, 1):
            written = int(name.rsplit("-", 1)[1]) if re.fullmatch(r"flow-candidate-\d+", name) else 1
            self.receipts[number] = {"version": 1, "pr": 1, "head": "h", "base": "b", "merge": "m",
                                     "run_id": 9, "attempt": written} | options.get("receipt", {})
            self.artifacts.append({"id": number, "name": name, "expired": options.get("expired", False),
                                   "size_in_bytes": 500})

    def pages(self, endpoint, field=None, parameters=None):
        if endpoint == "repos/a/b/actions/runs":
            return [self.run]
        if endpoint == "repos/a/b/actions/runs/9/artifacts":
            return self.artifacts
        if endpoint == f"repos/a/b/actions/runs/9/attempts/{self.run['run_attempt']}/jobs":
            return [{"name": name, "status": "completed" if conclusion else "in_progress", "conclusion": conclusion}
                    for name, conclusion in self.jobs.items()]
        raise AssertionError("unexpected listing: " + endpoint)

    def request(self, method, endpoint, payload=None, **kwargs):
        number = int(re.fullmatch(r"repos/a/b/actions/artifacts/(\d+)/zip", endpoint)[1])
        self.downloaded.append(self.artifacts[number - 1]["name"])
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("flow-candidate.json", json.dumps(self.receipts[number]))
        return stream.getvalue()


class PartialRerunTests(unittest.TestCase):
    def read(self, attempt, *artifacts, policy=POLICY, **options):
        api = RerunAPI(attempt, artifacts, **options)
        return validation_receipt(api, "a/b", PR, policy), api.downloaded

    def test_receipt_of_an_earlier_attempt_is_accepted(self):
        for attempt in (2, 3, 12):
            self.assertEqual(self.read(attempt, ("flow-candidate-1", {})), ((GREEN, ""), ["flow-candidate-1"]))

    def test_the_highest_attempt_is_read_as_a_number(self):
        names = [(f"flow-candidate-{n}", {}) for n in (2, 10, 9)]
        self.assertEqual(self.read(11, *names), ((GREEN, ""), ["flow-candidate-10"]))

    def test_an_expired_receipt_is_not_read(self):
        self.assertEqual(self.read(2, ("flow-candidate-1", {"expired": True})), (({}, "candidate-receipt-missing"), []))

    def test_a_receipt_above_the_current_attempt_is_ignored(self):
        self.assertEqual(self.read(2, ("flow-candidate-3", {})), (({}, "candidate-receipt-missing"), []))
        self.assertEqual(self.read(2, ("flow-candidate-1", {}), ("flow-candidate-3", {}))[1], ["flow-candidate-1"])

    def test_a_name_that_is_not_a_positive_integer_is_ignored(self):
        for suffix in ("0", "-1", "01", "1.0", "1x", "x", "", "１", "1\n"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.read(2, ("flow-candidate-" + suffix, {})),
                                 (({}, "candidate-receipt-missing"), []))
        self.assertEqual(self.read(2, ("old-flow-candidate-1", {}))[0], ({}, "candidate-receipt-missing"))

    def test_two_receipts_of_the_same_attempt_are_refused(self):
        twice = (("flow-candidate-2", {}), ("flow-candidate-2", {}), ("flow-candidate-1", {}))
        self.assertEqual(self.read(2, *twice), (({}, "candidate-receipt-missing"), []))

    def test_every_field_of_the_receipt_is_still_compared(self):
        # attempt 2 in flow-candidate-1: the receipt contradicts its own name.
        for field, value in (("attempt", 2), ("merge", "old"), ("base", "old"), ("head", "old"),
                             ("pr", 2), ("run_id", 8)):
            with self.subTest(field=field):
                self.assertEqual(self.read(2, ("flow-candidate-1", {"receipt": {field: value}}))[0],
                                 ({}, "stale-validation"))

    def test_jobs_are_those_of_the_current_attempt(self):
        # RerunAPI refuses the job list of any other attempt.
        (checks, error), _ = self.read(2, ("flow-candidate-1", {}), jobs=GREEN | {"ci-heavy": "failure"})
        self.assertEqual((checks["ci-heavy"], error), ("failure", ""))
        self.assertEqual(review_gate(POLICY, checks, error), (False, "validation-incomplete"))

    def test_a_run_still_going_never_merges(self):
        early = POLICY | {"review_after_checks": ["ci-lint", "ci-unit"]}
        for policy in (POLICY, early):
            for jobs in (GREEN, GREEN | {"ci-heavy": None}):
                (checks, error), _ = self.read(2, ("flow-candidate-1", {}), policy=policy,
                                               status="in_progress", jobs=jobs)
                self.assertEqual(error, "validation-running")
                self.assertEqual(review_gate(policy, checks, error)[1], "validation-running")


if __name__ == "__main__":
    unittest.main()
