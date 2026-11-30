#!/usr/bin/env python3
"""Collect open PRs that are approved but not merged in a GitHub repo.

Usage: GITHUB_TOKEN=... python3 approved_unmerged_prs.py [owner/repo] [--out prefix]
Writes <prefix>.json and <prefix>.csv (default prefix: approved_unmerged_prs).
"""
import csv
import json
import os
import sys
import urllib.request
import ssl
from datetime import datetime, timezone

try:
    import certifi
    SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    SSL_CTX = ssl.create_default_context()

QUERY = """
query($q: String!, $cursor: String) {
  search(query: $q, type: ISSUE, first: 50, after: $cursor) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        number title url isDraft createdAt updatedAt
        author { login }
        baseRefName headRefName
        additions deletions changedFiles
        mergeable mergeStateStatus reviewDecision
        labels(first: 20) { nodes { name } }
        reviewRequests(first: 20) { nodes { requestedReviewer { ... on User { login } } } }
        reviews(last: 50) { nodes { state submittedAt author { login } } }
        commits(last: 1) { nodes { commit { committedDate statusCheckRollup { state } } } }
        comments { totalCount }
      }
    }
  }
}
"""


def gql(token, variables):
    req = urllib.request.Request(
        "https://api.github.com/graphql",
        data=json.dumps({"query": QUERY, "variables": variables}).encode(),
        method="POST",
    )
    req.add_header("Authorization", f"bearer {token}")
    req.add_header("User-Agent", "sprint-dashboard")
    with urllib.request.urlopen(req, context=SSL_CTX) as resp:
        data = json.loads(resp.read())
    if "errors" in data:
        raise RuntimeError(data["errors"])
    return data["data"]


def days_since(ts, now):
    if not ts:
        return None
    return round((now - datetime.fromisoformat(ts.replace("Z", "+00:00"))).total_seconds() / 86400, 1)


def fetch_approved_unmerged(token, repo, now=None):
    """Return open PRs in owner/repo whose review decision is APPROVED, oldest approval first."""
    now = now or datetime.now(timezone.utc)
    q = f"repo:{repo} is:pr is:open review:approved"
    rows, cursor = [], None
    while True:
        res = gql(token, {"q": q, "cursor": cursor})["search"]
        for pr in res["nodes"]:
            if not pr:
                continue
            # Latest review state per reviewer
            latest = {}
            for r in pr["reviews"]["nodes"]:
                if r["author"] and r["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                    latest[r["author"]["login"]] = r
            approvals = [r for r in latest.values() if r["state"] == "APPROVED"]
            changes_req = [l for l, r in latest.items() if r["state"] == "CHANGES_REQUESTED"]
            first_approval = min((r["submittedAt"] for r in approvals), default=None)
            last_approval = max((r["submittedAt"] for r in approvals), default=None)
            commit = pr["commits"]["nodes"][0]["commit"] if pr["commits"]["nodes"] else {}
            rollup = commit.get("statusCheckRollup") or {}
            last_commit = commit.get("committedDate")
            rows.append({
                "repo": repo.split("/")[-1],
                "number": pr["number"],
                "title": pr["title"],
                "url": pr["url"],
                "author": (pr["author"] or {}).get("login"),
                "is_draft": pr["isDraft"],
                "base": pr["baseRefName"],
                "created_at": pr["createdAt"],
                "updated_at": pr["updatedAt"],
                "age_days": days_since(pr["createdAt"], now),
                "first_approval_at": first_approval,
                "days_since_first_approval": days_since(first_approval, now),
                "days_since_last_approval": days_since(last_approval, now),
                "approvers": ", ".join(sorted(r["author"]["login"] for r in approvals)),
                "approval_count": len(approvals),
                "changes_requested_by": ", ".join(sorted(changes_req)),
                "pending_review_requests": ", ".join(
                    (n["requestedReviewer"] or {}).get("login") or (n["requestedReviewer"] or {}).get("name") or "?"
                    for n in pr["reviewRequests"]["nodes"]
                ),
                "commits_after_last_approval": bool(last_commit and last_approval and last_commit > last_approval),
                "ci_status": rollup.get("state"),
                "mergeable": pr["mergeable"],
                "merge_state": pr["mergeStateStatus"],
                "labels": ", ".join(l["name"] for l in pr["labels"]["nodes"]),
                "additions": pr["additions"],
                "deletions": pr["deletions"],
                "changed_files": pr["changedFiles"],
                "comments": pr["comments"]["totalCount"],
            })
        if not res["pageInfo"]["hasNextPage"]:
            break
        cursor = res["pageInfo"]["endCursor"]

    rows.sort(key=lambda r: -(r["days_since_first_approval"] or 0))
    return rows


def main():
    args = sys.argv[1:]
    prefix = "approved_unmerged_prs"
    if "--out" in args:
        i = args.index("--out")
        prefix = args[i + 1]
        del args[i:i + 2]
    repo = args[0] if args else "podman-desktop/podman-desktop"
    token = None
    cfg = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    if os.path.exists(cfg):
        token = json.load(open(cfg)).get("github_token")
    token = token or os.environ.get("GITHUB_TOKEN")
    if not token:
        sys.exit("No GitHub token in config.json or GITHUB_TOKEN")

    now = datetime.now(timezone.utc)
    rows = fetch_approved_unmerged(token, repo, now)
    with open(f"{prefix}.json", "w") as f:
        json.dump({"repo": repo, "generated_at": now.isoformat(), "count": len(rows), "prs": rows}, f, indent=2)
    if rows:
        with open(f"{prefix}.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    print(f"{len(rows)} approved, unmerged PRs in {repo} -> {prefix}.json / {prefix}.csv")


if __name__ == "__main__":
    main()
