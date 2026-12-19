"""A refused merge says why: GitHub's message reaches the result and the status."""

import subprocess
import unittest
from unittest.mock import patch

from flow_api import APIError, GitHub
from test_flow_admission import feature
from test_flow_admission_run import FleetAPI, RunHarness

BODY = (b'{"message":"Base branch was modified. Review and try the merge again.",'
        b'"documentation_url":"https://docs.github.com/rest/pulls/pulls#merge-a-pull-request","status":"405"}')


class TransportTests(unittest.TestCase):
    def test_error_keeps_github_message_and_body(self):
        failed = subprocess.CompletedProcess([], 1, stdout=BODY, stderr=b"gh: Base branch was modified. (HTTP 405)\n")
        with patch("flow_api.subprocess.run", return_value=failed):
            with self.assertRaises(APIError) as caught:
                GitHub().request("PUT", "repos/a/b/pulls/1/merge", {"sha": "h1"})
        self.assertEqual(caught.exception.status, 405)
        self.assertEqual(caught.exception.message, "Base branch was modified. Review and try the merge again.")
        self.assertEqual(caught.exception.body, BODY.decode())

    def test_body_is_bounded_and_callers_keep_working(self):
        failed = subprocess.CompletedProcess([], 1, stdout=b"x" * 5000, stderr=b"(HTTP 422)")
        with patch("flow_api.subprocess.run", return_value=failed):
            with self.assertRaises(APIError) as caught:
                GitHub().request("GET", "repos/a/b/pulls/1")
        self.assertEqual(len(caught.exception.body), 1000)
        self.assertEqual(caught.exception.message, "")
        # The two-argument form the tests and the callers use is unchanged.
        self.assertEqual((APIError("repos/a/b", 404).status, APIError("repos/a/b", 404).message), (404, ""))


class RefusalTests(unittest.TestCase):
    def refuse(self, message):
        error = APIError("repos/a/b/pulls/1/merge", 405, body='{"message": "%s"}' % message, message=message)
        api = FleetAPI([feature(1)], put={1: error})
        harness = RunHarness(self, api, {})
        by_pr, _ = harness.run()
        return by_pr[1], harness.statuses[-1]

    def test_refusal_message_reaches_the_result_and_the_status(self):
        result, status = self.refuse("Base branch was modified. Review and try the merge again.")
        self.assertEqual(result["reason"], "merge-refused-405")
        self.assertEqual(result["github_message"], "Base branch was modified. Review and try the merge again.")
        self.assertEqual(result["github_body"], '{"message": "Base branch was modified. Review and try the merge again."}')
        self.assertEqual(status[:3], ("h1", "flow-admission", "pending"))
        self.assertEqual(status[3], "merge-refused-405: Base branch was modified. Review and try the merge again.")

    def test_long_message_is_cut_to_the_status_limit(self):
        _, status = self.refuse("m" * 300)
        self.assertEqual(len(status[3]), 140)
        self.assertTrue(status[3].startswith("merge-refused-405: mmm"))
        self.assertTrue(status[3].endswith("…"))


if __name__ == "__main__":
    unittest.main()
