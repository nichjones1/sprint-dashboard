#!/usr/bin/env python3
"""Collect full-year data for the year-end summary page.

Usage: python3 year_summary.py [year]   -> year_summary_data.json
GitHub: merged PRs, reviews, closed issues, releases, first-time contributors per org.
Jira:   resolved issues in the configured project(s) when config.json has jira_token.
"""
import base64
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import date, timedelta

from fetch_data import BOT_AUTHORS, SSL_CTX, load_config

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(SCRIPT_DIR, "year_summary_data.json")

GH_ORGS = {"Podman Desktop": ("podman-desktop", "podman-desktop"), "Kaiden": ("openkaiden", "kaiden")}
JIRA_BASE = "https://redhat.atlassian.net"  # issues.redhat.com moved to Atlassian Cloud
JIRA_PROJECTS = {"Red Hat build of Podman Desktop": "RHDESK"}


def is_bot(login):
    return not login or login in BOT_AUTHORS or login.endswith("[bot]") or login.endswith("-bot")


def gql(token, query, variables=None, tries=4):
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    for attempt in range(tries):
        req = urllib.request.Request("https://api.github.com/graphql", data=body, method="POST")
        req.add_header("Authorization", f"bearer {token}")
        req.add_header("User-Agent", "sprint-dashboard")
        try:
            with urllib.request.urlopen(req, context=SSL_CTX, timeout=60) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (502, 503, 504, 403) and attempt < tries - 1:
                time.sleep(5 * (attempt + 1))
                continue
            raise
        if "errors" in data and not data.get("data"):
            if attempt < tries - 1:
                time.sleep(5 * (attempt + 1))
                continue
            raise RuntimeError(data["errors"])
        return data["data"]


PR_SEARCH = """
query($q: String!, $cursor: String) {
  search(query: $q, type: ISSUE, first: 50, after: $cursor) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest {
      number title url createdAt mergedAt additions deletions
      repository { name }
      author { login avatarUrl }
      labels(first: 15) { nodes { name } }
      reviews(first: 40) { nodes { state author { login } } }
    } }
  }
}"""

COUNT = """query($q: String!) { search(query: $q, type: ISSUE, first: 1) { issueCount } }"""


def windows(year, days=10):
    d = date(year, 1, 1)
    end = min(date(year, 12, 31), date.today())
    while d <= end:
        e = min(d + timedelta(days=days - 1), end)
        yield d, e
        d = e + timedelta(days=1)


def fetch_merged_prs(token, org, year):
    prs = []
    for a, b in windows(year):
        q = f"org:{org} is:pr is:merged merged:{a}..{b}"
        cursor = None
        while True:
            res = gql(token, PR_SEARCH, {"q": q, "cursor": cursor})["search"]
            if res["issueCount"] > 1000:
                print(f"  WARNING {q} has {res['issueCount']} results (>1000 cap)", file=sys.stderr)
            prs += [n for n in res["nodes"] if n]
            if not res["pageInfo"]["hasNextPage"]:
                break
            cursor = res["pageInfo"]["endCursor"]
        print(f"  {org} {a}..{b}: {len(prs)} PRs so far")
    return prs


def count(token, q):
    return gql(token, COUNT, {"q": q})["search"]["issueCount"]


def first_timers(token, org, logins, year):
    """Authors with no merged PR in the org before this year."""
    out, logins = [], sorted(logins)
    for i in range(0, len(logins), 20):
        chunk = logins[i:i + 20]
        parts = [
            f'a{j}: search(query: "org:{org} is:pr is:merged author:{l} merged:<{year}-01-01", type: ISSUE, first: 1) {{ issueCount }}'
            for j, l in enumerate(chunk)
        ]
        data = gql(token, "query {" + "\n".join(parts) + "}")
        out += [l for j, l in enumerate(chunk) if data[f"a{j}"]["issueCount"] == 0]
    return out


RELEASES = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    stargazerCount forkCount
    releases(first: 60, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { name tagName publishedAt url isPrerelease description }
    }
  }
}"""


def summarize_org(token, label, org, main_repo, year):
    print(f"[{label}] merged PRs...")
    prs = fetch_merged_prs(token, org, year)
    human = [p for p in prs if not is_bot((p["author"] or {}).get("login"))]

    by_month = Counter(p["mergedAt"][:7] for p in human)
    authors = Counter(p["author"]["login"] for p in human)
    avatars = {p["author"]["login"]: p["author"]["avatarUrl"] for p in human}
    repos = Counter(p["repository"]["name"] for p in human)
    reviewers, review_count = Counter(), 0
    for p in human:
        seen = set()
        for r in p["reviews"]["nodes"]:
            l = (r["author"] or {}).get("login")
            if l and not is_bot(l) and l != p["author"]["login"] and r["state"] in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED"):
                review_count += 1
                seen.add(l)
        reviewers.update(seen)
    hours = sorted(
        (date.fromisoformat(p["mergedAt"][:10]) - date.fromisoformat(p["createdAt"][:10])).days for p in human
    )
    median_days = hours[len(hours) // 2] if hours else None
    kinds = Counter()
    for p in human:
        t = p["title"].split(":")[0].split("(")[0].strip().lower()
        kinds[t if t in ("feat", "fix", "docs", "chore", "test", "refactor", "ci", "perf") else "other"] += 1
    biggest = sorted(human, key=lambda p: -(p["additions"] + p["deletions"]))[:5]

    print(f"[{label}] issues, releases, first-time contributors...")
    issues_by_month = {}
    for m in range(1, 13):
        start = date(year, m, 1)
        if start > date.today():
            break
        end = (date(year + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
        issues_by_month[start.strftime("%Y-%m")] = count(token, f"org:{org} is:issue is:closed reason:completed closed:{start}..{end}")
    issues_opened = count(token, f"org:{org} is:issue created:{year}-01-01..{year}-12-31")
    closed_q = f"org:{org} is:issue is:closed reason:completed closed:{year}-01-01..{year}-12-31"
    # Prefer GitHub issue types; fall back to labels for orgs that don't use them.
    bugs_closed = count(token, f"{closed_q} type:Bug") or count(token, f"{closed_q} label:bug")
    features_closed = count(token, f"{closed_q} type:Feature") or count(token, f'{closed_q} label:feature,enhancement')

    rel = gql(token, RELEASES, {"owner": org, "name": main_repo})["repository"]
    releases = [
        {k: r[k] for k in ("name", "tagName", "publishedAt", "url", "isPrerelease")} | {"description": r["description"] or ""}
        for r in rel["releases"]["nodes"]
        if r["publishedAt"] and r["publishedAt"].startswith(str(year))
    ]
    newcomers = first_timers(token, org, authors.keys(), year)

    return {
        "org": org,
        "main_repo": main_repo,
        "stars": rel["stargazerCount"],
        "forks": rel["forkCount"],
        "merged_prs": len(human),
        "merged_prs_incl_bots": len(prs),
        "merged_by_month": dict(sorted(by_month.items())),
        "lines_added": sum(p["additions"] for p in human),
        "lines_deleted": sum(p["deletions"] for p in human),
        "contributors": len(authors),
        "first_time_contributors": sorted(newcomers),
        "top_contributors": [{"login": l, "prs": n, "avatar": avatars[l]} for l, n in authors.most_common(25)],
        "top_reviewers": [{"login": l, "prs_reviewed": n} for l, n in reviewers.most_common(15)],
        "reviews": review_count,
        "repos": dict(repos.most_common(15)),
        "pr_types": dict(kinds.most_common()),
        "median_days_to_merge": median_days,
        "biggest_prs": [{"title": p["title"], "url": p["url"], "author": p["author"]["login"],
                         "lines": p["additions"] + p["deletions"]} for p in biggest],
        "issues_closed_by_month": issues_by_month,
        "issues_closed": sum(issues_by_month.values()),
        "issues_opened": issues_opened,
        "bugs_closed": bugs_closed,
        "features_closed": features_closed,
        "releases": releases,
    }


def jira_auth(cfg):
    """Atlassian Cloud API tokens use basic auth with the account email."""
    raw = f"{cfg['jira_email']}:{cfg['jira_token']}".encode()
    return "Basic " + base64.b64encode(raw).decode()


def jira_get(auth, path, params=None):
    qs = "?" + urllib.parse.urlencode(params) if params else ""
    req = urllib.request.Request(f"{JIRA_BASE}{path}{qs}")
    req.add_header("Authorization", auth)
    req.add_header("Accept", "application/json")
    with urllib.request.urlopen(req, context=SSL_CTX, timeout=60) as r:
        return json.loads(r.read())


def jira_search(auth, jql, fields):
    """Paginate Cloud's /search/jql endpoint (token-based paging)."""
    issues, token = [], None
    while True:
        params = {"jql": jql, "fields": fields, "maxResults": 100}
        if token:
            params["nextPageToken"] = token
        data = jira_get(auth, "/rest/api/3/search/jql", params)
        issues += data.get("issues", [])
        token = data.get("nextPageToken")
        if data.get("isLast", True) or not token:
            return issues


def summarize_jira(auth, key, year):
    fields = "summary,issuetype,status,resolution,resolutiondate,created,priority,assignee,components,fixVersions,labels"
    rng = f'"{year}-01-01" AND resolved <= "{year}-12-31 23:59"'
    resolved = jira_search(auth, f"project = {key} AND resolved >= {rng} ORDER BY resolved ASC", fields)
    created_count = len(jira_search(auth, f'project = {key} AND created >= "{year}-01-01" AND created <= "{year}-12-31 23:59"', "key"))
    done = [i for i in resolved if (i["fields"].get("resolution") or {}).get("name") in ("Done", "Fixed", "Completed", "Resolved", None)]
    f = lambda i, k: i["fields"].get(k)
    by_month = Counter(f(i, "resolutiondate")[:7] for i in done if f(i, "resolutiondate"))
    types = Counter((f(i, "issuetype") or {}).get("name") for i in done)
    comps = Counter(c["name"] for i in done for c in (f(i, "components") or []))
    versions = Counter(v["name"] for i in done for v in (f(i, "fixVersions") or []))
    assignees = Counter((f(i, "assignee") or {}).get("displayName") for i in done if f(i, "assignee"))
    epics = [{"key": i["key"], "summary": f(i, "summary"), "resolved": f(i, "resolutiondate"),
              "url": f"{JIRA_BASE}/browse/{i['key']}"} for i in done if (f(i, "issuetype") or {}).get("name") in ("Epic", "Feature", "Outcome")]
    return {
        "project": key,
        "resolved": len(done),
        "resolved_all_resolutions": len(resolved),
        "created": created_count,
        "resolved_by_month": dict(sorted(by_month.items())),
        "by_type": dict(types.most_common()),
        "by_component": dict(comps.most_common(12)),
        "fix_versions": dict(versions.most_common(20)),
        "contributors": len(assignees),
        "top_assignees": dict(assignees.most_common(15)),
        "epics_completed": epics,
    }


def main():
    year = int(sys.argv[1]) if len(sys.argv) > 1 else date.today().year
    cfg = load_config()
    out = json.load(open(OUT)) if os.path.exists(OUT) else {}
    out.update({"year": year, "generated_at": date.today().isoformat()})
    out.setdefault("github", {})
    out.setdefault("jira", {})

    only = os.environ.get("ONLY")  # e.g. ONLY=jira to skip GitHub
    if only in (None, "github"):
        for label, (org, repo) in GH_ORGS.items():
            out["github"][label] = summarize_org(cfg["github_token"], label, org, repo, year)
            json.dump(out, open(OUT, "w"), indent=2)
    if only in (None, "jira"):
        if cfg.get("jira_token") and cfg.get("jira_email"):
            auth = jira_auth(cfg)
            for label, key in JIRA_PROJECTS.items():
                print(f"[{label}] Jira {key}...")
                out["jira"][label] = summarize_jira(auth, key, year)
        else:
            print("Need jira_token and jira_email in config.json; skipping Jira")
    json.dump(out, open(OUT, "w"), indent=2)
    print(f"Wrote {OUT}")


if __name__ == "__main__":
    main()
