# Claude Code instructions for Aelys

Follow [AGENTS.md](AGENTS.md) for repository architecture, security, scope,
and implementation rules. Follow
[docs/GIT_WORKFLOW.md](docs/GIT_WORKFLOW.md) for branch ownership, atomic
Conventional Commits, validation before commits, staging, and pull requests.

Preserve other agents' working-tree changes. Keep full Claude/Codex sessions and
credentials local to the Mac runtime. Never bypass policy, sandbox, provenance,
or fail-closed vendor-execution gates.

When code in this repository is implemented and verified (tests, lint, typecheck,
and review), merge and push it to `origin/main` by default instead of leaving
finished work on an unmerged branch (unless the user explicitly asks to hold on
a branch/PR). Never force-push `main`.

## macOS apps

Keep exactly two Aelys apps on this Mac: the production app at
`~/Applications/Aelys.app` (installed only from fresh `main` with
`scripts/build-mac-app.sh --install`) and one dev/test app. Never leave extra
`Aelys*.app` copies or backups in worktrees (`target/release/bundle`,
`output/app-backups`); move stale ones to the Trash after a build.
