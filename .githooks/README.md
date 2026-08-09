# autoswe git hooks (committed, opt-in)

Enable per-checkout once:

```
git config core.hooksPath .githooks
```

## Repo layout

- `sddcinfo/autoswe-private.git` - active dev (the loop, source-index, monitor,
  sddc-rebuild scenarios). Default `origin` on operator checkouts.
- `sddcinfo/autoswe.git` - release-only (main + release/\*). Default `public`.

## `pre-push`

Blocks pushing dev/non-release refs to the **public** release repo
(`sddcinfo/autoswe.git`). Installed 2026-05-22 alongside the auto-sre
equivalent after NVFP4 dev recipes were accidentally pushed to the public
auto-sre release repo.

Bypass for an intentional public push: `git push --no-verify <remote> <refs>`.
