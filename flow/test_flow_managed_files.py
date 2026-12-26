"""Managed files: a lot answers for what it changes, not for what develop carries.

Real repositories, merges, contents(), labels and fresh(), with and without
promotion_review: see project_fixture.
"""

import json
import unittest

from project_fixture import MANAGED, POLICY_PATH, Project, ProjectAPI, play
from test_flow_volume import ADMIN, WRITER

WIDE = {"files": 100, "lines": 1000, "patch_bytes": 100000, "largest_patch_bytes": 100000}
CHANGED, MISSING, INVALID = ("managed-policy-file-" + end for end in ("changed", "missing", "invalid"))


class ManagedCase(unittest.TestCase):
    def project(self, **options):
        return Project(self, ceiling=WIDE, **{"promotion_review": False} | options)

    def develop(self, *versions, **options):
        """A project whose develop took these versions of the managed file, main none."""
        project = self.project(**options)
        for content in versions:
            project.commit("develop", {MANAGED: content})
        return project

    def lot(self, project, files, start="develop", label=None):
        project.commit("lot", files, start)
        api = ProjectAPI(project).propose(1, "lot")
        return api.label(1, "flow:policy", label) if label else api

    def merged(self, api, reason="no-volume-ceiling", **options):
        results, controller = play(api, **options)
        self.assertEqual((api.merged, results[1]["reason"]), ([1], reason))
        return controller

    def refused(self, api, reason, *paths, **options):
        result = play(api, **options)[0][1]
        self.assertEqual((api.merged, result["reason"], result["violations"]), ([], reason, paths))


class LotTests(ManagedCase):
    def test_a_file_develop_already_changed_does_not_hold_the_lot(self):
        for options, reason, measured in (({"promotion_review": False}, "no-volume-ceiling", False),
                                          ({"promotion_review": True}, "within-budget", True)):
            for path, content in ((MANAGED, "second\n"), (POLICY_PATH, "{}")):
                with self.subTest(path=path, **options):
                    project = self.project(**options)
                    project.commit("develop", {path: content})
                    controller = self.merged(self.lot(project, {"feature": "x\n"}), reason, measured=measured)
                    self.assertEqual(controller.authorizations, {1: set()})

    def test_a_branch_cut_before_the_last_version_keeps_develops(self):
        for before in ((), ("second\n",)):
            for after in ("third\n", None):
                with self.subTest(before=before, after=after):
                    project = self.develop(*before)
                    api = self.lot(project, {"feature": "x\n"})
                    project.commit("develop", {MANAGED: after})
                    self.merged(api)

    def test_putting_mains_version_back_is_refused(self):
        # The head then equals the pin: only the merge shows what the lot undoes.
        for path, newer in ((MANAGED, "second\n"), (MANAGED, None), (POLICY_PATH, "{}")):
            with self.subTest(path=path, newer=newer):
                project = self.project()
                project.commit("develop", {path: newer})
                pinned = json.dumps(project.policy) if path == POLICY_PATH else "pinned\n"
                self.refused(self.lot(project, {path: pinned}), CHANGED, path)

    def test_mains_version_combined_with_a_later_one_is_refused(self):
        pinned = "".join(f"{n}\n" for n in range(9))
        project = self.develop("guard\n" + pinned, pinned=pinned)
        api = self.lot(project, {MANAGED: pinned})
        project.commit("develop", {MANAGED: "guard\n" + pinned + "third\n"})
        self.refused(api, CHANGED, MANAGED)

    def test_a_lot_that_changes_the_file_is_refused(self):
        for before in ((), ("second\n",), (None,)):
            for path, content in ((MANAGED, "edited\n"), (POLICY_PATH, "{}")):
                with self.subTest(before=before, path=path):
                    self.refused(self.lot(self.develop(*before), {path: content}), CHANGED, path)

    def test_putting_back_an_intermediate_version_is_refused(self):
        self.refused(self.lot(self.develop("second\n", "third\n"), {MANAGED: "second\n"}), CHANGED, MANAGED)

    def test_a_mode_change_alone_is_refused(self):
        for before in ((), ("second\n",)):
            with self.subTest(before=before):
                project = self.develop(*before)
                project.git("checkout", "-q", "-b", "lot", "develop")
                (project.path / MANAGED).chmod(0o755)
                project.git("commit", "-qam", "test: mode")
                self.refused(ProjectAPI(project).propose(1, "lot"), CHANGED, MANAGED)

    def test_a_merge_that_combines_both_versions_is_refused(self):
        # Neither side holds the merged content: it is not develop's either.
        lines = [f"{n}\n" for n in range(9)]
        project = self.develop("".join(lines))
        api = self.lot(project, {MANAGED: "".join(lines[:-1] + ["lot\n"])})
        project.commit("develop", {MANAGED: "".join(["develop\n"] + lines[1:])})
        self.refused(api, CHANGED, MANAGED)

    def test_a_conflict_proves_nothing_about_the_file(self):
        project = self.develop("second\n")
        api = self.lot(project, {"work": "lot\n"})
        project.commit("develop", {"work": "develop\n"})
        self.refused(api, "merge-conflict")

    def test_a_conflict_comes_before_a_file_the_lot_really_changes(self):
        project = self.project()
        api = self.lot(project, {MANAGED: "edited\n", "work": "lot\n"})
        project.commit("develop", {"work": "develop\n"})
        self.refused(api, "merge-conflict")
        # The conflict is gone: the file is judged.
        project.commit("lot", {"work": "one\ntwo\n"})
        self.refused(api.propose(1, "lot"), CHANGED, MANAGED)

    def test_develop_moving_after_the_evaluation_stops_the_merge(self):
        project = self.develop("second\n")
        api = self.lot(project, {"feature": "x\n"})
        self.refused(api, "base-or-head-changed",
                     before_land=lambda: project.commit("develop", {MANAGED: "third\n"}))

    def test_flow_policy_counts_only_from_an_administrator(self):
        self.assertEqual(self.merged(self.lot(self.project(), {MANAGED: "edited\n"}, label=ADMIN)).authorizations,
                         {1: {"flow:policy"}})
        self.refused(self.lot(self.project(), {MANAGED: "edited\n"}, label=WRITER), CHANGED, MANAGED)
        self.refused(self.lot(self.project(), {MANAGED: None}, label=WRITER), MISSING, MANAGED)


class DeletionTests(ManagedCase):
    def test_a_lot_deletes_a_managed_file_only_with_the_label(self):
        self.refused(self.lot(self.project(), {MANAGED: None}), MISSING, MANAGED)
        api = self.lot(self.project(), {MANAGED: None}, label=ADMIN)
        self.refused(api, "base-or-head-changed", before_land=lambda: api.unlabel(1, "flow:policy"))
        self.merged(self.lot(self.project(), {MANAGED: None}, label=ADMIN))

    def test_a_file_develop_already_deleted_does_not_hold_the_lot(self):
        self.merged(self.lot(self.develop(None), {"feature": "x\n"}))

    def test_the_policy_itself_is_never_deleted(self):
        for label in (None, ADMIN):
            self.refused(self.lot(self.project(), {POLICY_PATH: None}, label=label), MISSING, POLICY_PATH)
        # Nor taken as absent from develop: no accepted pull request removes it.
        project = self.project()
        project.commit("develop", {POLICY_PATH: None})
        self.refused(self.lot(project, {"feature": "x\n"}), MISSING, POLICY_PATH)
        project.commit("develop", {"more": "x\n"})
        api = ProjectAPI(project).propose(1, "develop", "main").label(1, "flow:policy", ADMIN)
        self.refused(api, MISSING, POLICY_PATH)

    def test_any_other_api_error_refuses(self):
        for label in (None, ADMIN):
            for status in (403, 500, None):
                with self.subTest(label=label, status=status):
                    api = self.lot(self.project(), {"feature": "x\n"}, label=label)
                    api.failures[MANAGED] = status
                    self.refused(api, MISSING, MANAGED)

    def test_an_unreadable_file_refuses(self):
        # Above contents()' size limit, on develop and so in the lot.
        self.refused(self.lot(self.develop("x" * (1024 * 1024 + 1)), {"feature": "x\n"}), INVALID, MANAGED)

    def test_a_file_become_a_directory_refuses_and_the_next_lot_is_evaluated(self):
        for label in (None, ADMIN):
            project = self.project()
            project.commit("next", {"feature": "x\n"}, "develop")
            api = self.lot(project, {MANAGED: None, MANAGED + "/x": "x\n"}, label=label).propose(2, "next")
            results, _ = play(api)
            self.assertEqual((results[1]["reason"], results[1]["violations"], api.merged), (INVALID, (MANAGED,), [2]))


class PromotionTests(ManagedCase):
    def promotion(self, files, label=None):
        project = self.project()
        project.commit("develop", files)
        api = ProjectAPI(project).propose(1, "develop", "main")
        return api.label(1, "flow:policy", label) if label else api

    def test_nothing_is_relaxed_without_the_label(self):
        for label in (None, WRITER):
            self.refused(self.promotion({MANAGED: "second\n"}, label), CHANGED, MANAGED)
            self.refused(self.promotion({POLICY_PATH: "{}"}, label), CHANGED, POLICY_PATH)
            self.refused(self.promotion({MANAGED: None}, label), MISSING, MANAGED)

    def test_the_label_covers_a_change_and_a_deletion(self):
        for files in ({MANAGED: "second\n"}, {MANAGED: None}):
            controller = self.merged(self.promotion(files, ADMIN), "qualified-by-ci")
            self.assertEqual(controller.authorizations, {1: {"flow:policy"}})


if __name__ == "__main__":
    unittest.main()
