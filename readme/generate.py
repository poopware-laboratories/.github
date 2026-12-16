#!/usr/bin/env python3
"""Write profile/README.md from live GitHub data.

Repositories, members, languages, licenses, releases, security policies and
help-wanted issues come from the GitHub API, so renames, new repositories and
membership changes appear on the next run. readme/config.toml adds what GitHub
cannot know (emoji, blurbs, divisions, ordering) and readme/template.md holds
the hand-written prose.

Usage:
    python3 readme/generate.py            # write profile/README.md
    python3 readme/generate.py --check    # exit 1 if profile/README.md is stale
    python3 readme/generate.py --stdout   # print instead of writing

Token, first found wins: ORG_READ_TOKEN, GITHUB_TOKEN, GH_TOKEN, `gh auth token`.
Standard library only; needs Python 3.11+.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "readme" / "config.toml"
TEMPLATE = ROOT / "readme" / "template.md"
OUTPUT = ROOT / "profile" / "README.md"
API = "https://api.github.com"
HELP_LABELS = ["good first issue", "help wanted"]
PERSONNEL_PER_ROW = 6

REPOS_QUERY = """
query($org: String!, $cursor: String, $labels: [String!]) {
  organization(login: $org) {
    repositories(first: 100, after: $cursor, privacy: PUBLIC,
                 orderBy: {field: NAME, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        databaseId name description url homepageUrl
        isFork isArchived stargazerCount
        primaryLanguage { name }
        licenseInfo { spdxId }
        latestRelease { tagName url }
        isSecurityPolicyEnabled securityPolicyUrl
        parent { nameWithOwner url }
        helpIssues: issues(states: OPEN, labels: $labels) { totalCount }
      }
    }
  }
}
"""

MEMBERS_QUERY = """
query($org: String!, $cursor: String) {
  organization(login: $org) {
    membersWithRole(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { databaseId login name url }
    }
  }
}
"""

ORG_QUERY = """
query($org: String!) {
  organization(login: $org) {
    name login description location createdAt avatarUrl databaseId
  }
}
"""


def warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


# --------------------------------------------------------------------------
# GitHub access


def find_token() -> str:
    for name in ("ORG_READ_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(name):
            return os.environ[name]
    try:
        out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True)
        if out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        pass
    sys.exit("error: no GitHub token. Set GITHUB_TOKEN or log in with `gh auth login`.")


class GitHub:
    def __init__(self, token: str) -> None:
        self.token = token

    def _request(self, method: str, url: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "org-profile-readme-generator",
        })
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp) if resp.status != 204 else None

    def rest(self, path: str):
        return self._request("GET", f"{API}{path}")

    def graphql(self, query: str, **variables) -> dict:
        result = self._request("POST", f"{API}/graphql", {"query": query, "variables": variables})
        if result.get("errors"):
            raise RuntimeError(f"GraphQL error: {result['errors']}")
        return result["data"]

    def paginate(self, query: str, field: str, **variables) -> list[dict]:
        nodes, cursor = [], None
        while True:
            conn = self.graphql(query, cursor=cursor, **variables)["organization"][field]
            nodes += [n for n in conn["nodes"] if n]
            if not conn["pageInfo"]["hasNextPage"]:
                return nodes
            cursor = conn["pageInfo"]["endCursor"]

    def is_org_member(self, org: str) -> bool:
        """True when the token belongs to an active member, who can see private members."""
        try:
            return self.rest(f"/user/memberships/orgs/{org}").get("state") == "active"
        except urllib.error.HTTPError:
            return False  # e.g. the Actions GITHUB_TOKEN, which is not a user


# --------------------------------------------------------------------------
# Data gathering


def load_members(gh: GitHub, org: str, cfg: dict) -> list[dict]:
    if gh.is_org_member(org):
        members = {m["databaseId"]: m for m in gh.paginate(MEMBERS_QUERY, "membersWithRole", org=org)}
        print(f"members: full list from GitHub ({len(members)})", file=sys.stderr)
    else:
        # A token outside the org (such as the Actions GITHUB_TOKEN) can't use
        # membersWithRole and sees only public members, so add the fallback IDs.
        public = gh.rest(f"/orgs/{org}/public_members?per_page=100")
        ids = [u["id"] for u in public] + [i for i in cfg.get("fallback", []) if i not in {u["id"] for u in public}]
        print(f"members: {len(public)} public plus config fallback "
              "(set ORG_READ_TOKEN for the full list)", file=sys.stderr)
        members = {}
        for uid in ids:
            try:
                user = gh.rest(f"/user/{uid}")
            except urllib.error.HTTPError as err:
                warn(f"member {uid}: {err}")
                continue
            members[uid] = {"databaseId": uid, "login": user["login"],
                            "name": user.get("name"), "url": user["html_url"]}

    hidden = set(cfg.get("hidden", []))
    order = {uid: i for i, uid in enumerate(cfg.get("order", []))}
    visible = [m for uid, m in members.items() if uid not in hidden]
    return sorted(visible, key=lambda m: (order.get(m["databaseId"], len(order)), m["login"].lower()))


def select_repos(all_repos: list[dict], cfg: dict) -> tuple[list[tuple[str, list[dict]]], dict]:
    """Return [(division name, [repo, ...]), ...] and each shown repo's config entry."""
    repo_cfg: dict[str, dict] = cfg.get("repo", {})
    rules = cfg.get("repos", {})
    by_id = {r["databaseId"]: r for r in all_repos}
    by_name = {r["name"]: r for r in all_repos}
    cfg_by_id = {c["id"]: c for c in repo_cfg.values() if "id" in c}

    def entry_for(repo: dict) -> dict:
        return cfg_by_id.get(repo["databaseId"]) or repo_cfg.get(repo["name"], {})

    def resolve(key: str) -> dict | None:
        c = repo_cfg.get(key, {})
        if "id" in c:
            return by_id.get(c["id"])
        return by_name.get(key)

    for key, c in repo_cfg.items():
        if resolve(key) is None:
            warn(f"[repo.{key}] matches no public repository (renamed or deleted?)")
        elif "id" not in c:
            warn(f"[repo.{key}] has no id; add `id = {by_name[key]['databaseId']}` "
                 "so a rename is followed")

    def shown(repo: dict) -> bool:
        c = entry_for(repo)
        if c.get("hidden"):
            return False
        if c.get("include"):
            return True
        if repo["name"] in rules.get("exclude_names", []):
            return False
        if repo["isFork"] and not rules.get("include_forks", False):
            return False
        if repo["isArchived"] and not rules.get("include_archived", True):
            return False
        return True

    placed: set[int] = set()
    divisions = []
    for div in cfg.get("divisions", []):
        members = []
        for key in div.get("repos", []):
            repo = resolve(key)
            if repo and shown(repo) and repo["databaseId"] not in placed:
                members.append(repo)
                placed.add(repo["databaseId"])
        if members:
            divisions.append((div["name"], members))

    leftovers = [r for r in all_repos if shown(r) and r["databaseId"] not in placed]
    if leftovers:
        divisions.append((cfg.get("unsorted", {}).get("name", "Unsorted"), leftovers))

    entries = {r["databaseId"]: entry_for(r) for _, rs in divisions for r in rs}
    return divisions, entries


# --------------------------------------------------------------------------
# Rendering


def cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def english_list(items: list[str]) -> str:
    if len(items) <= 2:
        return " and ".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


class Renderer:
    def __init__(self, cfg: dict, org: dict, divisions, entries, members) -> None:
        self.cfg, self.org, self.divisions = cfg, org, divisions
        self.entries, self.members = entries, members
        self.repos = [r for _, rs in divisions for r in rs]

    def name(self, repo: dict) -> str:
        return self.entries[repo["databaseId"]].get("display", repo["name"])

    def emoji(self, repo: dict) -> str:
        return self.entries[repo["databaseId"]].get("emoji", self.cfg.get("unsorted", {}).get("emoji", "🧪"))

    def license(self, repo: dict) -> str:
        override = self.entries[repo["databaseId"]].get("license")
        spdx = override or (repo["licenseInfo"] or {}).get("spdxId")
        return spdx if spdx and spdx != "NOASSERTION" else "—"

    def tagline(self, repo: dict) -> str:
        return (self.entries[repo["databaseId"]].get("tagline")
                or repo["description"] or "No description yet. The lab is working on it.")

    def header_stats(self) -> str:
        created = datetime.fromisoformat(self.org["createdAt"].replace("Z", "+00:00"))
        parts = [
            self.org.get("location"),
            f"Est. {created:%B %Y}",
            f"{len(self.members)} personnel",
            f"{len(self.repos)} projects",
            self.cfg.get("header_extra"),
        ]
        return " &nbsp;·&nbsp; ".join(p for p in parts if p)

    def portfolio_table(self) -> str:
        rows = ["| Product | Division | In one sentence | Built with | License | Latest |",
                "|---|---|---|---|---|---|"]
        for division, repos in self.divisions:
            for r in repos:
                product = f"[**{self.name(r)}**]({r['url']})"
                if r["isArchived"]:
                    product += " *(archived)*"
                rel = r["latestRelease"]
                latest = f"[{rel['tagName']}]({rel['url']})" if rel else "—"
                lang = (r["primaryLanguage"] or {}).get("name", "—")
                rows.append(f"| {product} | {cell(division)} | {cell(self.tagline(r))} "
                            f"| {lang} | {self.license(r)} | {latest} |")
        return "\n".join(rows)

    def product_sections(self) -> str:
        unsorted = self.cfg.get("unsorted", {})
        out = []
        for division, repos in self.divisions:
            out.append(f"### {division}")
            if division == unsorted.get("name") and unsorted.get("note"):
                out.append(f"*{unsorted['note']}*")
            for r in repos:
                out.append(f"#### {self.emoji(r)} {self.name(r)}")
                blurb = self.entries[r["databaseId"]].get("blurb") or r["description"] or self.tagline(r)
                out.append(blurb.strip())
                out.append(self.meta_line(r))
        return "\n\n".join(out)

    def meta_line(self, r: dict) -> str:
        bits = [f"[`{self.org['login']}/{r['name']}`]({r['url']})"]
        if lang := (r["primaryLanguage"] or {}).get("name"):
            bits.append(lang)
        if (lic := self.license(r)) != "—":
            bits.append(lic)
        bits.append(f"★ {r['stargazerCount']}")
        if rel := r["latestRelease"]:
            bits.append(f"latest release [{rel['tagName']}]({rel['url']})")
        if r["homepageUrl"]:
            bits.append(f"[website]({r['homepageUrl']})")
        if r["isFork"] and r["parent"]:
            bits.append(f"fork of [{r['parent']['nameWithOwner']}]({r['parent']['url']})")
        if r["isArchived"]:
            bits.append("archived")
        return "<sub>" + " &nbsp;·&nbsp; ".join(bits) + "</sub>"

    def personnel(self) -> str:
        if not self.members:
            return "*The personnel files are classified.*"
        rows = []
        for i in range(0, len(self.members), PERSONNEL_PER_ROW):
            tds = []
            for m in self.members[i:i + PERSONNEL_PER_ROW]:
                avatar = f"https://avatars.githubusercontent.com/u/{m['databaseId']}?s=128&v=4"
                name = (f"<br><sub>{html.escape(m['name'])}</sub>"
                        if m.get("name") and m["name"] != m["login"] else "")
                tds.append(f'    <td align="center"><a href="{m["url"]}"><img src="{avatar}" '
                           f'width="64" alt=""><br><sub><b>{m["login"]}</b></sub></a>{name}</td>')
            rows.append("  <tr>\n" + "\n".join(tds) + "\n  </tr>")
        return "<table>\n" + "\n".join(rows) + "\n</table>"

    def help_wanted(self) -> str:
        wanted = [r for r in self.repos if r["helpIssues"]["totalCount"] and not r["isArchived"]]
        if not wanted:
            return ("Pick any repository and open a pull request. "
                    "Bring tests. Three times as many as you think.")
        links = [f"[{self.name(r)}]({r['url']}/contribute) ({r['helpIssues']['totalCount']})"
                 for r in wanted]
        return (f"Issues labelled for newcomers are waiting in {english_list(links)}. "
                "Bring tests. Three times as many as you think.")

    def security_policies(self) -> str:
        active = [r for r in self.repos if not r["isArchived"]]
        with_policy = [r for r in active if r["isSecurityPolicyEnabled"]]
        if not with_policy:
            return "Contact a member of Personnel privately instead."
        if len(with_policy) == len(active):
            return "Every repository has a security policy explaining how to report it."
        links = [f"[{self.name(r)}]({r['securityPolicyUrl']})" for r in with_policy]
        verb = "has a security policy" if len(links) == 1 else "each have a security policy"
        return f"{english_list(links)} {verb} explaining how to report it."

    def values(self) -> dict[str, str]:
        return {
            "logo_url": f"https://avatars.githubusercontent.com/u/{self.org['databaseId']}?s=200&v=4",
            "org_name": self.org["name"] or self.org["login"],
            "org_description": self.org.get("description") or "",
            "header_stats": self.header_stats(),
            "portfolio_table": self.portfolio_table(),
            "product_sections": self.product_sections(),
            "personnel": self.personnel(),
            "help_wanted": self.help_wanted(),
            "security_policies": self.security_policies(),
        }


def render_template(template: str, values: dict[str, str]) -> str:
    def sub(match: re.Match) -> str:
        key = match.group(1)
        if key not in values:
            sys.exit(f"error: template uses unknown placeholder {{{{ {key} }}}}")
        return values[key]
    return re.sub(r"\{\{\s*(\w+)\s*\}\}", sub, template)


def build() -> str:
    cfg = tomllib.loads(CONFIG.read_text(encoding="utf-8"))
    org_login = cfg["org"]
    gh = GitHub(find_token())

    org = gh.graphql(ORG_QUERY, org=org_login)["organization"]
    repos = gh.paginate(REPOS_QUERY, "repositories", org=org_login, labels=HELP_LABELS)
    members = load_members(gh, org_login, cfg.get("members", {}))
    divisions, entries = select_repos(repos, cfg)

    body = render_template(TEMPLATE.read_text(encoding="utf-8"),
                           Renderer(cfg, org, divisions, entries, members).values())
    banner = ("<!-- Generated by readme/generate.py from readme/template.md and "
              "readme/config.toml. Edits made here are overwritten; change those files instead. -->\n")
    return banner + body.rstrip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="exit 1 if profile/README.md is out of date")
    mode.add_argument("--stdout", action="store_true", help="print the README instead of writing it")
    args = parser.parse_args()

    readme = build()
    if args.stdout:
        sys.stdout.write(readme)
        return 0
    current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else ""
    if args.check:
        if current != readme:
            print("profile/README.md is out of date; run readme/generate.py", file=sys.stderr)
            return 1
        return 0
    if current == readme:
        print("profile/README.md is up to date", file=sys.stderr)
    else:
        OUTPUT.write_text(readme, encoding="utf-8")
        print("profile/README.md updated", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
