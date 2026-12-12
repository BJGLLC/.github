`review-verdict` turns Codex's advisory PR review into one deterministic commit status (`review-verdict`), a required merge check on the gated repos (since 2026-09-28).
Public on purpose: reusable workflows must be readable by every BJGLLC repo; nothing secret lives here.
Spec: `claude-dotfiles/docs/superpowers/specs/2026-09-26-review-system-v4-design.md` §6.

**The gate asks Codex on every push** (SSSF-25, 2026-09-28; this reverses R32, "the gate never comments"). On `pull_request` `synchronize` it posts one `@codex review` comment with a hidden `<!-- review-verdict:nudge <sha> -->` marker. It skips drafts, `hotfix` PRs, closed PRs and any head someone already asked about: a `@codex review` comment after the push, by anyone except Codex, or its own marker for that SHA. Agents don't need to ask after a push. Asking anyway is harmless: if you ask first, the gate skips; if you ask after it, Codex may review the same head twice (rounds count distinct SHAs, R22). Agents still ask in two cases: after merging a `hotfix`-labelled PR (the post-hoc review), and when the status reads `no Codex review of <sha> yet: comment @codex review` or `codex-unavailable`.

**It also asks when nobody has** (SSSF-46). Codex reviews an opened or ready-for-review PR by itself only when one of its users authored it, and that review can end in a bare 👍, which is never a verdict (R46) and fires no event. So while the poll job runs, it posts the same one-per-head `@codex review` once nobody has asked about the head: 10 min after the clock start, or at once on a bot-authored PR. It never asks while Codex's sticky summary for the head is open, or once a verdict exists.

**The poll holds until green or red.** After a push, open, ready or reopen, the poll job polls every 60 s until a verdict or the `codex-unavailable` failure 30 min after the clock start, then stops. When Codex answers, the hold ends with the verdict, about 2 min after a request. Only a request nobody answers holds the full 30 min, and that PR turns red (`codex-unavailable`: retry `@codex review` from your own account, or label `hotfix` if urgent) instead of hanging. Before SSSF-46 the job stopped at 8 min, so a 👍-only or unanswered PR stayed pending with no event left to recompute it. No cron, and no per-repo schedule: the Actions budget can't carry one.

**Codex doesn't answer every requester.** On some repos Codex ignores the gate's `github-actions[bot]` request but answers a person's, so an unattended PR there goes red at 30 min. The fix is in Codex's code-review settings, not here: set that repo's automatic review to review all PRs (bot-authored ones included) with the trigger on every push. Then Codex reviews each head without being asked, and the gate's request is only a backstop.

**Recompute by hand** (for example, after a poller died on repeated API errors):

```
gh workflow run review-verdict.yml -R BJGLLC/<repo> -f pr=<n>        # this repo: review-verdict-self.yml
```

Any later gate event (a review, a thread reply, Codex's comment) recomputes the same way, and a late Codex verdict replaces `codex-unavailable`.

**Janitor queue.** P2/P3 findings get a `queued-for-janitor` thread reply, and that reply is the queue entry. The gate no longer resolves those threads, because `resolveReviewThread` needs `contents: write` and the callers grant `read` (drill #5), so the threads stay open. A thread that already has the reply is never queued twice: the gate checks the thread again right before replying, and one-shot runs for a PR are serialized (cd-marketing #165 got two replies 1 s apart from racing runs). If a reply fails, the run posts `failure` with the re-run remedy instead of success.

`workflow_dispatch -f drill=p1-open` is the red-proof drill: it posts a `failure` status on the PR head. A drill can only ever post failure; there is no passing drill (R39).

## Deploy library

This repo also hosts the shared deploy library (SSSF-31, Review v4 phase 4): `scripts/deploy_*.py`, `.github/workflows/linear-deploy-notify.yml`, `cf-deploy.yml` and `cf-ship.yml`. Callers pin `BJGLLC/.github@main`; the deploy team keys live in `scripts/deploy_notify.py` only (`pr_ticket_lint.py` keeps the full Linear key list, a tested superset).

`cf-deploy.yml` caller options beyond the build params:
- `build_paths` (range filter): a production deploy whose live..sha range touches none of these globs is skipped and live stays the last shipped SHA. It never skips while the auto-rollback is unarmed (no trusted ledger record yet), so a surface's first v4 deploy (a workflow-only commit, after its preview drill) still ships and writes the first trusted record.
- `client: true` (client production): no deploy window. The guard refuses until a preview drill is green on the `drill` ledger, the `MOSHI_TOKEN` secret is set, and (after the first deploy) the auto-rollback is armed. The live site is probed before and after. Every client production run that ships, rolls back or is refused pings Blake on Moshi; a skip stays silent, since nothing ships (a build-free range, a SHA already live or older than live, or a freeze, whose rollback already pinged).
- A rollback's target is the newest ledger record the pipeline can rebuild (written by `github-actions[bot]`, with build params); `deploy_guard.py live|previous --trusted` show the same view.

## Shared notifiers and the ticket lint (SSSF-72)

- `.github/workflows/ci-red-notify.yml`: the red-ci Linear comment (TOOL-46), served here in place of the per-repo copies, behavior unchanged. A gated repo's `ci.yml` calls it as its failure notifier (`needs: ci`, `if: failure()`, `uses: BJGLLC/.github/.github/workflows/ci-red-notify.yml@main`, `LINEAR_API_KEY` passed explicitly); `ci_shape.py` accepts that and the legacy local copy, nothing else. Caller: `scripts/fixtures/caller-ci-with-red-notify.yml`.
- `.github/workflows/pr-ticket-lint.yml` + `scripts/pr_ticket_lint.py`: does a PR cite a Linear ID in its title, body or branch? **Advisory**: it warns and stays green, and it is not a required check. Exempt: label `hotfix`, dependabot/renovate. Caller: `scripts/fixtures/caller-pr-ticket-lint.yml`. Making it blocking is Blake's call; the workflow header names the two changes it takes.
- Check one PR by hand: `gh pr view <n> -R BJGLLC/<repo> --json title,body,headRefName,labels,author | python3 scripts/pr_ticket_lint.py`

## Default pull request template

`.github/pull_request_template.md` is the org default: GitHub shows it on every BJGLLC repo that has no PR template of its own (this repo is public, which GitHub requires). It asks "How was this tested?" and "How do we undo it?" as headings, and `scripts/test_pr_template.py` fails `make check` if either heading goes or a second template shadows it. Repos with their own template keep it: claude-dotfiles (same questions, its own test) and the four cd-* sites. `gh pr create --body` skips any template, so agent PRs answer both questions through the worker-discipline block instead.
