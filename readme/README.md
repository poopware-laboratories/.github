# Organization profile README

`profile/README.md` is generated. Don't edit it by hand; the next run overwrites it.

| File | What it holds |
|---|---|
| `template.md` | The hand-written prose, with `{{ placeholders }}` for generated parts |
| `config.toml` | What GitHub can't know: emoji, taglines, blurbs, divisions, member order |
| `generate.py` | Fetches repos and members from GitHub and fills the template (stdlib only) |

The `Update profile README` workflow runs every 6 hours, on demand, and on every
push that touches this folder. It commits only when the output changes.

**Picked up on their own:** new, renamed, archived or deleted repos; descriptions,
languages, licenses, releases, stars; security policies; issues labelled
`good first issue` or `help wanted`; members joining, leaving or changing username.
A new repo lands in "Fresh From the Lab" until someone adds it to a division.

**Private members:** the workflow's built-in token can only see public org
members, so it also lists the IDs in `[members].fallback`. To have membership
come entirely from GitHub, add a repository secret `ORG_READ_TOKEN`: a classic
token with `read:org`, or a fine-grained one with organization *Members: read*.

Run it locally (uses your `gh` login):

```sh
python3 readme/generate.py          # rewrite profile/README.md
python3 readme/generate.py --check  # exit 1 if it is stale
```

Find a user's ID with `gh api users/<login> --jq .id`, a repo's with
`gh api repos/poopware-laboratories/<repo> --jq .id`.
