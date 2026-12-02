#!/usr/bin/env python3
"""deploy_guard.py: may this SHA ship now, and what is live? Review v4 phase 4 (spec §8).

decide() is pure and unit-tested. Rules, in order:
  1. --force-smoke-fail is drill-only; a target without a preview alias cannot drill.
  2. The SHA must be on main (ancestor-or-equal of main's tip). A dispatch can name any commit.
  3. reason=deploy needs a `ci` check run (GitHub Actions app) that succeeded on the SHA.
     reason=rollback needs that OR an earlier successful deploy of the SHA to this env
     (commits from before phase 3 have no `ci`, but they were live and healthy).
  4. reason=deploy skips a SHA that is already live or not newer than live. CI runs finish out
     of order, and the older one must not overwrite the newer deploy.
  5. reason=deploy skips while a `deploy-freeze` issue is open for the env, unless the SHA's PR
     has the `hotfix` label (spec §8: rollback first, hotfix second) AND Blake applied it: the newest event that
     put `hotfix` on the PR is his login's (SSSF-93 item 3). The bot has Issues write and could label its own PR.
     Unreadable events refuse.
  6. Range filter (--build-paths; decision 01M3N14TGN §3): a production deploy whose live..SHA range
     touches no build path is skipped, and live stays the last SHA that shipped. It NEVER skips while the
     auto-rollback is unarmed (no trusted live record yet), so the workflow-only first deploy still ships
     and writes the first trusted record. Nor during a freeze: a hotfix always ships, so it can clear it.
  7. Client production (--client; decision 01M46ESRWR, 10/5): no time window, but a deploy is refused
     until a green preview drill is on record, the Moshi ping to Blake is configured, and (after the first
     deploy) the auto-rollback is armed. Rollbacks and drills are never held by these.
  8. Checks changed (SSSF-93 item 2): reason=deploy refuses a live..SHA range that changes a path that defines
     the checks (PROTECTED_PATHS: workflows, Makefile, ci setup scripts, CODEOWNERS) unless every PR that made
     such a change carries `deploy-approved`, applied by Blake's login after it merged. An agent can make ci
     green by editing ci; it cannot apply Blake's label. A compare whose 300-file list is truncated is judged
     commit by commit; a range it still can't read (over 250 commits, a commit over 3000 files, a failed read)
     refuses, protected paths or not. A skip (rule 6) is still a skip: nothing ships, so nothing needs approving.
Who writes the ledger (SSSF-93 item 1): a row counts (live, previous, "once deployed") only when its creator is on
the writer list for its pipeline, and its state is the newest status a writer posted. A branch workflow can post
`inactive` or `success` on anyone's row; ledger() ignores those. Writer lists: CF_WRITERS (the pipeline's
github-actions[bot]) with --current-build or --trusted, else EOS_WRITERS (Blake's login, which the eos timers and
the Hostinger deploy unit run as). A row from anyone else, bjg-agent[bot] or a branch workflow's github-actions[bot]
on eos/Hostinger included, is ignored, and if such rows leave no counted live row in the window a deploy refuses
rather than ship as a first. On eos/Hostinger any rows with no live success refuse too: those ledgers are never
legitimately empty of one.
The ledger is GitHub Deployments. A deploy's auto-rollback target is whatever was live. In the CF pipeline
(--current-build) "live" is the newest record it can roll back to (a trusted success with build params),
so a record nobody can roll back to never disarms the auto-rollback while a rollable one exists.
Each successful deploy records the build params it shipped with (payload.build); a rollback (auto or
manual) rebuilds the target with THOSE, never the failed deploy's inputs. No trusted record -> no ship,
loudly. A record is trusted only if github-actions[bot] created it, its kind/cf_project match this run,
and node/out_dir have a safe shape. The creator check stops PATs, people and third-party Apps; it does NOT
stop any workflow run on any branch of the repo (they post as github-actions[bot] too). That is no escalation
today, since such a workflow already receives the CF secrets. If the CF secrets ever move behind a
main-only Environment, the ledger becomes the bypass: bind the content then (an HMAC keyed by an
Environment-scoped secret, or params re-derived from reviewed code).
decide() emits one resolved `ship_build` that every ship path uses. Callers that pass no --current-build
(eos-deploy) get the plain pre-params behaviour.
With no trusted record for its target, a manual rollback refuses, the live SHA included; nothing is seeded.
Re-shipping an older SHA with main's current inputs is the exact mismatch the params rule exists to stop.
So each CF surface's first v4 production deploy must be a workflow-only commit, shipped after its preview
drill: its green verify writes the first trusted record, and every later deploy is armed.
"""
import re
import argparse
import datetime
import fnmatch
import json
import subprocess
import sys
import time

FREEZE_LABEL, HOTFIX_LABEL, APPROVE_LABEL, ACTIONS_APP = "deploy-freeze", "hotfix", "deploy-approved", "github-actions"
# Every cf-ship input that can differ per revision (sha and cf_branch are per-run, not build params).
BUILD_KEYS = ("kind", "node", "install", "build", "out_dir", "cf_project")
TRUSTED_CREATOR = "github-actions[bot]"
# (login, type) pairs. Type matters: a User can't register a login ending in [bot], but match both anyway.
BLAKE = ("blakejgruber", "User")
CF_WRITERS = ((TRUSTED_CREATOR, "Bot"),)  # the CF pipeline's workflow; a branch workflow too (module docstring)
EOS_WRITERS = (BLAKE,)  # eos-deploy timers, bin/rollback and cd-deploy-forward@.service all run gh as Blake
LABELERS = (BLAKE,)  # who may lift a freeze (`hotfix`) or approve a checks change (`deploy-approved`)
# Paths that define what `ci` checks or how it runs (fnmatch, * crosses /). The guard and its own config live
# in BJGLLC/.github and claude-dotfiles, outside any deployed range: those need the source-side rule (CODEOWNERS).
PROTECTED_PATHS = (".github/*", "CODEOWNERS", "docs/CODEOWNERS", "Makefile", "GNUmakefile", "makefile", "*.mk",
                   "scripts/ci*", "scripts/make-check*")
EVENT_PAGES = 10  # issue events read per PR (100 a page); more than that is unknown, so it refuses
STATUS_PAGES = 10  # one deployment's statuses, 100 a page; a writer's row past that can't be read, so the guard stops
COMMIT_FILE_PAGES = 30  # one commit's files, 100 a page: the 3000 GitHub lists; more is unknown, so it refuses
# setup-node version specs (20, 20.x, 20.11.1, lts/*, lts/iron, >=20, ^20, ~20.1, node, latest). Only ever fed
# to `with: node-version`, never a run: block, so the charset just has to be inert.
NODE_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9^~<>=*][A-Za-z0-9._*/<>=^~ -]{0,31}$")
OUT_DIR_RE = re.compile(r"^[A-Za-z0-9._/-]*$")
FREEZE_BODY = ("{env} was rolled back from `{frm}` to `{to}` ({run}).\n\n"
               "Forward deploys are held: the deploy guard skips every SHA whose PR is not labelled `hotfix` "
               "until one deploys green. Ship the fix, or the revert that `bin/rollback {name} --revert` opens, "
               "as a PR Blake labels `hotfix`; its deploy closes this issue. Review v4 spec §8.")
FREEZE_BODY_NOT_ROLLED_BACK = (
    "`{frm}` failed the smoke check on {env} and was NOT rolled back: {run}. It is still live: "
    "{why}\n\n"
    "Forward deploys are held: the deploy guard skips every SHA whose PR is not labelled `hotfix` until one deploys "
    "green. Revert with `bin/rollback {name} --revert` or ship the fix as a PR Blake labels `hotfix`; its deploy "
    "closes this issue.")
FREEZE_BODY_UNVERIFIED = (
    "A ship of `{frm}` to {env} did not verify and no verified rollback followed ({run}), so what is live is UNKNOWN; "
    "before this run it was `{to}`. Check the live version first, then `bin/rollback {name} <sha>` to a known-good "
    "SHA, or ship the fix as a PR Blake labels `hotfix`.\n\n"
    "Forward deploys are held: the deploy guard skips every SHA whose PR is not labelled `hotfix` until one deploys "
    "green; its deploy closes this issue.")
FREEZE_BODY_MANUAL = (
    "`bin/rollback` is rolling {env} back from `{frm}` to `{to}` ({run}). It comments here if the rollback does not "
    "verify.\n\n"
    "Forward deploys are held: the deploy guard skips every SHA whose PR is not labelled `hotfix` until one deploys "
    "green. Ship the fix, or the revert that `bin/rollback {name} --revert` opens, as a PR Blake labels `hotfix`; its "
    "deploy "
    "closes this issue. Review v4 spec §8.")
FREEZE_STATES = ("", "auto-rolled-back", "rollback-failed", "smoke-failed-no-target", "manual")
COMPARE_FILE_CAP = 300  # the compare API lists at most 300 files; a full page may be truncated
RETRY_DELAYS = (1, 3)  # seconds between gh_json's 3 tries (OPS-965)
TRANSIENT_RE = re.compile(r"unexpected end of JSON input|HTTP 5\d\d")


def decide(c):
    live = c.get("live_sha") or ""
    base = {"go": False, "sha": c["sha"], "prev_sha": "", "from_sha": live, "pr": c.get("pr") or "",
            "decided_at": c.get("now", ""), "prev_build": "", "ship_build": "", "warning": "", "message": ""}
    s7 = c["sha"][:7]

    def no(msg):
        return {**base, "message": msg}

    if c.get("force_smoke_fail") and c["env"] != "drill":
        return no("refused: --force-smoke-fail is drill-only and never reaches a live environment")
    if c["env"] == "drill" and not c.get("has_drill_alias", True):
        return no("refused: no preview alias for this target; drill it with a no-op rollback (bin/rollback <repo> <live sha>)")
    if not c["on_main"]:
        return no(f"refused: {s7} is not on main")
    green = c["ci"] == "success"
    if c["reason"] == "rollback":
        if not green and c["sha"] not in c.get("ledger_success_shas", []):
            return no(f"refused: {s7} has no green ci and never deployed successfully to {c['env']}")
        cur = c.get("current_build")
        noop = " (no-op redeploy)" if c["sha"] == live else ""
        if cur is None:  # a caller with no CF build params (eos-deploy): the params rule does not apply
            return {**base, "go": True, "message": f"go: rollback to {s7}{noop}"}
        tb = c.get("target_build")
        why = build_problem(tb, cur)
        if why:  # only the target's own trusted record ships it; never this run's (newer) inputs, even for the live SHA
            head = f"no recorded build params for {s7}" if not tb else f"{s7} {why}"
            return no(f"refused: {head}; manual rollback needed — see `bin/rollback <name> --revert`")
        return {**base, "go": True, "ship_build": json.dumps(tb, sort_keys=True),
                "message": f"go: rollback to {s7}{noop}"}
    if c["reason"] != "deploy":
        return no(f"refused: unknown reason {c['reason']!r}")
    if not green:
        return no(f"skip: ci is {c['ci']} on {s7}")
    if not live and c.get("foreign_rows"):
        return no(f"refused: no trusted live record for {c['env']}, but the newest ledger rows include "
                  f"{c['foreign_rows']} written by someone the guard doesn't trust; check the ledger before anything "
                  "ships")
    if not live and c.get("current_build") is None and c.get("ledger_rows"):
        return no(f"refused: no trusted live record for {c['env']} among its {c['ledger_rows']} newest ledger rows; "
                  "check the ledger before anything ships")
    if live == c["sha"]:
        return no(f"skip: {s7} is already live")
    if live and not c.get("newer_than_live"):
        return no(f"skip: {s7} is not newer than live {live[:7]} (CI finished out of order)")
    if c.get("freezes"):
        if HOTFIX_LABEL not in c.get("pr_labels", []):
            return no(f"skip: forward deploys frozen by #{c['freezes'][0]}; ship the fix as a PR Blake labels `hotfix`")
        if c.get("hotfix_trusted") is None:
            return no(f"refused: frozen by #{c['freezes'][0]} and the guard cannot tell who applied `hotfix` to "
                      f"#{c.get('pr')}; nothing ships")
        if c["hotfix_trusted"] is not True:  # refused, not skip: someone else tried to lift a freeze, so say so loudly
            return no(f"refused: frozen by #{c['freezes'][0]}, and the `hotfix` label on #{c.get('pr')} was not "
                      "applied by Blake, so it does not lift the freeze; Blake removes and re-adds it if he means it "
                      "(CF: then re-run the deploy)")
    held = checks_problem(c) if live else ""
    lb = c.get("live_build")
    if c.get("current_build") is None:  # no CF build params (eos-deploy): plain auto-rollback target
        if held:
            return no(held)
        tail = f", auto-rollback target {live[:7]}" if live else ", no rollback target on record (first v4 deploy)"
        return {**base, "go": True, "prev_sha": live, "message": f"go: {s7}{tail}"}
    why = build_problem(lb, c.get("current_build")) if live else ""
    armed = bool(live) and not why
    prod = c["env"] != "drill"
    if c.get("skippable") and armed and prod and not c.get("freezes"):
        return no(f"skip: {live[:7]}..{s7} changes no build input; live stays {live[:7]}")
    if c.get("client") and prod:
        if not c.get("drill_green"):
            return no("refused: client production needs a green preview drill on record first "
                      "(dispatch the deploy workflow with env=drill)")
        if not c.get("ping_configured"):
            return no("refused: client production deploys ping Blake; set the MOSHI_TOKEN secret first")
        if live and not armed:
            return no(f"refused: client production keeps its auto-rollback armed, but rollback target {live[:7]} {why}")
    if held:
        return no(held)
    if armed:
        tail = f", auto-rollback target {live[:7]}"
    elif live:
        tail = f", auto-rollback DISARMED: rollback target {live[:7]} {why}"
    else:
        tail = ", no rollback target on record (first v4 deploy)"
    return {**base, "go": True, "prev_sha": live, "prev_build": json.dumps(lb, sort_keys=True) if armed else "",
            "ship_build": json.dumps(c["current_build"], sort_keys=True) if c.get("current_build") else "",
            "warning": f"auto-rollback disarmed: rollback target {live[:7]} {why}" if live and why else "",
            "message": f"go: {s7}{tail}"}


def checks_problem(c):
    """Rule 8: "" when live..sha changes no protected path or Blake approved every PR that did, else why not.
    c["protected"]: None (unknown) or [{pr, paths, approved}], one entry per PR (or per commit with no PR)."""
    live, s7 = c.get("live_sha") or "", c["sha"][:7]
    prot = c.get("protected")
    if prot is None:
        return (f"refused: cannot tell whether {live[:7]}..{s7} changes what defines the checks (over 250 commits, a "
                "commit over 3000 files, or a read that failed); nothing ships until it reads. Over 250 commits never "
                "reads: Blake checks the range and ships it by hand")
    bad = [p for p in prot if p.get("approved") is not True]
    if not bad:
        return ""
    culprits = ", ".join(f"#{p['pr']}" if p.get("pr") else f"commit {(p.get('sha') or '?')[:7]} (no PR)" for p in bad)
    paths = sorted({x for p in bad for x in p.get("paths", [])})[:3]
    return (f"refused: {live[:7]}..{s7} changes what defines the checks ({', '.join(paths)}) in {culprits}; ships "
            f"once Blake labels each PR `{APPROVE_LABEL}` after it merged (CF: then re-run the deploy)")


def touches_protected(files):
    """files: changed paths, or None when unknown -> None."""
    if files is None:
        return None
    return any(fnmatch.fnmatchcase(f, p) for f in files for p in PROTECTED_PATHS)


def who(actor):
    a = actor if isinstance(actor, dict) else {}
    return (a.get("login") or "", a.get("type") or "")


def label_by(events, label, allowed=LABELERS, since=""):
    """Is `label` on the PR because an allowed actor put it there (at or after `since`)? The newest labeled or
    unlabeled event for it decides: True only if it is a `labeled` by an allowed login. None when the events
    could not be read (not a list), so the caller refuses."""
    if not isinstance(events, list):
        return None
    mine = [e for e in events if isinstance(e, dict) and e.get("event") in ("labeled", "unlabeled")
            and (e.get("label") or {}).get("name") == label]
    if not mine:
        return False
    last = max(enumerate(mine), key=lambda ie: (ie[1].get("created_at") or "", ie[0]))[1]
    return (last["event"] == "labeled" and who(last.get("actor")) in allowed
            and (last.get("created_at") or "") >= since)


def counted(d, trusted_only=False):
    """A success row the guard may call live or once-good: CF (trusted_only) needs it rollable, eos/Hostinger
    needs it written by EOS_WRITERS."""
    return rollable(d) if trusted_only else d["state"] == "success" and trusted(d, EOS_WRITERS)


def pick_live(deps, trusted_only=False):
    """deps: newest first, each {sha, state, created_at, payload, creator}. Live = newest counted success.
    trusted_only (the CF pipeline): newest rollable success, so a record nobody can roll back to (a hand-written
    or forged one) never becomes the auto-rollback target and leaves a failed smoke live. Otherwise (eos and
    Hostinger): newest success written by EOS_WRITERS (SSSF-93 item 1)."""
    for d in deps:
        if counted(d, trusted_only):
            return d["sha"]
    return ""


def pick_previous(deps, trusted_only=False):
    """Newest success that is not live and was never rolled away from; trusted_only: only rollable ones,
    so `bin/rollback <repo>` never picks a SHA the CF guard would refuse."""
    live = pick_live(deps, trusted_only)
    writers = CF_WRITERS if trusted_only else EOS_WRITERS
    # The payload is the creator's alone, so a writer-created row's rolled_back_from counts whoever posted its
    # statuses; a row someone else created can't steer the target.
    bad = {(d.get("payload") or {}).get("rolled_back_from")
           for d in deps if who(d.get("creator")) in writers} - {None, ""}
    for d in deps:
        if counted(d, trusted_only) and d["sha"] != live and d["sha"] not in bad:
            return d["sha"]
    return ""


def valid_build(b):
    return isinstance(b, dict) and all(k in b and isinstance(b[k], str) for k in BUILD_KEYS)


def trusted(d, writers=CF_WRITERS):
    """Did someone on `writers` create this row AND write its newest status (which sets its state)? CF_WRITERS by
    default: only the gate's own workflow (github-actions[bot]) writes records a rollback may rebuild from. A missing
    or partial creator is never trusted; a row with no status at all (pending) needs only its creator."""
    if who(d.get("creator")) not in writers:
        return False
    sc = d.get("status_creator")
    return (sc is None and d.get("state") == "pending") or who(sc) in writers


def rollable(d):
    """A success the CF pipeline can rebuild: written by its bot, carrying well-formed build params."""
    return d["state"] == "success" and trusted(d) and valid_build((d.get("payload") or {}).get("build"))


def touches_build(files, patterns):
    """files: paths changed in live..sha (renames list both names), or None when unknown. fnmatch globs,
    where * also crosses /, so `site/**` covers the whole tree. Unknown -> True: ship rather than skip."""
    if files is None:
        return True
    return any(fnmatch.fnmatchcase(f, p) for f in files for p in patterns)


def recorded_build(deps, sha):
    """The build params the newest trusted successful deploy of `sha` shipped with, or None (deployed
    before params were recorded, written by someone else, or malformed). Never guessed."""
    for d in deps:
        if d["sha"] == sha and d["state"] == "success" and trusted(d):
            b = (d.get("payload") or {}).get("build")
            return {k: b[k] for k in BUILD_KEYS} if valid_build(b) else None
    return None


def build_problem(b, current):
    """"" if the recorded params may be used for a ship in this run, else why not (no ship, fail loud)."""
    if not b:
        return "has no recorded build params"
    cur = current or {}
    if b["kind"] not in ("pages", "worker"):
        return "has a recorded build with an unknown kind"
    for k in ("kind", "cf_project"):
        if k in cur and b[k] != cur[k]:
            return f"has recorded build params for a different {k} than this run ships"
    if not NODE_RE.fullmatch(b["node"]):
        return "has a recorded node version of an unexpected shape"
    o = b["out_dir"]
    if not OUT_DIR_RE.fullmatch(o) or o.startswith("/") or ".." in o.split("/"):
        return "has a recorded out_dir of an unsafe shape"
    return ""


def deployment_request(sha, env, reason, run_url, rolled_back_from="", build=None):
    payload = {"reason": reason, "run_url": run_url}
    if rolled_back_from:
        payload["rolled_back_from"] = rolled_back_from
    if build:
        payload["build"] = build
    return {"ref": sha, "environment": env, "auto_merge": False, "required_contexts": [],
            "production_environment": env.startswith("production"), "transient_environment": env == "drill",
            "description": f"review-v4 {reason}"[:140], "payload": payload}


def freezes_to_close(freezes, decided_at):
    """Close only freezes that existed when the guard said go, so a freeze opened meanwhile by a
    concurrent bin/rollback survives this deploy. Strict <: a freeze from the same second stays open."""
    return [f["number"] for f in freezes if f["created_at"] < decided_at]


# ---- I/O (thin; exercised by the Task 7 live run and the drills) -----------------------------

def gh(*args, stdin=None):
    try:
        return subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True, check=True).stdout.strip()
    except subprocess.CalledProcessError as e:
        print(e.stderr, file=sys.stderr)
        raise


def gh_json(path):
    """GET only, so a retry is safe. GitHub sometimes answers with an empty body (gh: "unexpected end of JSON
    input") or a 5xx that is fine moments later (OPS-965); those get RETRY_DELAYS more tries. Anything else,
    a 404 or an auth error included, fails at once, and so does the last try."""
    for delay in (*RETRY_DELAYS, None):
        try:
            return json.loads(gh("api", path))
        except (subprocess.CalledProcessError, ValueError) as e:
            stderr = getattr(e, "stderr", "") or ""
            if isinstance(e, subprocess.CalledProcessError) and not TRANSIENT_RE.search(stderr):
                raise
            if delay is None:
                print(f"deploy_guard: gh api {path} still failing; giving up", file=sys.stderr)
                raise
            print(f"deploy_guard: gh api {path} failed transiently ({type(e).__name__}); retrying in {delay}s",
                  file=sys.stderr)
            time.sleep(delay)


def ledger(repo, env, n=20, sha="", *, writers):
    """The newest n deployments, newest first. A row's state is the newest status (highest id) posted by `writers`,
    the pipeline's own, so a status anyone else posts is ignored rather than obeyed. A row with statuses but none of
    the writers' takes the newest one with its author, which makes it foreign. Statuses are read in full: a row a
    writer created whose statuses run past STATUS_PAGES raises (the caller fails, so nothing ships) rather than be
    skipped, since skipping Blake's live row would make an older one live."""
    out = []
    q = f"environment={env}&per_page={n}" + (f"&sha={sha}" if sha else "")
    for d in gh_json(f"repos/{repo}/deployments?{q}"):
        st = statuses(repo, d["id"])
        payload = d.get("payload") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload or "{}")
            except ValueError:
                payload = {}
        if not isinstance(payload, dict):
            payload = {}
        cr = d.get("creator") or {}
        mine = [x for x in st or [] if who(x.get("creator")) in writers]
        if st is None and who(cr) in writers:  # unknown first: never decide from a partial read of a writer's row
            raise ValueError(f"deploy_guard: deployment {d['id']} ({d['sha'][:7]}) has over {STATUS_PAGES * 100} "
                             "statuses; can't find its writer's newest, so nothing is decided")
        if st is None:  # someone else's row, flooded: it can't count anyway
            state, sc = "pending", ("", "")
        elif mine:
            state, sc = mine[0].get("state", "pending"), who(mine[0].get("creator"))
        elif not st:
            state, sc = "pending", None
        else:
            state, sc = st[0].get("state", "pending"), who(st[0].get("creator"))
        out.append({"sha": d["sha"], "state": state, "created_at": d["created_at"], "payload": payload,
                    "creator": {"login": cr.get("login", ""), "type": cr.get("type", "")},
                    "status_creator": {"login": sc[0], "type": sc[1]} if sc is not None else None})
    return out


def statuses(repo, dep_id):
    """All of one deployment's statuses, newest (highest id) first; None past STATUS_PAGES pages."""
    out = []
    for page in range(1, STATUS_PAGES + 1):
        got = gh_json(f"repos/{repo}/deployments/{dep_id}/statuses?per_page=100&page={page}")
        got = [x for x in got if isinstance(x, dict)] if isinstance(got, list) else []
        out += got
        if len(got) < 100:
            return sorted(out, key=lambda x: x.get("id") or 0, reverse=True)
    return None


def ci_state(repo, sha):
    runs = [r for r in gh_json(f"repos/{repo}/commits/{sha}/check-runs?check_name=ci&per_page=20")["check_runs"]
            if (r.get("app") or {}).get("slug") == ACTIONS_APP]
    if not runs:
        return "missing"
    r = max(runs, key=lambda x: x.get("started_at") or "")
    return r.get("conclusion") or r.get("status") or "missing"


def ancestor_or_equal(repo, base, head):
    return gh("api", f"repos/{repo}/compare/{base}...{head}", "--jq", ".status") in ("ahead", "identical")


def open_freezes(repo, env):
    issues = gh_json(f"repos/{repo}/issues?labels={FREEZE_LABEL}&state=open&per_page=30")
    return [{"number": i["number"], "created_at": i["created_at"]}
            for i in issues if f"[{env}]" in i["title"] and "pull_request" not in i]


def pr_of(repo, sha):
    prs = gh_json(f"repos/{repo}/commits/{sha}/pulls")
    return (prs[0]["number"], [lbl["name"] for lbl in prs[0].get("labels", [])]) if prs else (None, [])


def issue_events(repo, n):
    """Every issue event of PR/issue n, oldest first; None past EVENT_PAGES pages (unknown, so the caller refuses)."""
    out = []
    for page in range(1, EVENT_PAGES + 1):
        got = gh_json(f"repos/{repo}/issues/{n}/events?per_page=100&page={page}")
        if not isinstance(got, list):
            return None
        out += got
        if len(got) < 100:
            return out
    return None


def read_or_none(fn, *args):
    """A trust read that fails says "unknown" (None), and every caller refuses on None."""
    try:
        return fn(*args)
    except (subprocess.CalledProcessError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return None


def protected_changes(repo, cmp):
    """Rule 8's input, from the live...sha compare body: [] when the range changes no protected path; else one entry
    per PR (or per commit with no merged PR into main) whose commit changed one, with whether Blake approved it
    after merge; None when unknown (a truncated list, an unreadable read)."""
    hit = touches_protected(changed_files(cmp))  # None: the compare's 300-file list is truncated
    if hit is False:
        return []
    commits = cmp.get("commits") or []
    if cmp.get("total_commits", len(commits)) > len(commits):
        return None
    out = {}
    for cm in commits:  # judged commit by commit: who made each protected change, and did Blake approve it
        sha = cm["sha"]
        files = commit_files(repo, sha)
        if files is None:
            return None
        paths = sorted({n for n in files if touches_protected([n])})
        if not paths:
            continue
        prs = [p for p in gh_json(f"repos/{repo}/commits/{sha}/pulls")
               if p.get("merged_at") and (p.get("base") or {}).get("ref") == "main"]
        if not prs:
            out[sha] = {"pr": None, "sha": sha, "paths": paths, "approved": False}
            continue
        pr = prs[0]
        if pr["number"] in out:
            out[pr["number"]]["paths"] = sorted(set(out[pr["number"]]["paths"]) | set(paths))
            continue
        ok = label_by(read_or_none(issue_events, repo, pr["number"]), APPROVE_LABEL, LABELERS, pr["merged_at"])
        out[pr["number"]] = {"pr": pr["number"], "paths": paths, "approved": ok is True}
    if not out and hit:  # the range diff changes a protected path but no commit owns up: unknown, never "untouched"
        return None
    return list(out.values())


def commit_files(repo, sha):
    """Every path one commit changes (a rename lists both names), read 100 a page; None past COMMIT_FILE_PAGES."""
    out = []
    for page in range(1, COMMIT_FILE_PAGES + 1):
        got = gh_json(f"repos/{repo}/commits/{sha}?per_page=100&page={page}").get("files") or []
        out += got
        if len(got) < 100:
            return [n for f in out for n in (f.get("filename"), f.get("previous_filename")) if n]
    return None


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def changed_files(cmp):
    """Paths changed in a compare body (a rename lists both names), or None if the list may be truncated."""
    files = cmp.get("files") or []
    if len(files) >= COMPARE_FILE_CAP:
        return None
    return [n for f in files for n in (f.get("filename"), f.get("previous_filename")) if n]


def gather(repo, sha, reason, env, force, has_alias, current_build=None, build_paths=(), client=False,
           ping_configured=False):
    full = gh("api", f"repos/{repo}/commits/{sha}", "--jq", ".sha")  # expands a short SHA; unknown SHA -> error
    tip = gh("api", f"repos/{repo}/commits/main", "--jq", ".sha")
    decided_at = now()  # before the freezes are read, so a freeze opened later is never older than this
    cf = current_build is not None
    writers = CF_WRITERS if cf else EOS_WRITERS
    deps = ledger(repo, env, writers=writers)
    live = pick_live(deps, trusted_only=cf)  # the CF pipeline: newest rollable record; eos: newest of Blake's
    target = recorded_build(ledger(repo, env, 20, full, writers=writers), full) if reason == "rollback" else None
    pr, labels = pr_of(repo, full)
    newer = bool(live) and live != full and ancestor_or_equal(repo, live, full)
    freezes = [f["number"] for f in open_freezes(repo, env)]
    hotfix_trusted = None
    if freezes and pr and HOTFIX_LABEL in labels and reason == "deploy":
        hotfix_trusted = label_by(read_or_none(issue_events, repo, pr), HOTFIX_LABEL, LABELERS)
    # One compare read serves the range filter and rule 8; a deploy that isn't newer than live needs neither.
    ranged = reason == "deploy" and newer
    cmp = read_or_none(gh_json, f"repos/{repo}/compare/{live}...{full}") if ranged else None
    if not ranged:
        protected = []  # rule 8 applies only to a forward deploy past a live record
    elif cmp is None:
        protected = None  # the compare failed: unknown, so rule 8 refuses
    else:
        protected = read_or_none(protected_changes, repo, cmp)
    skippable = (bool(build_paths) and reason == "deploy" and newer and cmp is not None
                 and not touches_build(changed_files(cmp), build_paths))
    prod_client = client and env != "drill"
    drill_green = prod_client and any(d["state"] == "success" and trusted(d)
                                      for d in ledger(repo, "drill", writers=CF_WRITERS))
    return {"sha": full, "reason": reason, "env": env, "force_smoke_fail": force, "has_drill_alias": has_alias,
            "on_main": ancestor_or_equal(repo, full, tip), "ci": ci_state(repo, full), "live_sha": live, "live_build": recorded_build(deps, live) if live else None,
            "current_build": current_build, "target_build": target, "newer_than_live": newer, "skippable": skippable,
            "client": client, "drill_green": drill_green, "ping_configured": ping_configured,
            "ledger_success_shas": [d["sha"] for d in deps if d["state"] == "success" and trusted(d, writers)],
            "foreign_rows": sum(1 for d in deps if not trusted(d, writers)), "ledger_rows": len(deps),
            "protected": protected,
            "hotfix_trusted": hotfix_trusted, "freezes": freezes, "pr": pr, "pr_labels": labels, "now": decided_at}


def record(a):
    frm = a.from_sha if a.from_sha and a.from_sha != a.sha else ""
    build = json.loads(a.build_json) if a.build_json else None
    dep = json.loads(gh("api", "-X", "POST", f"repos/{a.repo}/deployments", "--input", "-",
                        stdin=json.dumps(deployment_request(a.sha, a.env, a.reason, a.run_url, frm, build))))
    status = {"state": a.state, "description": f"{a.reason}: {a.state}", "auto_inactive": False}
    if a.url.startswith("http"):
        status["environment_url"] = a.url
    if a.run_url.startswith("http"):
        status["log_url"] = a.run_url
    gh("api", "-X", "POST", f"repos/{a.repo}/deployments/{dep['id']}/statuses", "--input", "-", stdin=json.dumps(status))
    return dep["id"]


def freeze_open(a):
    # One issue per rollback event, never reused: a hotfix deploy closes only the freezes that existed
    # when it decided, so a rollback that lands mid-deploy keeps its own freeze.
    gh("label", "create", FREEZE_LABEL, "-R", a.repo, "--color", "B60205",
       "--description", "Review v4: forward deploys held after a rollback", "--force")
    state = getattr(a, "state", "")
    why = (f"the rollback target `{a.to[:7]}` has no trusted recorded build params, and the guard never rebuilds with guessed inputs."
           if a.to else "there was no earlier green deploy to roll back to.")
    # The title says only what is true when the issue opens: "rolled back" only after a verified rollback.
    title, text = {
        "smoke-failed-no-target": (f"{a.frm[:7]} failed smoke, not rolled back", FREEZE_BODY_NOT_ROLLED_BACK),
        "rollback-failed": (f"{a.frm[:7]} did not verify; live state unknown", FREEZE_BODY_UNVERIFIED),
        "manual": (f"bin/rollback from {a.frm[:7]} to {a.to[:7]}", FREEZE_BODY_MANUAL),
    }.get(state, (f"rolled back from {a.frm[:7]}", FREEZE_BODY))
    title = f"deploy-freeze [{a.env}]: {title}"
    url = gh("issue", "create", "-R", a.repo, "--label", FREEZE_LABEL, "--title", title,
             "--body", text.format(env=a.env, frm=a.frm[:7], to=a.to[:7], run=a.run_url, name=a.repo.split("/")[-1], why=why))
    return int(url.rstrip("/").rsplit("/", 1)[1])


def freeze_close(a):
    for n in freezes_to_close(open_freezes(a.repo, a.env), a.decided_at):
        gh("issue", "close", str(n), "-R", a.repo, "--comment", f"Cleared: `{a.sha[:7]}` deployed green (#{a.pr}).")


def main(argv=None):
    p = argparse.ArgumentParser(prog="deploy_guard.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("decide")
    d.add_argument("--repo", required=True)
    d.add_argument("--sha", required=True)
    d.add_argument("--reason", required=True, choices=["deploy", "rollback"])
    d.add_argument("--env", required=True)
    d.add_argument("--force-smoke-fail", action="store_true")
    d.add_argument("--no-drill-alias", action="store_true")
    d.add_argument("--current-build", default=None, help="JSON of this run's kind/node/install/build/out_dir/cf_project")
    d.add_argument("--recorded-build-only", action="store_true",
                   help="rollback pre-check (bin/rollback): CF rules, but only the target's own record is checked")
    d.add_argument("--build-paths", default="", help="range filter: globs (whitespace/comma separated) of build inputs")
    d.add_argument("--client", action="store_true", help="client production target (rule 7)")
    d.add_argument("--ping-configured", action="store_true", help="the Moshi ping to Blake has its token")
    r = sub.add_parser("record")
    for f in ("--repo", "--sha", "--env", "--reason", "--url", "--run-url"):
        r.add_argument(f, required=True)
    r.add_argument("--state", required=True, choices=["success", "failure"])
    r.add_argument("--from", dest="from_sha", default="")
    r.add_argument("--build-json", default="", help="the build params this deploy shipped with (a rollback reuses them)")
    for name in ("live", "previous"):
        q = sub.add_parser(name)
        q.add_argument("--repo", required=True)
        q.add_argument("--env", required=True)
        q.add_argument("--trusted", action="store_true", help="CF targets: only records a rollback can rebuild from")
    fo = sub.add_parser("freeze-open")
    for f in ("--repo", "--env", "--to", "--run-url"):
        fo.add_argument(f, required=True)
    fo.add_argument("--from", dest="frm", required=True)
    fo.add_argument("--state", default="", choices=FREEZE_STATES)
    fc = sub.add_parser("freeze-close")
    for f in ("--repo", "--env", "--sha", "--decided-at"):
        fc.add_argument(f, required=True)
    fc.add_argument("--pr", default="")
    a = p.parse_args(argv)
    if a.cmd == "decide" and a.current_build is not None:
        try:
            cur = json.loads(a.current_build)  # "" is an error: absent means eos mode, never empty
        except ValueError:
            cur = None
        if not valid_build(cur):
            p.error("--current-build must be a JSON object of strings with keys " + ", ".join(BUILD_KEYS))
        a.current_build = cur
    if a.cmd == "decide" and a.recorded_build_only:
        if a.reason != "rollback" or a.current_build is not None:
            p.error("--recorded-build-only is a rollback pre-check and excludes --current-build")
        a.current_build = {}  # CF mode with nothing to pin kind/cf_project against; the in-run guard pins them
    if a.cmd == "record" and a.build_json:
        try:
            ok = valid_build(json.loads(a.build_json))
        except ValueError:
            ok = False
        if not ok:
            p.error(f"--build-json must be a JSON object of strings with keys {', '.join(BUILD_KEYS)}")
    if a.cmd == "decide":
        paths = [x for x in re.split(r"[\s,]+", a.build_paths) if x]
        print(json.dumps(decide(gather(a.repo, a.sha, a.reason, a.env, a.force_smoke_fail,
                                     not a.no_drill_alias, a.current_build, paths, a.client, a.ping_configured))))
    elif a.cmd == "record":
        print(record(a))
    elif a.cmd == "live":
        print(pick_live(ledger(a.repo, a.env, writers=CF_WRITERS if a.trusted else EOS_WRITERS), a.trusted))
    elif a.cmd == "previous":
        print(pick_previous(ledger(a.repo, a.env, writers=CF_WRITERS if a.trusted else EOS_WRITERS), a.trusted))
    elif a.cmd == "freeze-open":
        print(freeze_open(a))
    elif a.cmd == "freeze-close":
        freeze_close(a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
