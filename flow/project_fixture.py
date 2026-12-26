"""Test fixture: Controller.run over a real repository.

Git objects, contents(), authorized_label(), the simulation and fresh() are the
real ones. Only the CI receipt and the writer lock are planted. The fake API is
loud: reading a review or a comment fails the test.
"""

import base64
import contextlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from flow_api import APIError
from flow_controller import Controller, blob_sha
from test_flow_policy import example_policy
from test_flow_volume import CI, WRITER, LabelAPI

POLICY_PATH, MANAGED = ".github/flow-policy.json", ".github/workflows/ci.yml"
TINY = {"files": 1, "lines": 1, "patch_bytes": 1, "largest_patch_bytes": 1}


class Project:
    """A real repository: main, develop (one file ahead) and lots cut from develop."""

    def __init__(self, test, ceiling=TINY, pinned="pinned\n", **options):
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.git("init", "-q", "-b", "main")
        # Every change is above the TINY ceilings.
        self.policy = example_policy(("coderabbit",)) | {
            "managed_files": {MANAGED: blob_sha(pinned)}, "qualification_workflow": MANAGED} | options
        self.policy["reviewers"]["coderabbit"].update(soft=ceiling, hard=ceiling)
        self.commit("main", {POLICY_PATH: json.dumps(self.policy), MANAGED: pinned, "seed": "seed\n"})
        self.git("branch", "develop")
        self.commit("develop", {"work": "one\ntwo\n"})

    def git(self, *args):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null", GIT_AUTHOR_NAME="Test",
                   GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="t@example.invalid")
        return subprocess.run(["git", "-C", str(self.path), *args], check=True, env=env,
                              capture_output=True).stdout.decode().strip()

    def commit(self, branch, files, start=None):
        """Commit on branch, created from start; a None content deletes the file."""
        if start:
            self.git("branch", branch, start)
        if self.git("branch", "--show-current") != branch:
            self.git("checkout", "-q", branch)
        for name, content in files.items():
            path = self.path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if content is None:
                path.unlink()
            else:
                path.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-qm", "test: change")

    def sha(self, ref):
        return self.git("rev-parse", ref)


class ProjectAPI(LabelAPI):
    """LabelAPI over a Project: heads, refs and contents are the real ones."""

    def __init__(self, project):
        super().__init__()
        self.project, self.branches, self.calls, self.failures = project, {}, [], {}

    def propose(self, number, branch, base="develop", merge=True):
        super().open(number, base)
        self.branches[number] = branch
        self.prs[number]["head"].update(sha=self.project.sha(branch), ref=branch)
        self.prs[number]["base"]["sha"] = self.project.sha(base)
        return self.label(number, "flow:merge", WRITER) if merge else self

    def pages(self, endpoint, field=None, parameters=None):
        self.calls.append("LIST " + endpoint)
        if re.search(r"/(comments|reviews)$", endpoint):
            raise AssertionError("review evidence read: " + endpoint)
        return super().pages(endpoint, field, parameters)

    def request(self, method, endpoint, payload=None, **kwargs):
        self.calls.append(f"{method} {endpoint}")
        if match := re.fullmatch(r"repos/a/b/git/ref/heads/(main|develop)", endpoint):
            return {"object": {"sha": self.project.sha(match[1])}}
        if match := re.fullmatch(r"repos/a/b/contents/([^?]+)\?ref=(\w+)", endpoint):
            if match[1] in self.failures and match[2] != "main":
                raise APIError(endpoint, self.failures[match[1]])
            entry = self.project.git("ls-tree", match[2], "--", match[1])
            if not entry:
                raise APIError(endpoint, 404)
            if entry.startswith("040000"):
                return [{"type": "file", "path": match[1] + "/x"}]
            data = subprocess.run(["git", "-C", str(self.project.path), "show", f"{match[2]}:{match[1]}"],
                                  check=True, capture_output=True).stdout
            return {"encoding": "base64", "size": len(data), "content": base64.b64encode(data).decode(),
                    "sha": blob_sha(data)}
        if endpoint.endswith("/comments"):
            raise AssertionError("review requested")
        return super().request(method, endpoint, payload, **kwargs)


def play(api, *, receipt=(CI, ""), before_land=lambda: None, measured=False):
    """One real Controller.run; returns the results by PR and the controller."""
    def checkout(directory, repo, number, token, timeout):
        subprocess.run(["git", "init", "--bare", "-q", str(directory)], check=True)
        subprocess.run(["git", "-C", str(directory), "fetch", "-q", str(api.project.path),
                        "+refs/heads/main:refs/heads/main", "+refs/heads/develop:refs/heads/develop",
                        f"+refs/heads/{api.branches[number]}:refs/heads/candidate"], check=True)
    controller = Controller(api, "a/b", apply=True)
    land = controller.land
    def landing(*args):
        before_land()
        return land(*args)
    measure = contextlib.nullcontext() if measured else patch(
        "flow_git.Repository.metrics", side_effect=AssertionError("volume measured"))
    with patch("flow_controller.checkout_objects", side_effect=checkout), measure, \
            patch("flow_controller.validation_receipt", side_effect=lambda *args: (dict(receipt[0]), receipt[1])), \
            patch("flow_controller.time.sleep"), \
            patch.object(controller, "writer_locked", return_value=True), \
            patch.object(controller, "land", side_effect=landing):
        return {result["pr"]: result for result in controller.run()}, controller
