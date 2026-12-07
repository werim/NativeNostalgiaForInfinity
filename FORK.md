# Working in this fork

`werim/NativeNostalgiaForInfinity` is the repo we change day to day. Upstream is [iterativv/NostalgiaForInfinity](https://github.com/iterativv/NostalgiaForInfinity). Land changes only through a pull request into `main`. Sencer or an Audit APPROVE merges. Do not merge your own PR, and do not push to `main`.

## What Native is

Upstream is the NostalgiaForInfinity strategy set for Freqtrade. This fork keeps that tree and adds an opt-in Binance USDT-M futures hard stop beside X8, without changing X8's default stop behaviour.

`NostalgiaForInfinityX8` stays the upstream class. `NostalgiaForInfinityX8Native` is the subclass. The hard stop stays off unless a config sets `native_hard_stop_enable` to true. Presets and `deploy/` are fork configuration and host packaging. They are not part of upstream.

## Branches and pull requests

Create a branch from current `main`. Use a short lowercase hyphenated name that says what the branch changes. Open a pull request into `main`. Keep it draft until it is ready for audit.

Do not push commits onto `main`. Do not force-push `main`. A sync from upstream is also a branch and a pull request.

## How this repo tracks upstream

GitHub records the fork parent. `parent` and `source` are both `iterativv/NostalgiaForInfinity`, default branch `main`.

A local clone of this fork has one remote, `origin`, pointing at `werim/NativeNostalgiaForInfinity`. There is no `upstream` remote until you add one for a sync. Nothing in the checkout automatically pulls upstream.

As of 2026-12-07, fork `main` is `e572f449d68822f61f396c0062e19e00cbaee276`. The merge-base with upstream `main` is `a14d265bb5bb01e680288ba5e1c078e70e9b4ca0`. Upstream `main` was `43622254f4acc758643c518180f35b03fd79547c`: 49 commits on upstream that are not in the fork, and 5 fork commits that are not in upstream. Check again before a sync:

```
git fetch upstream
git rev-list --left-right --count upstream/main...origin/main
```

`main` on GitHub is not a protected branch (`protected` is false, and required status checks are off). The recommendation at the end of this file is not applied.

## Sync upstream

Default is a merge, on a branch, then a pull request. Do not rebase published `main`. Rebase only a feature branch that has not been merged.

Add the remote once:

```
git remote add upstream https://github.com/iterativv/NostalgiaForInfinity.git
```

Then:

```
git fetch upstream
git checkout main
git pull origin main
git checkout -b sync/upstream-YYYYMMDD
git merge upstream/main
```

Fix conflicts, run the unit tests, push the branch, and open a pull request into `main`.

To rebase one unmerged feature branch onto the new fork `main` after that sync PR has merged:

```
git fetch origin
git checkout <feature-branch>
git rebase origin/main
```

### Conflicts

Native-only paths are not in upstream. A merge keeps them. If upstream adds the same path, stop and resolve it in the sync pull request. Do not delete the Native file to make the merge match upstream.

Shared files this fork has already edited will conflict or pick up upstream behaviour. After the merge, keep this fork's refusal to push or deploy from GitHub Actions unless the pull request says why the upstream workflow is safe here. Strategy files that belong to upstream, including `NostalgiaForInfinityX8.py`, follow upstream. Then run `tests/unit/test_NFIX8_native_hard_stop.py`, because `NostalgiaForInfinityX8Native` subclasses X8 and can break without a textual conflict in the subclass file.

Do not commit exchange keys, API passwords, or JWT secrets while resolving a sync.

## Native-only files

These paths are in this fork and absent from upstream `main` at the comparison above:

- `NostalgiaForInfinityX8Native.py`
- `user_data/strategies/NostalgiaForInfinityX8Native.py` (symlink to the file above)
- `configs/exampleconfig-binance-futures-native.json`
- `tests/unit/test_NFIX8_native_hard_stop.py`
- `FORK.md`

Treat later presets and the deploy tree as Native-only too, including `configs/exampleconfig-binance-futures-b60.json` and `deploy/` (such as `deploy/paper/`). They are not on fork `main` until their pull requests merge.

These shared paths differ from upstream and are not Native-only. A sync must look at them:

- `.github/workflows/` (this fork's workflows do not push or deploy)
- `.github/workflows/scripts/download-necessary-exchange-market-data-for-backtests.sh`
- `docker-compose.yml`
- `docker-compose.tests.yml`
- `docker/Dockerfile.custom`
- `docs/technical-architecture/integration-points.md`
- `pyproject.toml`
- `tests/requirements.txt`
- `tools/update_nfx_docker_compose.sh`

`README.md` stays the upstream readme. This file is separate so an upstream sync does not have to rewrite it.

## Recommended branch protection

Not applied. Recommended for `main`:

- Require a pull request before merging. Do not allow direct pushes.
- Require one approving review from Sencer or a designated Audit reviewer. The pull request author does not count as that review.
- Do not let administrators bypass the rule. Bots and other admins can otherwise push to `main`.
- Require the Unit Tests and Changed Files Pre-Commit Check status checks, and require the branch to be up to date.
- Block force pushes and block deletion of `main`.
- Leave merge commits allowed so an upstream sync stays a merge. Leave the pull request as a draft until that review. Drafts stay unmerged.
