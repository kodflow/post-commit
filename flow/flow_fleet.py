"""Run admission centrally with the existing per-owner installation tokens."""

import argparse
import json
import os
import time
from pathlib import Path

from flow_api import APIError, GitHub
from flow_controller import Controller
from flow_git import GitError
from promotion import on_version_2
from public_log import PublicLog, kind

# The whole fleet's wall-clock budget. flow-control.yml stops the job at 30
# minutes; the budget leaves room for setup and for the last repository's
# in-flight request. Pinned against the workflow by a test.
FLEET_BUDGET_SECONDS = 20 * 60


def partial(log, repo, controller, error):
    """A repository that aborts still reports the merges it already made."""
    if controller is not None and controller.results:
        log.record({"repository": repo, "results": controller.results, "error": str(error), "kind": kind(error)})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", default=str(Path(__file__).with_name("projects.json")))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--cursor", type=int, default=int(os.environ.get("GITHUB_RUN_NUMBER") or 0),
                        help="rotation offset: which repository starts, which feature PR comes first")
    parser.add_argument("targets", nargs="*")
    args = parser.parse_args(argv)
    registry = json.loads(Path(args.registry).read_text())
    targets = args.targets or sorted(registry["projects"])
    if targets:
        offset = args.cursor % len(targets)
        targets = targets[offset:] + targets[:offset]
    start = time.monotonic()
    original = os.environ.get("GH_TOKEN")
    errors, log = [], PublicLog("python3 flow/flow_fleet.py")
    for index, repo in enumerate(targets):
        # What earlier repositories left unused goes to the ones still to come.
        share = (start + FLEET_BUDGET_SECONDS - time.monotonic()) / (len(targets) - index)
        deadline = time.monotonic() + share
        if repo not in registry["projects"]:
            errors.append({"repository": repo, "error": "project profile not registered", "kind": "no-profile"})
            continue
        owner = repo.split("/")[0]
        key = "FLEET_TOKEN_" + owner.upper().replace("-", "_")
        token = os.environ.get(key) or original
        if not token:
            errors.append({"repository": repo, "error": "installation token unavailable", "kind": "no-token"})
            continue
        os.environ["GH_TOKEN"] = token
        controller = None
        try:
            api = GitHub()
            # A 404 here is missing access, not an absent migration.
            log.see(repo, api.request("GET", f"repos/{repo}"))
            # The repository has left the version 1 path: promotion.py judges it.
            # main may still hold the version 1 policy, so it is not asked.
            if on_version_2(api, repo):
                log.record({"repository": repo, "state": "version-2"})
                continue
            controller = Controller(api, repo, apply=args.apply, token=token,
                                    deadline=deadline, cursor=args.cursor)
            results = controller.run()
            log.record({"repository": repo, "results": results})
        except APIError as error:
            # After a merge, the policy re-read is no absent migration.
            if (error.status == 404 and error.endpoint.split("?")[0].endswith("/.github/flow-policy.json")
                    and not (controller is not None and controller.results)):
                log.record({"repository": repo, "state": "migration-not-installed"})
            else:
                partial(log, repo, controller, error)
                errors.append({"repository": repo, "error": str(error), "kind": kind(error)})
        except (ValueError, KeyError, TypeError, OSError, GitError) as error:
            partial(log, repo, controller, error)
            errors.append({"repository": repo, "error": str(error), "kind": kind(error)})
        except Exception as error:
            # A traceback would quote the repository in the public log.
            if not log.public:
                raise
            partial(log, repo, controller, error)
            errors.append({"repository": repo, "error": str(error), "kind": kind(error)})
        finally:
            if original is None:
                os.environ.pop("GH_TOKEN", None)
            else:
                os.environ["GH_TOKEN"] = original
    for error in errors:
        log.record(error)
    log.close()
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
