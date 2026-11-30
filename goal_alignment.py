#!/usr/bin/env python3
"""Map sprint items and PRs to the strategic goals defined in strategy.json.

Called from fetch_data.py on every refresh. Can also be run on its own to
re-apply edited rules to the existing sprint_data.json without refetching:

    python3 goal_alignment.py            # rewrite sprint_data.json in place
    python3 goal_alignment.py --report   # print match stats + unmapped titles
"""
import json
import os
import re
import sys
from collections import Counter

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STRATEGY_PATH = os.path.join(SCRIPT_DIR, "strategy.json")
DATA_PATH = os.path.join(SCRIPT_DIR, "sprint_data.json")

# Order in which rule tiers are tried. The first tier that matches wins.
#   override -> project field -> bot -> strong sustaining -> workstream title
#   -> workstream repo/domain/sprint-goal -> weak sustaining -> unmapped
SUSTAINING = "sustaining"
UNMAPPED = "unmapped"
OUT_OF_SCOPE = "out_of_scope"


def item_key(project, rec):
    """Stable key shared with index.html: URL, or a draft-item fallback."""
    return rec.get("url") or f"draft:{project}:{rec.get('title') or ''}"


def load_strategy(path=STRATEGY_PATH):
    with open(path) as f:
        return json.load(f)


def _rx(patterns):
    return [re.compile(p, re.IGNORECASE) for p in patterns or []]


class Classifier:
    def __init__(self, strategy, bot_authors=()):
        self.strategy = strategy
        self.scope = set(strategy.get("scope_projects") or [])
        self.bots = {b.lower() for b in bot_authors}
        self.overrides = strategy.get("overrides") or {}

        self.ws_goal = {}
        goals = sorted(strategy["goals"], key=lambda g: g.get("match_priority", 99))
        self.title_rules, self.attr_rules = [], []
        for g in goals:
            for ws in g["workstreams"]:
                self.ws_goal[ws["id"]] = g["id"]
                m = ws.get("match") or {}
                for rx in _rx(m.get("patterns")):
                    self.title_rules.append((ws["id"], rx))
                self.attr_rules.append((
                    ws["id"],
                    set(m.get("repos") or []),
                    set(m.get("domains") or []),
                    set(m.get("sprint_goals") or []),
                ))
        self.goal_titles = {g["id"]: g for g in strategy["goals"]}

        s = strategy.get("sustaining") or {}
        self.strong = _rx(s.get("strong_patterns"))
        self.weak = _rx(s.get("weak_patterns"))
        self.sus_goals = set(s.get("sprint_goals") or [])
        self.sus_repos = set(s.get("repos") or [])

    def _target(self, value):
        """Resolve an override/field value to (goal, workstream)."""
        if value in (SUSTAINING, UNMAPPED):
            return value, None
        if value in self.ws_goal:
            return self.ws_goal[value], value
        for gid, g in self.goal_titles.items():
            if value == gid or value.lower() == g["title"].lower() or value.startswith(gid):
                return gid, None
        return None

    def classify(self, project, rec):
        """Return (bucket, workstream_id, how). bucket is a goal id or a fixed bucket."""
        title = rec.get("title") or ""
        key = item_key(project, rec)

        if key in self.overrides:
            t = self._target(self.overrides[key])
            if t:
                return t[0], t[1], "manual override"

        if project not in self.scope:
            return OUT_OF_SCOPE, None, "project has no goals in the PM decks"

        field = rec.get("strategic_goal")
        if field:
            t = self._target(field)
            if t:
                return t[0], t[1], f"project field: {field}"

        author = (rec.get("author") or "").lower()
        if author and (author in self.bots or author.endswith("[bot]")):
            return SUSTAINING, None, f"bot author: {rec.get('author')}"

        if rec.get("repo") in self.sus_repos:
            return SUSTAINING, None, f"repo: {rec.get('repo')}"
        for rx in self.strong:
            m = rx.search(title)
            if m:
                return SUSTAINING, None, f"title: “{m.group(0).strip()}”"

        for ws, rx in self.title_rules:
            m = rx.search(title)
            if m:
                return self.ws_goal[ws], ws, f"title: “{m.group(0).strip()}”"

        repo, domain, sgoal = rec.get("repo"), rec.get("domain"), rec.get("goal")
        for ws, repos, domains, sgoals in self.attr_rules:
            if repo and repo in repos:
                return self.ws_goal[ws], ws, f"repo: {repo}"
            if domain and domain in domains:
                return self.ws_goal[ws], ws, f"domain: {domain}"
            if sgoal and sgoal in sgoals:
                return self.ws_goal[ws], ws, f"sprint goal: {sgoal}"

        for rx in self.weak:
            m = rx.search(title)
            if m:
                return SUSTAINING, None, f"title: “{m.group(0).strip()}”"
        if sgoal and sgoal in self.sus_goals:
            return SUSTAINING, None, f"sprint goal: {sgoal}"

        return UNMAPPED, None, "no rule matched"


def build_strategy_section(data, strategy, bot_authors=()):
    """Return the 'strategy' block for sprint_data.json.

    Holds goal/workstream metadata plus a compact assignment map
    {key: [bucket, workstream, how]}. Item and PR details stay where they
    already live (sprints[].items / pr_metrics.sprints[].prs); the dashboard
    joins on item_key().
    """
    clf = Classifier(strategy, bot_authors)
    assignments = {}

    def put(pn, rec):
        key = item_key(pn, rec)
        result = list(clf.classify(pn, rec))
        # The same issue can sit on several project boards; an in-scope
        # classification must not be overwritten by an out-of-scope one.
        if result[0] == OUT_OF_SCOPE and key in assignments:
            return
        assignments[key] = result

    for pn, proj in data.get("projects", {}).items():
        for s in proj.get("sprints", {}).values():
            for it in s.get("items") or s.get("items_live") or []:
                put(pn, it)
        for s in proj.get("pr_metrics", {}).get("sprints", {}).values():
            for pr in s.get("prs") or []:
                put(pn, pr)
        for it in proj.get("offboard_issues") or []:
            put(pn, it)

    goals = [
        {
            "id": g["id"],
            "title": g["title"],
            "summary": g.get("summary", ""),
            "workstreams": [
                {k: ws[k] for k in ("id", "area", "title", "horizon", "roadmap") if k in ws}
                for ws in g["workstreams"]
            ],
        }
        for g in strategy["goals"]
    ]
    sus = strategy.get("sustaining") or {}
    return {
        "period": strategy.get("period"),
        "scope_projects": strategy.get("scope_projects") or [],
        "goals": goals,
        "buckets": {
            SUSTAINING: {"title": sus.get("title", "Sustaining work"), "summary": sus.get("summary", "")},
            UNMAPPED: {"title": "Not mapped to a goal", "summary": "Feature or other work that no rule matched. Review these and add rules or overrides in strategy.json."},
            OUT_OF_SCOPE: {"title": "Projects without PM goals", "summary": "Work in projects that the shared roadmap decks don't cover yet."},
        },
        "assignments": assignments,
    }


def _report(section):
    a = section["assignments"]
    by_bucket = Counter(v[0] for v in a.values())
    by_ws = Counter(v[1] for v in a.values() if v[1])
    print(f"{len(a)} items/PRs classified")
    for b, n in by_bucket.most_common():
        print(f"  {b:14} {n}")
    print("\nBy workstream:")
    for ws, n in by_ws.most_common():
        print(f"  {ws:18} {n}")


def main():
    strategy = load_strategy()
    with open(DATA_PATH) as f:
        data = json.load(f)
    try:
        from fetch_data import BOT_AUTHORS
    except Exception:
        BOT_AUTHORS = ()
    section = build_strategy_section(data, strategy, BOT_AUTHORS)
    if "--report" in sys.argv:
        _report(section)
        clf = Classifier(strategy, BOT_AUTHORS)
        print("\nUnmapped titles:")
        seen = set()
        for pn, proj in data["projects"].items():
            recs = [i for s in proj["sprints"].values() for i in (s.get("items") or s.get("items_live") or [])]
            recs += [p for s in proj["pr_metrics"]["sprints"].values() for p in (s.get("prs") or [])]
            for r in recs:
                k = item_key(pn, r)
                if k in seen:
                    continue
                seen.add(k)
                if clf.classify(pn, r)[0] == UNMAPPED:
                    print(f"  {r.get('repo')}: {r.get('title')}")
        return
    data["strategy"] = section
    with open(DATA_PATH, "w") as f:
        json.dump(data, f, indent=2)
    print(f"Strategy section written to {DATA_PATH}")
    _report(section)


if __name__ == "__main__":
    main()
