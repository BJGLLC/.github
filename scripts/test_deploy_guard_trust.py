# scripts/test_deploy_guard_trust.py: SSSF-93, who the deploy guard believes.
# 1. A ledger row counts only when an identity that can legitimately deploy wrote it.
# 2. A range that changes what defines the checks ships only with Blake's approval.
# 3. A `hotfix` label lifts a freeze only when Blake applied it.
# Every test runs the guard's own logic over fake API data; nothing here reaches GitHub.
import contextlib
import io
import re
import subprocess
import unittest
from unittest import mock

import deploy_guard
from deploy_guard import decide, label_by, pick_live, pick_previous, touches_protected

A, B, C = "a" * 40, "b" * 40, "c" * 40
BUILD = {"kind": "pages", "node": "20", "install": "npm ci", "build": "npm run build", "out_dir": "dist", "cf_project": "site"}
BLAKE = {"login": "blakejgruber", "type": "User"}
ACTIONS = {"login": "github-actions[bot]", "type": "Bot"}
AGENT = {"login": "bjg-agent[bot]", "type": "Bot"}
MALLORY = {"login": "mallory", "type": "User"}
MERGED = "2026-12-01T10:00:00Z"


def rec(sha, state="success", creator=BLAKE, payload=None, status_by="same"):
    """A ledger row as ledger() returns it: `status_creator` wrote the newest status, which sets `state`."""
    return {"sha": sha, "state": state, "created_at": "", "payload": payload or {}, "creator": creator,
            "status_creator": creator if status_by == "same" else status_by}


def ev(event, label, actor, at):
    return {"event": event, "label": {"name": label}, "actor": actor, "created_at": at}


def ctx(**kw):
    """An eos/Hostinger-mode (no build params) deploy that ships unless a test changes something."""
    c = {"sha": B, "reason": "deploy", "env": "staging", "on_main": True, "ci": "success", "live_sha": A,
         "newer_than_live": True, "ledger_success_shas": [A], "foreign_rows": 0, "freezes": [], "pr": 12,
         "pr_labels": [], "hotfix_trusted": None, "protected": [], "now": "t", "has_drill_alias": True,
         "current_build": None}
    c.update(kw)
    return c


def gather_with(deps, *, sha=B, reason="deploy", current_build=None, compare=None, commits=None, pulls=None,
                events=None, labels=(), freezes=(), broken=()):
    """gather() over fake GitHub data. compare: the live...sha compare body. commits: sha -> that commit's files.
    pulls: sha -> the PRs a commit belongs to. events: PR number -> its issue events. broken: path fragments
    whose read fails the way gh does."""
    calls = []

    def fake_gh_json(path):
        calls.append(path)
        if any(b in path for b in broken):
            raise subprocess.CalledProcessError(1, ["gh", "api", path], stderr="HTTP 403")
        if "/compare/" in path:
            return compare if compare is not None else {"status": "ahead", "files": [], "commits": [], "total_commits": 0}
        if path.endswith("/pulls"):
            return (pulls or {}).get(path.split("/commits/")[1].split("/")[0], [])
        if "/issues/" in path and "/events" in path:
            n = int(path.split("/issues/")[1].split("/")[0])
            page = int(path.split("page=")[-1]) if "page=" in path else 1
            return list((events or {}).get(n, [])) if page == 1 else []
        if "/commits/" in path:  # a file is a name, or a dict (a rename); pages like the real API
            sha, _, q = path.rsplit("/", 1)[1].partition("?")
            args = dict(kv.split("=") for kv in q.split("&") if kv)
            per, page = int(args.get("per_page", 300)), int(args.get("page", 1))
            fs = [f if isinstance(f, dict) else {"filename": f} for f in (commits or {}).get(sha, [])]
            return {"files": fs[(page - 1) * per:page * per]}
        raise AssertionError(f"unexpected read: {path}")

    fakes = {"gh": lambda *a, **k: sha, "now": lambda: "t", "ledger": lambda *a, **k: deps, "gh_json": fake_gh_json,
             "pr_of": lambda *a: (12, list(labels)), "ancestor_or_equal": lambda *a: True,
             "ci_state": lambda *a: "success", "open_freezes": lambda *a: [{"number": n, "created_at": ""} for n in freezes]}
    with contextlib.ExitStack() as st:
        for k, v in fakes.items():
            st.enter_context(mock.patch.object(deploy_guard, k, v))
        c = deploy_guard.gather("BJGLLC/cd-lead-agent-deploy", sha, reason, "staging", False, True, current_build)
    return c, calls


class ForgedLedgerRow(unittest.TestCase):
    """Item 1: eos and Hostinger rows are written by Blake's login (the unit and the eos timers run as him);
    Cloudflare rows by the pipeline's github-actions[bot]. Nobody else's row makes a SHA live or good."""

    def test_eos_mode_live_ignores_rows_nobody_trusted_wrote(self):
        for who in (ACTIONS, AGENT, MALLORY, {"login": "blakejgruber", "type": "Bot"}, {}, None):
            with self.subTest(who=who):
                self.assertEqual(pick_live([rec(C, creator=who), rec(A)]), A)

    def test_eos_mode_previous_ignores_forged_rows(self):
        self.assertEqual(pick_previous([rec(A), rec(C, creator=ACTIONS), rec(B)]), B)

    def test_cf_mode_still_trusts_only_the_pipeline(self):
        deps = [rec(C, creator=BLAKE, payload={"build": BUILD}), rec(A, creator=ACTIONS, payload={"build": BUILD})]
        self.assertEqual(pick_live(deps, trusted_only=True), A)

    def test_a_forged_live_row_cannot_make_an_older_sha_ship(self):
        # B is live (Blake's row). A branch workflow posts a success for C so that the old SHA A looks "newer".
        c, _ = gather_with([rec(C, creator=ACTIONS), rec(B)], sha=A)
        self.assertEqual(c["live_sha"], B)
        self.assertNotIn(C, c["ledger_success_shas"])

    def test_a_forged_row_does_not_count_as_once_live_for_a_rollback(self):
        c, _ = gather_with([rec(C, creator=AGENT), rec(A)], sha=C, reason="rollback")
        c["ci"] = "missing"
        d = decide(c)
        self.assertFalse(d["go"])
        self.assertIn("never deployed successfully", d["message"])

    def test_flooding_the_window_with_forged_rows_refuses_instead_of_first_deploy(self):
        # Before: no countable row meant "first v4 deploy, no rollback target" and any green SHA on main shipped.
        c, _ = gather_with([rec(C, creator=ACTIONS)] * 20)
        self.assertEqual((c["live_sha"], c["foreign_rows"]), ("", 20))
        d = decide(c)
        self.assertFalse(d["go"])
        self.assertTrue(d["message"].startswith("refused:"), d["message"])

    def test_an_empty_ledger_is_still_a_first_deploy(self):
        d = decide(gather_with([])[0])
        self.assertTrue(d["go"], d["message"])
        self.assertIn("first v4 deploy", d["message"])

    def test_cf_rows_from_before_build_params_are_not_foreign(self):
        # The pipeline's own pre-params rows can't be rolled back to, but they are no forgery: first deploy still goes.
        c, _ = gather_with([rec(A, creator=ACTIONS)], current_build=BUILD)
        self.assertEqual(c["foreign_rows"], 0)
        self.assertTrue(decide(c)["go"])

    def test_a_status_someone_else_wrote_makes_the_row_foreign(self):
        # The row's state is its newest status. A branch workflow can post a status on Blake's own row.
        for state, status_by in (("success", ACTIONS), ("success", AGENT), ("success", None), ("success", {})):
            with self.subTest(status_by=status_by):
                self.assertEqual(pick_live([rec(C, state, BLAKE, status_by=status_by), rec(A)]), A)
        self.assertEqual(pick_live([rec(C, "success", ACTIONS, payload={"build": BUILD}, status_by=AGENT),
                                    rec(A, creator=ACTIONS, payload={"build": BUILD})], trusted_only=True), A)

    def test_marking_blakes_rows_inactive_refuses_instead_of_first_deploy(self):
        # Every row is still Blake's, but a foreign `inactive` status on each leaves no live row.
        c, _ = gather_with([rec(B, "inactive", BLAKE, status_by=ACTIONS), rec(A, "inactive", BLAKE, status_by=ACTIONS)])
        self.assertEqual((c["live_sha"], c["foreign_rows"]), ("", 2))
        d = decide(c)
        self.assertFalse(d["go"])
        self.assertTrue(d["message"].startswith("refused:"), d["message"])

    def test_eos_rows_with_no_live_success_refuse_whoever_wrote_them(self):
        # Backstop: on eos/Hostinger the ledger is never empty in practice; rows without a live success mean look first.
        d = decide(gather_with([rec(B, "failure"), rec(A, "failure")])[0])
        self.assertFalse(d["go"])
        self.assertIn("no trusted live record", d["message"])

    def test_ledger_reads_who_wrote_the_newest_status(self):
        def fake(path):
            if "/statuses" in path:
                return [{"state": "success", "creator": {"login": "github-actions[bot]", "type": "Bot"}}] if "/1/" in path else []
            return [{"id": 1, "sha": A, "created_at": "t", "payload": {}, "creator": BLAKE},
                    {"id": 2, "sha": B, "created_at": "t", "payload": {}, "creator": BLAKE}]
        with mock.patch.object(deploy_guard, "gh_json", fake):
            deps = deploy_guard.ledger("o/r", "staging", writers=deploy_guard.EOS_WRITERS)
        self.assertEqual([(d["state"], d["status_creator"]) for d in deps], [("success", ACTIONS), ("pending", None)])
        self.assertEqual(pick_live(deps), "")

    def _ledger(self, statuses, creator=BLAKE):
        """ledger() over one row whose statuses are `statuses` (ids give their order), served 100 a page."""
        statuses = [{"id": 1000 - i, **st} for i, st in enumerate(statuses)]

        def fake(path):
            if "/statuses" in path:
                m = re.search(r"[?&]page=(\d+)", path)
                page = int(m.group(1)) if m else 1
                return statuses[(page - 1) * 100:page * 100]
            return [{"id": 1, "sha": A, "created_at": "t", "payload": {}, "creator": creator}]
        with mock.patch.object(deploy_guard, "gh_json", fake):
            return deploy_guard.ledger("o/r", "staging", writers=deploy_guard.EOS_WRITERS)[0]

    def test_a_foreign_status_on_top_is_ignored_not_obeyed(self):
        # A branch workflow posts `inactive` (or `success`) over Blake's own status: Blake's status still decides.
        row = self._ledger([{"state": "inactive", "creator": ACTIONS}, {"state": "success", "creator": BLAKE}])
        self.assertEqual((row["state"], row["status_creator"]), ("success", BLAKE))
        row = self._ledger([{"state": "success", "creator": AGENT}, {"state": "failure", "creator": BLAKE}])
        self.assertEqual(row["state"], "failure")

    def test_a_flood_of_forged_statuses_does_not_hide_blakes_status(self):
        # 150 forged statuses push Blake's onto page 2: it is read there, and it still decides.
        row = self._ledger([{"state": "inactive", "creator": ACTIONS}] * 150 + [{"state": "success", "creator": BLAKE}])
        self.assertEqual((row["state"], row["status_creator"]), ("success", BLAKE))

    def test_a_flood_too_deep_to_read_on_blakes_row_refuses(self):
        # Past the page cap the guard can't see Blake's status: it stops (the deploy refuses), never skips the row.
        with self.assertRaises(ValueError):
            self._ledger([{"state": "inactive", "creator": ACTIONS}] * 1000 + [{"state": "success", "creator": BLAKE}])

    def test_a_flood_on_someone_elses_row_just_leaves_it_foreign(self):
        # Not Blake's row: it can't count anyway, so a flood on it must not block deploys.
        row = self._ledger([{"state": "success", "creator": ACTIONS}] * 1000, creator=ACTIONS)
        self.assertFalse(deploy_guard.trusted(row, deploy_guard.EOS_WRITERS))

    def test_status_order_comes_from_ids_not_the_reply(self):
        # GitHub doesn't document the order: the newest writer status is the highest id.
        def fake(path):
            if "/statuses" in path:
                return [{"id": 5, "state": "failure", "creator": BLAKE}, {"id": 9, "state": "success", "creator": BLAKE}]
            return [{"id": 1, "sha": A, "created_at": "t", "payload": {}, "creator": BLAKE}]
        with mock.patch.object(deploy_guard, "gh_json", fake):
            row = deploy_guard.ledger("o/r", "staging", writers=deploy_guard.EOS_WRITERS)[0]
        self.assertEqual(row["state"], "success")

    def test_ledger_needs_a_writer_list(self):
        with self.assertRaises(TypeError):
            deploy_guard.ledger("o/r", "staging")

    def test_hiding_blakes_rollback_row_cannot_unmark_what_he_rolled_away_from(self):
        # C live; A2 = Blake's rollback off B; then B; then A. A forged status on A2 must not make B the default target.
        a2 = rec(A, payload={"rolled_back_from": B}, status_by=ACTIONS)
        self.assertEqual(pick_previous([rec(C), a2, rec(B), rec(A)]), A)

    def test_a_forged_rolled_back_from_cannot_steer_the_default_rollback(self):
        # A foreign row claiming B was rolled back from must not push bin/rollback's default target past B.
        deps = [rec(A), rec(C, creator=ACTIONS, payload={"rolled_back_from": B}), rec(B), rec(C)]
        self.assertEqual(pick_previous(deps), B)

    def test_live_cli_without_trusted_ignores_forged_rows(self):
        deps = [rec(C, creator=ACTIONS), rec(A)]
        with mock.patch.object(deploy_guard, "ledger", lambda *a, **k: deps), contextlib.redirect_stdout(io.StringIO()) as out:
            deploy_guard.main(["live", "--repo", "o/r", "--env", "staging"])
        self.assertEqual(out.getvalue().strip(), A)


class AgentMadeGreen(unittest.TestCase):
    """Item 2: a range that changes what defines the checks needs Blake's `deploy-approved` label, applied by
    his login after the PR merged (a merged PR can't change any more, so the label approves what shipped)."""

    def test_protected_paths(self):
        for p in (".github/workflows/ci.yml", ".github/CODEOWNERS", ".github/actions/x/action.yml", "Makefile",
                  "CODEOWNERS", "docs/CODEOWNERS", "scripts/ci_feed_postgres.sh", "mk/check.mk", "GNUmakefile",
                  "makefile"):
            with self.subTest(p=p):
                self.assertTrue(touches_protected([p]))
        self.assertFalse(touches_protected(["src/app.py", "docs/github.md", "scripts/deploy.sh"]))
        self.assertIsNone(touches_protected(None))

    def test_unapproved_protected_change_refuses(self):
        d = decide(ctx(protected=[{"pr": 9, "paths": [".github/workflows/ci.yml"], "approved": False}]))
        self.assertFalse(d["go"])
        self.assertTrue(d["message"].startswith("refused:"))
        self.assertIn("#9", d["message"])
        self.assertIn("deploy-approved", d["message"])

    def test_approved_protected_change_ships(self):
        self.assertTrue(decide(ctx(protected=[{"pr": 9, "paths": ["Makefile"], "approved": True}]))["go"])

    def test_a_commit_with_no_pr_refuses(self):
        d = decide(ctx(protected=[{"pr": None, "sha": C, "paths": ["Makefile"], "approved": False}]))
        self.assertFalse(d["go"])
        self.assertIn(C[:7], d["message"])

    def test_unknown_range_refuses(self):
        for c in (ctx(protected=None), {k: v for k, v in ctx().items() if k != "protected"}):
            with self.subTest(keys=sorted(c)):
                d = decide(c)
                self.assertFalse(d["go"])
                self.assertIn("cannot tell", d["message"])

    def test_rollback_and_first_deploy_are_not_held(self):
        self.assertTrue(decide(ctx(reason="rollback", sha=A, protected=None))["go"])
        self.assertTrue(decide(ctx(live_sha="", ledger_success_shas=[], protected=None))["go"])

    def test_cf_skip_still_skips_without_asking(self):
        d = decide(ctx(current_build=BUILD, live_build=BUILD, skippable=True,
                       protected=[{"pr": 9, "paths": [".github/workflows/ci.yml"], "approved": False}]))
        self.assertFalse(d["go"])
        self.assertTrue(d["message"].startswith("skip:"), d["message"])

    def test_cf_ship_is_held_too(self):
        d = decide(ctx(current_build=BUILD, live_build=BUILD, protected=[{"pr": 9, "paths": ["Makefile"], "approved": False}]))
        self.assertFalse(d["go"])

    def test_label_by(self):
        blake_after = ev("labeled", "deploy-approved", BLAKE, "2026-12-01T11:00:00Z")
        cases = [
            ([blake_after], True),
            ([ev("labeled", "deploy-approved", AGENT, "2026-12-01T11:00:00Z")], False),
            ([ev("labeled", "deploy-approved", ACTIONS, "2026-12-01T11:00:00Z")], False),
            ([ev("labeled", "deploy-approved", BLAKE, "2026-12-01T09:00:00Z")], False),  # before the merge
            ([blake_after, ev("unlabeled", "deploy-approved", AGENT, "2026-12-01T12:00:00Z")], False),
            ([blake_after, ev("labeled", "deploy-approved", AGENT, "2026-12-01T12:00:00Z")], False),
            ([blake_after, ev("labeled", "hotfix", AGENT, "2026-12-01T12:00:00Z")], True),
            ([ev("labeled", "deploy-approved", {"login": "blakejgruber"}, "2026-12-01T11:00:00Z")], False),
            ([{"event": "labeled", "label": {"name": "deploy-approved"}, "created_at": "2026-12-01T11:00:00Z"}], False),
            ([], False),
            (None, None),
            ({"message": "Not Found"}, None),
        ]
        for events, want in cases:
            with self.subTest(events=events):
                self.assertIs(label_by(events, "deploy-approved", since=MERGED), want)

    def _range(self, label_actor, **kw):
        compare = {"status": "ahead", "total_commits": 2, "commits": [{"sha": C}, {"sha": B}],
                   "files": [{"filename": "src/app.py"}, {"filename": ".github/workflows/ci.yml"}]}
        pulls = {C: [{"number": 8, "merged_at": MERGED, "base": {"ref": "main"}}],
                 B: [{"number": 9, "merged_at": MERGED, "base": {"ref": "main"}}]}
        events = {9: [ev("labeled", "deploy-approved", label_actor, "2026-12-01T11:00:00Z")]} if label_actor else {}
        args = {"compare": compare, "commits": {C: ["src/app.py"], B: [".github/workflows/ci.yml"]}, "pulls": pulls,
                "events": events, **kw}
        return gather_with([rec(A)], **args)

    def test_bot_edits_ci_and_its_pr_merges_green_the_guard_refuses(self):
        for actor in (None, AGENT, ACTIONS):
            with self.subTest(actor=actor):
                c, _ = self._range(actor)
                self.assertEqual(c["protected"], [{"pr": 9, "paths": [".github/workflows/ci.yml"], "approved": False}])
                d = decide(c)
                self.assertFalse(d["go"])
                self.assertIn("#9", d["message"])

    def test_blake_approved_range_ships(self):
        c, calls = self._range(BLAKE)
        self.assertEqual(c["protected"], [{"pr": 9, "paths": [".github/workflows/ci.yml"], "approved": True}])
        self.assertTrue(decide(c)["go"])
        self.assertFalse(any("/issues/8/" in p for p in calls))  # an unprotected PR costs no event reads

    def test_unreadable_range_refuses(self):
        many = {"status": "ahead", "total_commits": 300, "commits": [{"sha": B}], "files": [{"filename": "Makefile"}]}
        for name, kw in (("commits truncated", {"compare": many}),
                         ("compare unreadable", {"broken": ("/compare/",)}),
                         ("events unreadable", {"broken": ("/events",)}),
                         ("pulls unreadable", {"broken": (f"{B}/pulls",)})):
            with self.subTest(name):
                c, _ = self._range(BLAKE, **kw)
                if name == "events unreadable":
                    self.assertFalse(c["protected"][0]["approved"])
                else:
                    self.assertIsNone(c["protected"])
                self.assertFalse(decide(c)["go"])

    def test_a_protected_range_no_commit_accounts_for_is_unknown(self):
        # The range diff touches .github/ but no listed commit's own diff does (a merge resolution, say).
        c, _ = self._range(BLAKE, commits={C: ["src/app.py"], B: ["src/other.py"]})
        self.assertIsNone(c["protected"])
        self.assertFalse(decide(c)["go"])

    def test_blakes_label_from_before_the_merge_does_not_approve(self):
        # He labelled the open PR; an agent could have pushed more commits before it merged.
        early = {9: [ev("labeled", "deploy-approved", BLAKE, "2026-12-01T09:00:00Z")]}
        c, _ = self._range(BLAKE, events=early)
        self.assertFalse(c["protected"][0]["approved"])
        self.assertFalse(decide(c)["go"])

    def test_blake_removing_his_label_revokes_it(self):
        events = {9: [ev("labeled", "deploy-approved", BLAKE, "2026-12-01T11:00:00Z"),
                      ev("unlabeled", "deploy-approved", BLAKE, "2026-12-01T12:00:00Z")]}
        c, _ = self._range(BLAKE, events=events)
        self.assertFalse(c["protected"][0]["approved"])

    def test_a_commit_too_large_to_list_is_unknown(self):
        c, _ = self._range(BLAKE, commits={C: ["src/app.py"], B: [f"f{i}" for i in range(3000)]})
        self.assertIsNone(c["protected"])
        self.assertFalse(decide(c)["go"])

    def test_a_large_commit_is_read_page_by_page(self):
        c, calls = self._range(None, commits={C: ["src/app.py"], B: [f"f{i}" for i in range(250)] + ["Makefile"]})
        self.assertEqual(c["protected"], [{"pr": 9, "paths": ["Makefile"], "approved": False}])
        self.assertEqual(len([p for p in calls if f"/commits/{B}?" in p]), 3)

    def test_a_big_range_with_nothing_protected_still_ships(self):
        # The compare lists at most 300 files. A long hold or freeze on a busy repo gets there; it must not jam.
        big = {"status": "ahead", "total_commits": 2, "commits": [{"sha": C}, {"sha": B}],
               "files": [{"filename": f"src/f{i}.py"} for i in range(300)]}
        c, _ = self._range(None, compare=big, commits={C: [f"src/f{i}.py" for i in range(150)],
                                                       B: [f"src/f{i}.py" for i in range(150, 300)]})
        self.assertEqual(c["protected"], [])
        self.assertTrue(decide(c)["go"], decide(c)["message"])

    def test_a_big_range_is_judged_commit_by_commit(self):
        big = {"status": "ahead", "total_commits": 2, "commits": [{"sha": C}, {"sha": B}],
               "files": [{"filename": f"src/f{i}.py"} for i in range(300)]}
        for actor, go in ((None, False), (BLAKE, True)):
            with self.subTest(actor=actor):
                c, _ = self._range(actor, compare=big)
                self.assertEqual(c["protected"], [{"pr": 9, "paths": [".github/workflows/ci.yml"], "approved": go}])
                self.assertIs(decide(c)["go"], go)

    def test_a_rename_out_of_a_protected_path_counts(self):
        compare = {"status": "ahead", "total_commits": 1, "commits": [{"sha": B}],
                   "files": [{"filename": "old-ci.yml", "previous_filename": ".github/workflows/ci.yml"}]}
        c, _ = self._range(None, compare=compare,
                           commits={B: [{"filename": "old-ci.yml", "previous_filename": ".github/workflows/ci.yml"}]})
        self.assertEqual(c["protected"], [{"pr": 9, "paths": [".github/workflows/ci.yml"], "approved": False}])
        self.assertFalse(decide(c)["go"])

    def test_an_entry_without_a_clear_yes_refuses(self):
        for approved in (None, "yes", 1):
            with self.subTest(approved=approved):
                self.assertFalse(decide(ctx(protected=[{"pr": 9, "paths": ["Makefile"], "approved": approved}]))["go"])
        self.assertFalse(decide(ctx(protected=[{"pr": 9, "paths": ["Makefile"]}]))["go"])

    def test_direct_push_to_main_with_no_pr_refuses(self):
        c, _ = self._range(BLAKE, pulls={})
        self.assertIn({"pr": None, "sha": B, "paths": [".github/workflows/ci.yml"], "approved": False}, c["protected"])
        self.assertFalse(decide(c)["go"])

    def test_an_unmerged_or_other_base_pr_is_not_the_one_that_shipped(self):
        for p in ({"number": 9, "merged_at": None, "base": {"ref": "main"}},
                  {"number": 9, "merged_at": MERGED, "base": {"ref": "feature"}}):
            with self.subTest(p=p):
                c, _ = self._range(BLAKE, pulls={B: [p]})
                self.assertEqual(c["protected"][0]["pr"], None)
                self.assertFalse(decide(c)["go"])

    def test_a_range_off_the_checks_reads_no_commits(self):
        compare = {"status": "ahead", "total_commits": 1, "commits": [{"sha": B}], "files": [{"filename": "src/app.py"}]}
        c, calls = gather_with([rec(A)], compare=compare)
        self.assertEqual(c["protected"], [])
        self.assertTrue(decide(c)["go"])
        self.assertEqual([p for p in calls if "/compare/" not in p], [])


class BotLiftsFreeze(unittest.TestCase):
    """Item 3: a `hotfix` label lifts a freeze only when the newest event that applied it was Blake's."""

    def test_hotfix_by_blake_ships_through_a_freeze(self):
        self.assertTrue(decide(ctx(freezes=[42], pr_labels=["hotfix"], hotfix_trusted=True))["go"])

    def test_hotfix_by_anyone_else_does_not(self):
        d = decide(ctx(freezes=[42], pr_labels=["hotfix"], hotfix_trusted=False))
        self.assertFalse(d["go"])
        self.assertTrue(d["message"].startswith("refused:"), d["message"])  # loud: someone tried to lift a freeze
        self.assertIn("#42", d["message"])
        self.assertIn("not applied by Blake", d["message"])

    def test_unknown_labeller_does_not(self):
        for c in (ctx(freezes=[42], pr_labels=["hotfix"], hotfix_trusted=None),
                  {k: v for k, v in ctx(freezes=[42], pr_labels=["hotfix"]).items() if k != "hotfix_trusted"}):
            with self.subTest(keys=sorted(c)):
                d = decide(c)
                self.assertFalse(d["go"])
                self.assertIn("cannot tell who applied", d["message"])

    def test_gather_checks_who_applied_hotfix(self):
        for events, want in (([ev("labeled", "hotfix", AGENT, "t1")], False),
                             ([ev("labeled", "hotfix", BLAKE, "t1")], True),
                             ([ev("labeled", "hotfix", BLAKE, "t1"), ev("unlabeled", "hotfix", AGENT, "t2"),
                               ev("labeled", "hotfix", AGENT, "t3")], False)):
            with self.subTest(events=events):
                c, _ = gather_with([rec(A)], labels=["hotfix"], freezes=[42], events={12: events})
                self.assertIs(c["hotfix_trusted"], want)
                self.assertIs(decide(c)["go"], want)

    def test_unreadable_events_refuse(self):
        c, _ = gather_with([rec(A)], labels=["hotfix"], freezes=[42], broken=("/events",))
        self.assertIsNone(c["hotfix_trusted"])
        self.assertFalse(decide(c)["go"])

    def test_no_freeze_reads_no_events(self):
        c, calls = gather_with([rec(A)], labels=["hotfix"])
        self.assertTrue(decide(c)["go"])
        self.assertFalse(any("/events" in p for p in calls))

    def test_events_are_read_past_the_first_page(self):
        first = [ev("labeled", "other", BLAKE, "t0")] * 100
        pages = {1: first, 2: [ev("labeled", "hotfix", AGENT, "t1")]}
        seen = []

        def fake(path):
            seen.append(path)
            return pages.get(int(path.split("page=")[-1]), [])
        with mock.patch.object(deploy_guard, "gh_json", fake):
            got = deploy_guard.issue_events("o/r", 12)
        self.assertEqual(len(got), 101)
        self.assertEqual(label_by(got, "hotfix"), False)

    def test_too_many_event_pages_is_unknown(self):
        with mock.patch.object(deploy_guard, "gh_json", lambda p: [ev("labeled", "x", BLAKE, "t")] * 100):
            self.assertIsNone(deploy_guard.issue_events("o/r", 12))


if __name__ == "__main__":
    unittest.main()
