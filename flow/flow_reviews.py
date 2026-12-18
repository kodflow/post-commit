"""Conservative adapters for provider-published review evidence.

Unknown output formats stay pending. Never infer completion from a green
status alone. File coverage means the provider explicitly listed the files;
it does not claim that a model discovered every defect.
"""

import re

from flow_core import Review
from flow_evidence import PROVIDERS, provider_blockers, timestamp


PARTIAL = re.compile(r"(?i)(files? (?:not processed|skipped|omitted)|partial review|review (?:failed|cancelled)|token limit exceeded)")


def listed_paths(body, expected):
    # Exact quoted paths avoid accepting 'foo.py' as a substring of 'old/foo.py'.
    quoted = set(re.findall(r"`([^`\n]+)`", body))
    return set(expected) <= quoted


SUMMARY_OPEN = r"<summary>(?:(?!</summary>).)*?"
LISTED = re.compile(r"(?m)^\s*[-*] `([^`\n]+)`\s*$")
EXCLUDED = re.compile(r"(?m)^\s*[-*] `([^`\n]+)` is excluded by\b.*$")
NO_ACTIONABLE = re.compile(r"(?i)\bno actionable comments (?:were )?(?:generated|posted|found)\b")


def coderabbit_findings(body):
    """Count findings from the legacy phrase or the 'N actionable comment(s)
    inline' layout; an explicit 'no actionable comments' is zero. None means
    the format is unknown, never zero."""
    legacy = re.search(r"Actionable comments posted:\s*\**\s*([0-9]+)", body)
    if legacy:
        return int(legacy[1])
    inline = re.search(r"(?i)\*\*([0-9]+) actionable comments?(?: inline)?\*\*", body)
    if inline:
        return int(inline[1])
    if NO_ACTIONABLE.search(body):
        return 0
    return None


def coderabbit_files(body):
    """(selected, ignored-by-path-filter) path sets, each only when its count
    agrees with its list. None when the section is absent or inconsistent."""
    def section(label, pattern):
        found = re.search(r"(?is)" + SUMMARY_OPEN + label + r":\s*([0-9]+)(?:</strong>)?</summary>(.*?)</details>", body)
        if not found:
            return set()
        paths = set(pattern.findall(found[2]))
        return paths if int(found[1]) == len(paths) else None
    selected = section("Files selected for processing", LISTED)
    ignored = section("Files ignored due to path filters", EXCLUDED)
    has_selected = re.search(r"(?i)Files selected for processing:", body)
    if selected is None or ignored is None or not has_selected:
        return None
    return selected, ignored


def coderabbit_head_bound(comments, authors, head, cutoff):
    """The CodeRabbit summary comment, refreshed after the anchor, that says no
    actionable comments and names this exact head in its own markers, or None."""
    exact = re.compile(r'(?:change_assessment_commit:"|coveredCommitId":")' + re.escape(head) + '"')
    for item in comments:
        body = item.get("body", "")
        if (item.get("user", {}).get("login") in authors and item.get("updated_at")
                and timestamp(item["updated_at"]) >= cutoff
                and NO_ACTIONABLE.search(body) and coderabbit_findings(body) == 0 and exact.search(body)
                and not PARTIAL.search(body)):
            # A summary that counts a finding, or is partial, never stands in for a review.
            return body
    return None


def prior_coverage(reviews, authors, head, expected, paths_since):
    """Paths a full-format review of this PR listed that have not changed
    since that review's commit. Without paths_since nothing is carried."""
    covered = set()
    if paths_since is None:
        return covered
    for item in reviews:
        if item.get("user", {}).get("login") not in authors or not item.get("commit_id"):
            continue
        files = coderabbit_files(item.get("body", ""))
        if not files:
            continue
        try:
            changed = set(paths_since(item["commit_id"], head))
        except Exception:
            continue
        covered |= {path for path in files[0] | files[1] if path not in changed}
    return covered


def current_qodo_section(body):
    return re.split(
        r"(?im)(?:<summary>[^<]*(?:previous reviews|audit trail)|^\s*#{1,6}\s+previous reviews\b)",
        body, maxsplit=1,
    )[0]


def evidence(provider, *, head, base, anchor_time, expected_paths, reviews, comments, statuses, unresolved, paths_since=None):
    # paths_since(commit, head) -> paths changed in between; lets a short
    # head approval inherit the file lists of earlier full reviews.
    if unresolved:
        return Review(head, base, False, False, len(unresolved), "unresolved-findings")
    authors = PROVIDERS[provider]["authors"]
    cutoff = timestamp(anchor_time)
    candidates = []
    for item in reviews:
        if (item.get("user", {}).get("login") in authors and item.get("commit_id") == head
                and item.get("submitted_at") and timestamp(item["submitted_at"]) >= cutoff):
            candidates.append((timestamp(item["submitted_at"]), item.get("body", ""), item["state"]))
    # Qodo documents a comment linking 'Review updated until commit'. A plain
    # summary without that head binding must not stand in for a review.
    if provider == "qodo":
        for item in comments:
            body = current_qodo_section(item.get("body", ""))
            identity = re.search(r"(?is)review updated until commit.{0,500}", body)
            if (item.get("user", {}).get("login") in authors and identity
                    and re.search(r"(?<![0-9a-f])" + re.escape(head) + r"(?![0-9a-f])", identity[0]) and item.get("updated_at")
                    and timestamp(item["updated_at"]) >= cutoff):
                candidates.append((timestamp(item["updated_at"]), body, "COMMENTED"))
    approved = [at for at, _, state in candidates if state == "APPROVED"]
    if provider == "coderabbit" and approved:
        # An empty comment CodeRabbit leaves after approving the same head
        # (its reply to a command) does not replace the approval.
        candidates = [c for c in candidates if not (c[2] == "COMMENTED" and not c[1].strip() and c[0] >= min(approved))]
    if not candidates:
        blockers = provider_blockers(provider, comments, statuses)
        return Review(head, base, False, False, 0, ",".join(blockers) or "review-not-completed")
    reviewed_at, body, state = max(candidates, key=lambda item: item[0])
    blockers = provider_blockers(provider, comments, statuses, reviewed_at=reviewed_at.isoformat())
    if blockers or PARTIAL.search(body):
        return Review(head, base, False, False, 0, ",".join(blockers) or "partial-review")
    if state == "CHANGES_REQUESTED":
        return Review(head, base, True, False, 1, "changes-requested")
    if state not in {"APPROVED", "COMMENTED"}:
        return Review(head, base, False, False, 0, "review-not-completed")
    if provider == "coderabbit":
        findings = coderabbit_findings(body)
        files = coderabbit_files(body)
        if files is None and state == "APPROVED" and findings is None and not body.strip():
            # Short approval: no findings and no file list of its own. Accept
            # only if the CodeRabbit summary comment is bound to this exact head
            # and reports no actionable comments, and count as covered only the
            # files an earlier full review listed and the head has not touched.
            summary = coderabbit_head_bound(comments, authors, head, cutoff)
            if summary is None:
                return Review(head, base, False, False, 0, "unknown-review-format")
            carried = prior_coverage(reviews, authors, head, expected_paths, paths_since)
            # A clean re-review of this head leaves no review, only its summary.
            listed = coderabbit_files(summary)
            if listed:
                carried |= listed[0] | listed[1]
            return Review(head, base, True, set(expected_paths) <= carried, 0)
        if findings is None or files is None:
            return Review(head, base, False, False, 0, "unknown-review-format")
        # Path-filtered files were excluded by the provider on purpose, and say so.
        return Review(head, base, True, set(expected_paths) <= files[0] | files[1], findings)
    current = current_qodo_section(body)
    no_findings = re.search(r"(?im)^\s*[*_✅ ]*no (?:issues|findings|problems) (?:were )?(?:found|detected|identified)[*_!. ]*\s*$", current)
    if not no_findings:
        return Review(head, base, False, False, 0, "findings-not-cleared")
    return Review(head, base, True, listed_paths(current, expected_paths), 0)
