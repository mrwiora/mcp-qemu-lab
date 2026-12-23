# Releasing mcp-qemu-lab

One tag publishes everything: `.github/workflows/release.yml` builds the package, publishes it
to PyPI (trusted publishing, no token), creates the GitHub release and, if enabled, updates the
MCP registry entry. Claude Code plugin users and pi users get updates from the repository
itself.

## One-time setup

1. **GitHub:** push the repository to `github.com/mrwiora/mcp-qemu-lab` (public). In
   *Settings → Environments* create an environment named `pypi` (optionally with yourself as
   required reviewer, so every PyPI upload needs a click).
2. **PyPI:** create an account at pypi.org with 2FA. Under *Your account → Publishing → Add a
   new pending publisher* enter: PyPI project `mcp-qemu-lab`, owner `mrwiora`, repository
   `mcp-qemu-lab`, workflow `release.yml`, environment `pypi`. The first release creates the
   project; no API token is stored anywhere.
3. **MCP registry (optional):** set the repository variable `MCP_REGISTRY_PUBLISH=true`
   (*Settings → Secrets and variables → Actions → Variables*). The release job then runs
   `mcp-publisher` with GitHub OIDC for `io.github.mrwiora/mcp-qemu-lab`. The registry checks
   ownership through the `mcp-name:` line in the README, which PyPI shows as the project page.
4. **npm (optional, for the pi.dev package gallery):** `npm login`, then `npm publish` from the
   repository root publishes the skill-only pi package `pi-qemu-lab`. Without it, pi users
   install the skill with `pi install git:github.com/mrwiora/mcp-qemu-lab`.

## Every release

1. Bump the version in all four places (a unit test fails if they differ):
   `mcp_qemu_lab/__init__.py`, `package.json`, `plugins/qemu-lab/.claude-plugin/plugin.json`,
   `server.json` (both `version` fields).
2. Regenerate the committed skills if tools changed (a unit test tells you):
   `qemu-lab skill --agent claude > plugins/qemu-lab/skills/qemu-lab/SKILL.md` and
   `qemu-lab skill --agent pi > pi/skills/qemu-lab/SKILL.md`.
3. Add a section to `CHANGELOG.md` (the release notes are taken from it).
4. Run the checks locally: `pytest`, `ruff check .`, `claude plugin validate --strict
   plugins/qemu-lab`, and with KVM `pytest -m integration` plus `python tests/acceptance.py`.
5. Commit, then tag and push: `git tag v0.1.1 && git push && git push --tags`.
6. Watch the *Release* workflow; approve the `pypi` environment if you configured reviewers.
7. Check: `pipx install --force mcp-qemu-lab` in a clean shell, `qemu-lab doctor`, and for the
   registry `curl "https://registry.modelcontextprotocol.io/v0.1/servers?search=mcp-qemu-lab"`.

## Distribution channels

| Channel | What users run | Updated by |
|---|---|---|
| PyPI | `pipx install mcp-qemu-lab`, then `qemu-lab integration install claude` / `pi` | tag → release workflow |
| Claude Code plugin marketplace | `claude plugin marketplace add mrwiora/mcp-qemu-lab`, `claude plugin install qemu-lab@mcp-qemu-lab` | push to the default branch (bump `plugin.json` version) |
| Anthropic plugin directory (optional) | listed in Claude's directory | submit at claude.ai/directory/manage after `claude plugin validate --profile directory --strict plugins/qemu-lab`; each version is reviewed |
| pi | `pi install git:github.com/mrwiora/mcp-qemu-lab` or `npm:pi-qemu-lab` | push / `npm publish` |
| MCP registry | discovery by MCP clients and directories | release workflow (optional) or `mcp-publisher publish` |

## Claude plugin directory (Anthropic review)

Requirements: a paid claude.ai plan (Pro, Max, Ultra, Team or Enterprise; on Team/Enterprise
an Owner submits), the repository on GitHub and your GitHub account connected on claude.ai
with push access. The repository must be public before the plugin is published.

1. Check locally: `claude plugin validate --profile directory --strict plugins/qemu-lab`. The
   only remaining warning is the missing icon (`plugins/qemu-lab/.claude-plugin/icon.png`,
   square, 512-2048 px, under 2 MB, plus `"icon"` in `plugin.json`); the first icon you submit
   becomes the permanent listing icon.
2. Push, then open https://claude.ai/directory/manage → **Submit new** → **Plugin bundle**.
3. **Source:** `mrwiora/mcp-qemu-lab`, plugin path `plugins/qemu-lab`, branch `main` (or a
   release tag). **Validate**, fix blocking findings, push, **Re-validate**.
4. **Listing details** come from `plugin.json` and `plugins/qemu-lab/README.md`.
5. **Data handling:** no personal data read or stored; no data sent to services (everything runs
   locally); VM state is kept only while VMs exist (minutes to hours) and test records for 14
   days; not intended for people under 18.
6. **Compliance:** contact email and the four acknowledgements.
7. **Review and submit:** updates via "GitHub push webhook". After approval, **Publish**
   (or enable auto-publish).

Every later version needs a higher `version` in `plugin.json` (the version test keeps the four
files in step) and is scanned again; the listing keeps the last published version meanwhile.
Users then find the plugin through `/plugin directory` in Claude Code or the plugins page on
claude.ai; it loads in Claude Code only (the MCP server is a local command, which claude.ai
chat ignores).
