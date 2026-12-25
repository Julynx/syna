# Repository instructions for coding agents

## Branch policy

- `main` is the trunk for all new features, bugfixes, releases, and
  documentation. Commit and push ordinary work there.
- `feature/remote-phone-access` is a permanent personal deployment branch for
  Tailscale and remote-phone access. Never merge it into `main`, never delete
  it, and never commit unrelated features or bugfixes to it.
- Rebase `feature/remote-phone-access` onto `main` only when syncing it with
  newer trunk work. That rewrite requires a force-push.
- Do not open a pull request for `feature/remote-phone-access`.
- If a request is ambiguous about which branch to use, default to `main` and
  ask before touching `feature/remote-phone-access`.

## Documentation

- Read `docs/technical_description.md` before planning every set of changes,
  and update it after implementing every set of changes.
