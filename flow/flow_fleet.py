"""Run admission centrally with the existing per-owner installation tokens."""

import argparse
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from flow_api import APIError, GitHub
from flow_controller import Controller
from flow_git import GitError
from flow_policy import DEFAULT_REVIEW_WAIT_MINUTES
from flow_tick import decide, decode, encode, fingerprint, next_tick, read_state, tick_needed, wait_due

# The whole fleet's wall-clock budget. flow-control.yml stops the job at 30
# minutes; the budget leaves room for setup and for the last repository's
# in-flight request. Pinned against the workflow by a test.
FLEET_BUDGET_SECONDS = 20 * 60
# Below this many REST requests left on an owner's installation token, a
# repository is evaluated read-only: the next tick and the next cron run
# must still be able to see the fleet.
RATE_FLOOR = 1500


def rate_remaining():
    """REST requests left for the current GH_TOKEN, or None when unknown."""
    try:
        process = subprocess.run(["gh", "api", "rate_limit", "--jq", ".resources.core.remaining"],
                                 capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = process.stdout.strip()
    return int(value) if process.returncode == 0 and value.isdigit() else None


def summarize(rows):
    """One table row per repository in the job summary: verdicts and quota."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = ["## flow-control", "", "| Repository | Requests left | Results |", "|---|---|---|"]
    for repo, remaining, outcome in rows:
        lines.append(f"| {repo} | {'?' if remaining is None else remaining} | {outcome} |")
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def outcome(results):
    return ", ".join(
        (f"#{r['pr']} " if "pr" in r else "") + r.get("reason", "") + (" merged" if r.get("merged") else "")
        for r in results) or "nothing open"


def partial(repo, controller, error):
    """A repository that aborts still reports the merges it already made."""
    if controller is not None and controller.results:
        print(json.dumps({"repository": repo, "results": controller.results, "error": str(error)}))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", default=str(Path(__file__).with_name("projects.json")))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--cursor", type=int, default=int(os.environ.get("GITHUB_RUN_NUMBER") or 0),
                        help="rotation offset: which repository starts, which feature PR comes first")
    parser.add_argument("--source", default="", help="tick when dispatched by flow-tick.yml")
    parser.add_argument("--memory", default="", help="fingerprints handed back by the previous run")
    parser.add_argument("--idle", type=int, default=0, help="ticks in a row that evaluated nothing")
    parser.add_argument("targets", nargs="*")
    args = parser.parse_args(argv)
    registry = json.loads(Path(args.registry).read_text())
    targets = args.targets or sorted(registry["projects"])
    if targets:
        offset = args.cursor % len(targets)
        targets = targets[offset:] + targets[:offset]
    start = time.monotonic()
    rows = []
    original = os.environ.get("GH_TOKEN")
    errors = []
    memory, remembered = decode(args.memory), {}
    waiting = evaluated = False
    for index, repo in enumerate(targets):
        # What earlier repositories left unused goes to the ones still to come.
        share = (start + FLEET_BUDGET_SECONDS - time.monotonic()) / (len(targets) - index)
        deadline = time.monotonic() + share
        if repo not in registry["projects"]:
            errors.append({"repository": repo, "error": "project profile not registered"})
            continue
        owner = repo.split("/")[0]
        key = "FLEET_TOKEN_" + owner.upper().replace("-", "_")
        token = os.environ.get(key) or original
        if not token:
            errors.append({"repository": repo, "error": "installation token unavailable"})
            continue
        os.environ["GH_TOKEN"] = token
        controller = None
        try:
            api = GitHub()
            api.request("GET", f"repos/{repo}")  # A 404 here is missing access, not an absent migration.
            state = read_state(api, repo)
            current = fingerprint(*state) if state else None
            due = bool(state) and wait_due(state[0], datetime.now(timezone.utc), DEFAULT_REVIEW_WAIT_MINUTES)
            action, was_waiting = decide(args.source, memory, repo, current, due=due)
            if action == "skip":
                remembered[repo] = (current, was_waiting)
                waiting = waiting or was_waiting
                rows.append((repo, None, "unchanged since the last run"))
                continue
            remaining = rate_remaining()
            apply = args.apply and (remaining is None or remaining >= RATE_FLOOR)
            controller = Controller(api, repo, apply=apply, token=token,
                                    deadline=deadline, cursor=args.cursor)
            results = controller.run()
            evaluated = True
            print(json.dumps({"repository": repo, "results": results}))
            needed = tick_needed(results)
            waiting = waiting or needed
            # The run's own statuses change the state: remember it as it is now.
            after = read_state(api, repo)
            if after:
                remembered[repo] = (fingerprint(*after), needed)
            rows.append((repo, remaining, ("apply-suspended: " if args.apply and not apply else "") + outcome(results)))
        except APIError as error:
            if error.status == 404 and error.endpoint.split("?")[0].endswith("/.github/flow-policy.json"):
                print(json.dumps({"repository": repo, "state": "migration-not-installed"}))
                rows.append((repo, None, "migration-not-installed"))
            else:
                partial(repo, controller, error)
                errors.append({"repository": repo, "error": str(error)})
                rows.append((repo, None, "error: " + str(error)))
        except (ValueError, KeyError, TypeError, OSError, GitError) as error:
            partial(repo, controller, error)
            errors.append({"repository": repo, "error": str(error)})
            rows.append((repo, None, "error: " + str(error)))
        finally:
            if original is None:
                os.environ.pop("GH_TOKEN", None)
            else:
                os.environ["GH_TOKEN"] = original
    summarize(rows)
    tick, idle = next_tick(waiting=waiting, evaluated=evaluated, idle=args.idle)
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"tick={str(tick).lower()}\nidle={idle}\nmemory={encode(remembered)}\n")
    for error in errors:
        print(json.dumps(error))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
