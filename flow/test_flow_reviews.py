import json
import unittest
from pathlib import Path

from flow_reviews import coderabbit_files, evidence


class ReviewAdapterTests(unittest.TestCase):
    def args(self):
        return dict(head="a" * 40, base="b" * 40, anchor_time="2026-10-21T10:00:00Z",
                    expected_paths=["src/a.py"], reviews=[], comments=[], statuses=[], unresolved=[])

    def review(self, body, **updates):
        return {"user": {"login": "coderabbitai[bot]"}, "commit_id": "a" * 40,
                "submitted_at": "2026-10-21T11:00:00Z", "state": "COMMENTED", "body": body, **updates}

    def cr_body(self, count=0, paths="* `src/a.py`", number=1):
        return f"**Actionable comments posted: {count}**\n<summary>📒 Files selected for processing: {number}</summary>\n{paths}\n</details>"

    def new_body(self, inline=1, selected="* `src/a.py`", ignored="* `x.lock` is excluded by `!**/*.lock`", n=1, m=1):
        head = "**%d actionable comment inline** · <sub><picture><img alt=\"Minor\"/></picture></sub> 1" % inline if inline else ""
        return ("<!-- actionable-findings-layout:v1 -->\n\n" + head + "\n\n<details>\n<summary><picture><source media=\"x\"><img src=\"y\"></picture> "
                f"Files ignored due to path filters: {m}</summary>\n<dl>\n<dd>\n<br>\n\n{ignored}\n\n</dd>\n</dl>\n</details>\n\n<details>\n<summary><picture><img src=\"y\"></picture> "
                f"Files selected for processing: {n}</summary>\n<dl>\n<dd>\n<br>\n\n{selected}\n\n</dd>\n</dl>\n</details>")

    def summary_comment(self, head="a" * 40, text="No actionable comments were generated in the recent review.", **updates):
        return {"user": {"login": "coderabbitai[bot]"}, "updated_at": "2026-10-21T12:00:00Z",
                "body": f"{text}\n<!-- change_assessment_commit:\"{head}\" -->", **updates}

    def test_new_layout_with_picture_in_summary_and_path_filter_coverage(self):
        args = self.args() | {"expected_paths": ["src/a.py", "x.lock"],
                              "reviews": [self.review(self.new_body(), state="COMMENTED")]}
        result = evidence("coderabbit", **args)
        self.assertTrue(result.completed and result.complete_coverage)
        self.assertEqual(result.blocking_findings, 1)

    def test_new_layout_ignored_path_is_not_covered_if_count_disagrees(self):
        args = self.args() | {"expected_paths": ["src/a.py", "x.lock"],
                              "reviews": [self.review(self.new_body(m=2), state="COMMENTED")]}
        self.assertEqual(evidence("coderabbit", **args).error, "unknown-review-format")

    def test_new_layout_missing_expected_path_is_partial(self):
        args = self.args() | {"expected_paths": ["src/a.py", "other.py"],
                              "reviews": [self.review(self.new_body(), state="COMMENTED")]}
        self.assertFalse(evidence("coderabbit", **args).complete_coverage)

    def test_new_layout_changes_requested_blocks(self):
        result = evidence("coderabbit", **(self.args() | {"reviews": [self.review(self.new_body(), state="CHANGES_REQUESTED")]}))
        self.assertGreater(result.blocking_findings, 0)

    def short_args(self, since, comments, expected=("src/a.py",)):
        full = self.review(self.new_body(inline=0, ignored="* `x.lock` is excluded by `!**/*.lock`"),
                           state="COMMENTED", commit_id="c" * 40, submitted_at="2026-10-21T10:30:00Z")
        full["body"] = "No actionable comments were generated.\n" + full["body"]
        short = self.review("", state="APPROVED", submitted_at="2026-10-21T11:30:00Z")
        return self.args() | {"expected_paths": list(expected), "reviews": [full, short],
                              "comments": comments, "paths_since": since}

    def test_short_approval_carries_unchanged_files_of_earlier_full_review(self):
        args = self.short_args(lambda old, new: ["unrelated.py"], [self.summary_comment()], ("src/a.py", "x.lock"))
        result = evidence("coderabbit", **args)
        self.assertTrue(result.completed and result.complete_coverage)
        self.assertEqual(result.blocking_findings, 0)

    def test_short_approval_does_not_cover_files_changed_since_the_full_review(self):
        args = self.short_args(lambda old, new: ["src/a.py"], [self.summary_comment()])
        result = evidence("coderabbit", **args)
        self.assertTrue(result.completed)
        self.assertFalse(result.complete_coverage)

    def test_short_approval_without_paths_since_covers_nothing(self):
        args = self.short_args(None, [self.summary_comment()])
        self.assertFalse(evidence("coderabbit", **args).complete_coverage)

    def test_short_approval_needs_head_bound_no_findings_summary(self):
        since = lambda old, new: []
        for comment in (self.summary_comment(head="d" * 40), self.summary_comment(text="1 actionable comment"), None):
            args = self.short_args(since, [comment] if comment else [])
            self.assertEqual(evidence("coderabbit", **args).error, "unknown-review-format")

    def test_non_empty_approval_without_format_stays_unknown(self):
        review = self.review("Looks good", state="APPROVED")
        args = self.args() | {"reviews": [review], "comments": [self.summary_comment()]}
        self.assertEqual(evidence("coderabbit", **args).error, "unknown-review-format")

    def test_coderabbit_explicit_zero_findings_and_file_list(self):
        result = evidence("coderabbit", **(self.args() | {"reviews": [self.review(self.cr_body())]}))
        self.assertTrue(result.completed and result.complete_coverage)
        self.assertEqual(result.blocking_findings, 0)

    def test_coderabbit_success_status_without_review_does_not_pass(self):
        result = evidence("coderabbit", **(self.args() | {
            "statuses": [{"context": "CodeRabbit", "state": "success", "description": "Review rate limited"}]}))
        self.assertFalse(result.completed)
        self.assertEqual(result.error, "rate-limited")

    def test_incremental_review_missing_unchanged_files_is_partial(self):
        args = self.args() | {"expected_paths": ["src/a.py", "src/previous.py"],
                              "reviews": [self.review(self.cr_body())]}
        self.assertFalse(evidence("coderabbit", **args).complete_coverage)

    def test_old_review_does_not_validate_new_base(self):
        review = self.review(self.cr_body(), submitted_at="2026-10-21T09:00:00Z")
        self.assertFalse(evidence("coderabbit", **(self.args() | {"reviews": [review]})).completed)

    def test_findings_or_changes_requested_stay_blocking(self):
        for review in (self.review(self.cr_body(2)), self.review(self.cr_body(), state="CHANGES_REQUESTED")):
            result = evidence("coderabbit", **(self.args() | {"reviews": [review]}))
            self.assertGreater(result.blocking_findings, 0)

    def test_unresolved_threads_stay_blocking(self):
        result = evidence("coderabbit", **(self.args() | {"reviews": [self.review(self.cr_body())], "unresolved": [1]}))
        self.assertFalse(result.completed)

    def test_qodo_comment_must_link_exact_commit_and_clear_findings(self):
        comment = {"user": {"login": "qodo-code-review[bot]"}, "updated_at": "2026-10-21T11:00:00Z",
                   "body": "No findings detected\n`src/a.py`\nReview updated until commit https://github.com/a/b/commit/" + "a" * 40}
        result = evidence("qodo", **(self.args() | {"comments": [comment]}))
        self.assertTrue(result.completed and result.complete_coverage)
        comment["body"] = "No findings detected\n`src/a.py`"
        self.assertFalse(evidence("qodo", **(self.args() | {"comments": [comment]})).completed)

    def test_unknown_vendor_output_is_pending(self):
        result = evidence("coderabbit", **(self.args() | {"reviews": [self.review("All good")] }))
        self.assertEqual(result.error, "unknown-review-format")

    def test_qodo_previous_zero_findings_does_not_clear_current_findings(self):
        comment = {"user": {"login": "qodo-code-review[bot]"}, "updated_at": "2026-10-21T11:00:00Z",
                   "body": "Current review has findings\n`src/a.py`\n<summary>Previous reviews</summary>\nNo findings detected\nReview updated until commit " + "a" * 40}
        self.assertFalse(evidence("qodo", **(self.args() | {"comments": [comment]})).completed)


class CleanReviewTests(unittest.TestCase):
    """Promotion #53 of this repository: a clean CodeRabbit re-review left no
    review of its own, then an empty approval and an empty comment followed.
    testdata/coderabbit_pr53.json keeps the real payloads, trimmed."""

    PR53 = json.loads((Path(__file__).parent / "testdata/coderabbit_pr53.json").read_text())
    EXPECTED = [".pr_agent.toml", "README.md", "flow/README.md", "flow/flow_controller.py", "flow/flow_migrate.py",
                "flow/flow_rollout.py", "flow/test_flow_admission.py", "flow/test_flow_migrate.py"]

    def evidence(self, reviews=None, comments=None):
        data = self.PR53
        return evidence("coderabbit", head=data["head"], base="b" * 40, anchor_time=data["anchor"],
                        expected_paths=self.EXPECTED, reviews=data["reviews"] if reviews is None else reviews,
                        comments=data["comments"] if comments is None else comments, statuses=[], unresolved=[],
                        paths_since=lambda old, new: ["flow/flow_controller.py", "flow/test_flow_admission.py"])

    def test_summary_file_list_is_read_in_its_strong_layout(self):
        self.assertEqual(coderabbit_files(self.PR53["comments"][0]["body"]), (set(self.EXPECTED), set()))

    def test_empty_comment_after_the_approval_does_not_replace_it(self):
        result = self.evidence()
        self.assertEqual((result.completed, result.complete_coverage, result.blocking_findings, result.error),
                         (True, True, 0, ""))

    def test_empty_comment_without_approval_stays_unknown(self):
        reviews = [r for r in self.PR53["reviews"] if r["state"] != "APPROVED"]
        self.assertEqual(self.evidence(reviews=reviews).error, "unknown-review-format")

    def test_later_changes_requested_still_wins(self):
        later = dict(self.PR53["reviews"][-1], state="CHANGES_REQUESTED", submitted_at="2026-12-18T17:30:00Z")
        self.assertEqual(self.evidence(reviews=self.PR53["reviews"] + [later]).error, "changes-requested")

    def test_summary_bound_to_another_head_covers_nothing(self):
        comments = [dict(c, body=c["body"].replace(self.PR53["head"], "d" * 40)) for c in self.PR53["comments"]]
        self.assertEqual(self.evidence(comments=comments).error, "unknown-review-format")

    def test_summary_with_an_actionable_finding_never_counts(self):
        for finding in ("**2 actionable comments**", "**Actionable comments posted: 1**"):
            comments = [dict(c, body=c["body"] + "\n" + finding) if i == 0 else c
                        for i, c in enumerate(self.PR53["comments"])]
            self.assertEqual(self.evidence(comments=comments).error, "unknown-review-format", finding)

    def test_partial_summary_plus_short_approval_covers_nothing(self):
        # Résumé partiel + approbation : APPROVED vide, résumé lié à la tête,
        # no actionable et liste complète, mais « Partial review ».
        self.assertEqual(coderabbit_files(self.PR53["comments"][0]["body"]), (set(self.EXPECTED), set()))
        comments = [dict(c, body=c["body"] + "\nPartial review") if i == 0 else c
                    for i, c in enumerate(self.PR53["comments"])]
        self.assertEqual(self.evidence(comments=comments).error, "unknown-review-format")

    def test_summary_older_than_the_anchor_covers_nothing(self):
        comments = [dict(c, updated_at="2026-12-18T17:00:00Z") if i == 0 else c
                    for i, c in enumerate(self.PR53["comments"])]
        self.assertEqual(self.evidence(comments=comments).error, "unknown-review-format")


if __name__ == "__main__":
    unittest.main()
