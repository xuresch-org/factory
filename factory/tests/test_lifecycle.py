"""Lifecycle decisions over parsed reports and observed facts."""

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import job as factory
import proof
from lifecycle import Effect, Facts, decide


class LifecycleTests(unittest.TestCase):
    def test_main_claim_does_not_reserve_paths(self):
        spec = (
            "## Requirements\nChange `src/used.py`.\n"
            "## Main claim\nKind: new\nStart: `example/page.html`\n"
            "Steps:\n1. Enter `fixture/sample.json`.\n"
            "## Acceptance criteria\nCheck `src/result.py`.\n"
        )
        files = {"src/used.py", "example/page.html", "fixture/sample.json", "src/result.py"}
        self.assertEqual(factory.paths_in_spec(spec, lambda p: "blob" if p in files else None),
                         ["src/used.py", "src/result.py"])

    def test_advice_and_explicit_target_share_destination_and_reason(self):
        cases = [
            ("gate", 1, Facts(gate={"verdict": "PASS", "commit": "abc"}, head="abc"),
             "review", "the gate passed"),
            ("gate", 1, Facts(gate={"verdict": "FAIL", "commit": "abc"}, head="abc"),
             "build", "gate FAIL (round 1 of 2)"),
            ("gate", 2, Facts(gate={"verdict": "FAIL", "commit": "abc"}, head="abc"),
             "needs-human", "gate FAIL (round 2 of 2)"),
            ("review", 1, Facts(reviews={"code": "PASS", "ux": "PASS"}),
             "approve", "every review passed"),
            ("review", 1, Facts(reviews={"code": "PASS", "ux": "CHANGES"}),
             "build", "reviews requested changes (ux)"),
            ("review", 2, Facts(reviews={"code": "PASS", "ux": "CHANGES"}),
             "needs-human", "review rounds exhausted (ux)"),
            ("review", 1, Facts(reviews={"code": "CHANGES"}, disputes=({"key": "code F1"},)),
             "needs-human", "code F1 stayed disputed"),
        ]
        for stage, number, facts, destination, reason in cases:
            with self.subTest(stage=stage, number=number, facts=facts):
                job = {"id": "fixture", "stage": stage, "round": number, "round_limit": 2}
                advice = decide(job, facts)
                self.assertEqual((advice.action, advice.stage, advice.reason), ("advance", destination, reason))
                self.assertEqual(decide(job, facts, target=destination), advice)
                wrong = "needs-human" if destination != "needs-human" else "build"
                refusal = decide(job, facts, target=wrong)
                self.assertEqual(refusal.action, "refuse")
                self.assertIn(reason, refusal.reason)
                self.assertFalse(refusal.effects)

    def test_unusable_gate_verdicts_call_for_a_rerun_without_effects(self):
        cases = [
            ("pending", None, "run the gate first"),
            ("PASS", "old", "another commit"),
            ("FAIL", None, "another commit"),
            ("invalid", "abc", "first line"),
            ("invalid", None, "first line"),
        ]
        for verdict, commit, reason in cases:
            for number in (1, 2):
                with self.subTest(verdict=verdict, commit=commit, number=number):
                    job = {"id": "fixture", "stage": "gate", "round": number, "round_limit": 2}
                    facts = Facts(gate={"verdict": verdict, "commit": commit}, head="abc")
                    advice = decide(job, facts)
                    self.assertEqual(advice.action, "rerun-gate")
                    self.assertIsNone(advice.stage)
                    self.assertIn(reason, advice.reason)
                    self.assertFalse(advice.effects)
                    for target in ("review", "build", "needs-human"):
                        refusal = decide(job, facts, target=target)
                        self.assertEqual(refusal.action, "refuse")
                        self.assertEqual(refusal.reason, advice.reason)
                        self.assertFalse(refusal.effects)

    def test_merge_recovery_compares_the_current_round_to_the_limit(self):
        for number, destination in ((1, "build"), (2, "needs-human")):
            with self.subTest(round=number):
                job = {"id": "fixture", "stage": "merging", "round": number, "round_limit": 2}
                facts = Facts(merge_outcome="recoverable", merge_reason="The base conflicts.")
                transition = decide(job, facts)
                self.assertEqual((transition.stage, transition.reason), (destination, "The base conflicts."))
                self.assertEqual(decide(job, facts, target=destination), transition)

    def test_rewind_keeps_or_renews_the_round_allowance(self):
        for limit, expected in ((2, 5), (9, 9)):
            with self.subTest(limit=limit):
                job = {"id": "fixture", "stage": "review", "round": 2, "round_limit": limit}
                rewind = decide(job, target="build", intent="rewind", max_rounds=3)
                self.assertEqual((rewind.action, rewind.stage), ("rewind", "build"))
                self.assertIn(Effect("reset_after_feedback", (expected,)), rewind.effects)


class ProofTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.repo = self.root / "repo"
        self.remote = self.root / "origin.git"
        self.worktree = self.root / "worktree"
        self.fake = self.root / "fake"
        self.fake.mkdir()
        self.real_git = shutil.which("git")
        self.git("init", "-q", "--initial-branch=main", self.repo, cwd=self.root)
        self.git("init", "-q", "--bare", self.remote, cwd=self.root)
        self.git("config", "user.email", "factory@example.test")
        self.git("config", "user.name", "Factory Test")
        self.git("config", "commit.gpgsign", "false")
        self.git("remote", "add", "origin", self.remote)
        self.git("commit", "-qm", "base", "--allow-empty")
        self.base = self.git("rev-parse", "HEAD")
        self.git("worktree", "add", "-qb", "job", self.worktree)
        (self.worktree / "index.html").write_text("Reviewed page")
        self.git("add", "index.html", cwd=self.worktree)
        self.git("commit", "-qm", "head", cwd=self.worktree)
        self.head = self.git("rev-parse", "HEAD", cwd=self.worktree)
        jobs = self.root / "jobs"
        self.folder = jobs / "17-proof"
        (self.folder / "round-1").mkdir(parents=True)
        self.job = {
            "id": "17-proof", "issue": "17", "stage": "approve", "round": 1, "round_limit": 2,
            "base": "main", "base_ref": "main", "worktree": str(self.worktree), "branch": "job",
            "pr": 17, "pr_url": "https://github.com/acme/demo/pull/17", "review_head": self.head,
            "reviews": {"code": "PASS"}, "history": [{"stage": "approve", "round": 1, "t": 1}],
        }
        self.config = dict(factory.CONFIG, codegraph="off", worktree_setup="", worktree_teardown="",
                           proof="auto", proof_skip=[], proof_evidence="branch",
                           worktree_cache_dirs=[], keep_open_roles=[])
        real_run = factory.run
        stack.enter_context(patch.object(factory, "run", lambda cmd, cwd=self.repo, **kw: real_run(cmd, cwd, **kw)))
        stack.enter_context(patch.multiple(factory, REPO=self.repo, JOBS=jobs, GITHUB=True, CONFIG=self.config))
        stack.enter_context(patch.dict(os.environ, PATH=f"{self.fake}:{os.environ['PATH']}",
                                       PROOF_TEST_ROOT=str(self.root), PROOF_TEST_HEAD=self.head,
                                       REAL_GIT=self.real_git, ORCA_CLI_COMMAND=str(self.fake / "orca")))
        self.executable("git", """
import os, sys
from pathlib import Path
root = Path(os.environ["PROOF_TEST_ROOT"])
if sys.argv[1] == "push":
    with (root / "pushes").open("a") as out:
        print(" ".join(sys.argv[1:]), file=out)
    if (root / "reject-push").exists():
        sys.exit("branch rules reject this push")
    race = root / "race-push"
    if race.exists():
        import subprocess
        race.unlink()
        git = os.environ["REAL_GIT"]
        tree = subprocess.check_output([git, "mktree"], input=b"").decode().strip()
        commit = subprocess.check_output([git, "commit-tree", tree, "-m", "competing proof"]).decode().strip()
        subprocess.check_call([git, "push", "origin", f"{commit}:refs/heads/factory-evidence"])
os.execv(os.environ["REAL_GIT"], [os.environ["REAL_GIT"], *sys.argv[1:]])
""")
        self.executable("gh", """
import json, os, sys
from pathlib import Path
root = Path(os.environ["PROOF_TEST_ROOT"])
args = sys.argv[1:]
body = root / "pr-body"
if args[:2] == ["pr", "view"]:
    if args[-1] == "body":
        print(json.dumps({"body": body.read_text()}))
    else:
        print(json.dumps({"headRefOid": os.environ["PROOF_TEST_HEAD"], "statusCheckRollup": [
            {"context": "factory/proof", "state": "FAILURE"},
            {"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]}))
elif args[:2] == ["pr", "edit"]:
    if (root / "reject-pr-edit").exists():
        sys.exit("temporary PR edit error")
    body.write_text(args[-1])
elif args[0] == "api":
    if (root / "reject-status").exists():
        sys.exit("temporary status error")
    with (root / "statuses").open("a") as out:
        print(" ".join(args), file=out)
else:
    sys.exit(f"unexpected gh arguments: {args}")
""")
        self.executable("orca", """
import json, os, sys
from pathlib import Path
if sys.argv[2] == "worker-start":
    (Path(os.environ["PROOF_TEST_ROOT"]) / "prompt").write_text(sys.stdin.read())
    print(json.dumps({"ok": True, "result": {"dispatchId": "test-dispatch"}}))
elif sys.argv[2] == "send":
    (Path(os.environ["PROOF_TEST_ROOT"]) / "message").write_text(sys.argv[sys.argv.index("--body") + 1])
    print(json.dumps({"ok": True, "result": {"messageId": "test-message"}}))
else:
    print(json.dumps({"ok": True, "result": {"stage": "settled"}}))
""")
        (self.root / "pr-body").write_text("Existing PR description\n")

    def git(self, *args, cwd=None):
        return subprocess.check_output([self.real_git, *args], cwd=cwd or self.repo,
                                       text=True, stderr=subprocess.PIPE).strip()

    def executable(self, name, source):
        path = self.fake / name
        path.write_text(f"#!{sys.executable}\n{source.lstrip()}")
        path.chmod(0o755)

    def install_checkout_only_push_hook(self):
        hooks = self.root / "hooks"
        hooks.mkdir()
        self.git("config", "core.hooksPath", hooks)
        hook = hooks / "pre-push"
        hook.write_text('#!/bin/sh\nwhile read -r local_ref sha remote_ref remote_sha; do\n'
                        '    if [ "$sha" != "$(git rev-parse HEAD)" ]; then\n'
                        '        echo "check out the commit being pushed" >&2\n'
                        '        exit 1\n'
                        '    fi\n'
                        'done\n')
        hook.chmod(0o755)

    def spec(self, kind, extra=""):
        (self.folder / "spec.md").write_text(f"## Main claim\nKind: {kind}\n{extra}")

    def report(self, state, *, kind="new", head=None, evidence=""):
        path = factory.proof_path(self.job)
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"PROOF: {state}\nHead: {head or self.head}\nBase: {self.base}\nKind: {kind}\n"
                        "Before: differs\nClaim: Open the Reviewed page\n\n"
                        f"## Steps\n1. Open the home page\n## Evidence\n{evidence}\n"
                        "## Failure\nShow the page title.\n## Blocked\nLogin unavailable.\n")
        return path.parent

    def next(self):
        return factory.next_approve(self.job, 1)[0]

    def start_approver(self):
        with patch.object(factory, "base_preflight", return_value=None), \
                patch.object(factory, "job_brief", return_value=self.folder / "approver.md"), \
                patch.object(factory, "open_default_questions", return_value=None):
            factory.start_worker(self.job, "approver", "")

    @staticmethod
    def finish(job, stage, _reason):
        job["stage"] = stage
        job["history"].append({"stage": stage, "round": job["round"], "t": 2})
        return job

    def test_proof_gates_approval_and_records_result_before_merging(self):
        self.spec("new")
        (self.folder / "decision.md").write_text("APPROVE\n")
        facts = factory.observe_transition(self.job, "merging")
        self.assertEqual(facts.proof, factory.jobfiles.PENDING)
        decision = decide(self.job, facts, target="merging")
        self.assertEqual(decision.action, "refuse")
        self.assertIn("needs a proof report", decision.reason)
        factory.note_worker(self.job, "prover", "test-dispatch", "started")
        with patch.object(factory, "dispatch_state", return_value="running"):
            for has_report in (False, True):
                if has_report:
                    self.report("PROVEN")
                facts = factory.observe_transition(self.job, "merging")
                decision = decide(self.job, facts, target="merging")
                self.assertEqual((decision.action, decision.reason), ("refuse", "the prover is still running"))
        facts = factory.observe_transition(self.job, "merging")
        self.assertEqual(facts.proof, "PROVEN")
        decision = decide(self.job, facts, target="merging")
        self.assertEqual(decision.stage, "merging")
        self.assertEqual(decision.effects[:2], (Effect("record_proof"), Effect("record_approval", ("approver",))))

    def test_prover_can_restart_after_settling_without_a_valid_report(self):
        self.spec("new")
        factory.note_worker(self.job, "prover", "test-dispatch", "started")
        with patch.object(factory, "dispatch_state", return_value="running"):
            with self.assertRaisesRegex(factory.Refused, "proof is running"):
                factory.start_worker(self.job, "prover", "")
        self.report("PROVEN", head=self.base)
        with patch.object(factory, "job_brief", return_value=self.folder / "prover.md"):
            factory.start_worker(self.job, "prover", "")
        self.assertTrue((self.root / "prompt").is_file())
        self.report("PROVEN")
        with self.assertRaisesRegex(factory.Refused, "already reported"):
            factory.start_worker(self.job, "prover", "")

    def test_missing_claim_none_opt_out_and_path_skip(self):
        for kind, flags, expected in [
            (None, {}, "no Main claim"), ("none", {}, "Kind: none"),
            ("new", {"proof": "off"}, "proof is off"),
            ("new", {"proof_skip": ["*.html"]}, "match proof_skip"),
            ("new", {"proof_skip": ["*.md"]}, None),
        ]:
            with self.subTest(kind=kind, flags=flags), patch.dict(self.config, flags, clear=False):
                if kind:
                    self.spec(kind)
                else:
                    (self.folder / "spec.md").write_text("## Notes\nKind: new")
                if expected:
                    self.assertIn(expected, factory.proof_record(self.job)["why"])
                    with patch.object(factory, "base_preflight", return_value=None):
                        self.assertEqual(self.next()[1].split()[-1], "approver")
                else:
                    self.assertEqual(self.next()[1].split()[-1], "prover")

    def test_failed_proof_returns_to_build_and_archives_the_failure(self):
        self.spec("new")
        self.report("FAILED")
        factory.round_dir(self.job).joinpath("ci.md").touch()
        self.assertEqual(self.next(), ("advance", "factory/bin/job advance 17-proof build"))

        with patch.object(factory, "finish_transition", side_effect=self.finish):
            factory.advance(self.job, "build")
        self.assertEqual((self.job["stage"], self.job["round"]), ("build", 2))
        self.assertTrue((self.folder / "round-1/proof/proof.md").is_file())
        self.assertFalse(factory.proof_path(self.job).exists())
        self.assertIn("round-1/proof/proof.md", factory.build_message(self.job))
        self.assertIn("state=failure", (self.root / "statuses").read_text())
        (self.worktree / "index.html").write_text("Fixed page")
        self.git("commit", "-qam", "fix the main claim", cwd=self.worktree)
        head = self.git("rev-parse", "HEAD", cwd=self.worktree)
        self.job.update(review_head=head)
        self.finish(self.job, "approve", "round two reviewed")
        self.assertEqual(self.next(), ("start", "factory/bin/job start 17-proof prover"))
        with patch.object(factory, "job_brief", return_value=self.folder / "prover.md"):
            factory.start_worker(self.job, "prover", "")
        self.assertIn(f"Head: {head}.", (self.root / "prompt").read_text())

    def test_failed_proof_at_round_limit_escalates(self):
        self.spec("new")
        self.report("FAILED")
        self.job["round_limit"] = 1
        self.assertEqual(self.next(), ("advance", "factory/bin/job advance 17-proof needs-human"))
        with patch.object(factory, "finish_transition", side_effect=self.finish), patch.multiple(
                factory, request_human=lambda _: None, resume_ticket=lambda _: None,
                sync=lambda job: job, operator=lambda: "operator", absorb_comments=lambda _: None):
            factory.advance(self.job, "needs-human")
            factory.round_dir(self.job).joinpath("ci.md").touch()
            self.config["review_skip"] = {}
            factory.cmd_feedback(self.job, "Use the title specified by the operator.")
        self.assertEqual(self.job["stage"], "build")
        self.assertTrue((self.folder / "round-1/proof/proof.md").is_file())
        self.assertIn("feedback-1.md", factory.build_message(self.job))

    def test_blocked_and_proven_let_the_approver_start(self):
        self.spec("New")
        with self.assertRaisesRegex(factory.Refused, "needs a proof report"):
            factory.start_worker(self.job, "approver", "")
        self.report("PROVEN", head=self.base)
        self.assertEqual(self.next()[1].split()[-1], "prover")
        for state in ("BLOCKED", "PROVEN"):
            self.report(state)
            with patch.object(factory, "base_preflight", return_value=None):
                self.assertEqual(self.next()[1].split()[-1], "approver")
                factory.record_proof(self.job)
            self.assertEqual(self.job["proof"]["state"], state)
            self.assertIn("state=success", (self.root / "statuses").read_text().splitlines()[-1])
        self.assertIn("description=blocked: not proven", (self.root / "statuses").read_text())

    def test_changed_proof_dispatches_with_detached_base_and_cleans_up(self):
        self.spec("changed")
        self.config["worktree_setup"] = 'printf "%s" "$FACTORY_WORKTREE"'
        self.config["worktree_teardown"] = 'printf "%s" "$FACTORY_WORKTREE"'
        with patch.object(factory, "job_brief", return_value=self.folder / "prover.md"):
            factory.start_worker(self.job, "prover", "")
        base = factory.proof_base_worktree(self.job)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=base), self.base)
        self.assertEqual(self.git("branch", "--show-current", cwd=base), "")
        prompt = (self.root / "prompt").read_text()
        self.assertIn(f"Port: {factory.role_port(self.job, 'reviewer-ux')}. Base worktree: {base}. "
                      f"Base port: {factory.role_port(self.job, 'reviewer-ui')}.", prompt)
        self.assertIn(f"Head: {self.head}. Base commit: {self.base}.", prompt)
        self.assertIn(str(base), factory.proof_path(self.job).with_name("base-setup.log").read_text())
        self.report("PROVEN", kind="changed")
        factory.record_proof(self.job)
        self.assertFalse(base.exists())
        self.assertIn(str(base), factory.proof_path(self.job).with_name("base-teardown.log").read_text())
        factory.prepare_proof_base(self.job)
        factory.cleanup_transition(self.job)
        self.assertFalse(base.exists())

    def test_publishes_orphan_evidence_pr_block_and_status_outside_ci(self):
        self.spec("changed")
        folder = self.report("PROVEN", kind="Changed", evidence=
                             "- `before-1-home.png` — Old page\n- `after-1-home.png`: New page\n"
                             "- `after-2-phone.png` - Phone\n- `after-contact.png` — Contact sheet\n"
                             "- `after.webm` — Video\n- `secret.png` — Linked file\n")
        for name in ("before-1-home.png", "after-1-home.png", "after-contact.png", "after.webm"):
            (folder / name).write_bytes(name.encode())
        (folder / "after-2-phone.png").write_bytes(b"x" * (proof.MB + 1))
        (folder / "secret.png").symlink_to(self.worktree / "index.html")
        (self.repo / "staged").touch()
        self.git("add", "staged")
        staged = self.git("diff", "--cached", "--name-only")
        self.install_checkout_only_push_hook()
        rejected = subprocess.run([self.real_git, "push", "origin", f"{self.head}:refs/heads/job"],
                                  cwd=self.repo, capture_output=True, text=True)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("check out the commit being pushed", rejected.stderr)
        self.start_approver()
        tip = self.git("rev-parse", proof.REF, cwd=self.remote)
        paths = self.git("ls-tree", "-r", "--name-only", tip, cwd=self.remote).splitlines()
        prefix = f"{self.job['id']}/{self.head[:7]}"
        self.assertEqual(paths, [f"{prefix}/{name}" for name in
                         ("after-1-home.png", "after-contact.png", "after.webm", "before-1-home.png")])
        self.assertEqual(self.git("rev-list", "--count", tip, cwd=self.remote), "1")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.worktree), self.head)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), staged)
        body = (self.root / "pr-body").read_text()
        self.assertIn("Existing PR description", body)
        self.assertEqual(body.count("<!-- factory:proof -->"), 1)
        self.assertIn(f"**PROVEN** on `{self.head[:7]}`", body)
        self.assertIn(f"Before: differs ({self.base})", body)
        self.assertIn("| Before | After |", body)
        self.assertIn(f"![New page](https://github.com/acme/demo/blob/{tip}/{prefix}/after-1-home.png?raw=true)", body)
        self.assertIn("![Contact sheet]", body)
        self.assertIn(f"[after.webm](https://github.com/acme/demo/blob/{tip}/{prefix}/after.webm?raw=true)", body)
        self.assertIn("`proof/after-2-phone.png` (local only)", body)
        self.assertIn("`proof/secret.png` (local only)", body)
        self.assertIn(f"statuses/{self.head} -f context=factory/proof -f state=success",
                      (self.root / "statuses").read_text())
        self.assertTrue(factory.ci_status(self.job).startswith("CI: PASS"))
        self.assertNotIn("factory/proof", factory.ci_status(self.job))
        self.assertEqual(factory.classify_checks([{"context": proof.CONTEXT, "state": "pending"}], self.head)
                         ["verdict"], "NONE")
        self.assertEqual((self.root / "pushes").read_text().count("push "), 1)

    def test_push_refusal_and_opt_out_post_text_in_a_single_block(self):
        self.spec("new")
        folder = self.report("PROVEN", evidence="- `after-1-home.png` — New page")
        (folder / "after-1-home.png").write_bytes(b"image")
        (self.root / "reject-push").touch()
        self.start_approver()
        self.assertIn(proof.TEXT_FALLBACK, (self.root / "prompt").read_text())
        fallback = (self.root / "pr-body").read_text()
        self.assertEqual(fallback.count("<!-- factory:proof -->"), 1)
        self.assertIn(f"**PROVEN** on `{self.head[:7]}`", fallback)
        self.assertIn("`proof/after-1-home.png` (local only)", fallback)
        self.assertNotIn("![New page]", fallback)
        self.assertIn(f"statuses/{self.head} -f context=factory/proof -f state=success",
                      (self.root / "statuses").read_text())
        with patch.object(factory, "next_steps", side_effect=lambda _: []), \
                patch.object(factory, "check_comments", return_value=False), \
                patch.object(factory, "comments_tell", return_value=None):
            tell = ("tell", proof.TEXT_FALLBACK)
            with patch.object(factory, "busy", return_value="merge in progress"):
                self.assertNotIn(tell, factory.steps_and_comments(self.job))
            self.assertIn(tell, factory.steps_and_comments(self.job))
            self.job = factory.jobfiles.load_job(factory.JOBS, self.job["id"])
            self.assertNotIn(tell, factory.steps_and_comments(self.job))
        factory.record_proof(self.job)
        self.job.pop("proof")
        self.config["proof_evidence"] = "off"
        factory.record_proof(self.job)
        self.assertNotIn("evidence_fallback", self.job["proof"])
        body = (self.root / "pr-body").read_text()
        self.assertEqual(body.count("<!-- factory:proof -->"), 1)
        self.assertIn("`proof/after-1-home.png` (local only)", body)
        self.assertEqual((self.root / "pushes").read_text().count("push "), 1)

    def test_approver_knows_whether_the_nit_round_is_spent(self):
        self.spec("none")
        self.start_approver()
        self.assertIn("has not spent its nit round", (self.root / "prompt").read_text())
        self.job["nit_round"] = {"round": 1, "items": {}}
        self.start_approver()
        with patch.object(factory, "job_brief", return_value=self.folder / "approver.md"):
            factory.cmd_send(self.job, "approver", "Continue approval.")
        for path in ("prompt", "message"):
            content = (self.root / path).read_text()
            self.assertIn("nit round is already spent", content)
            self.assertIn("REBUILD with `## Critical findings`", content)
            self.assertIn("`## Notes for later`", content)

    def test_approver_sees_fallback_even_if_a_github_post_fails(self):
        self.spec("new")
        folder = self.report("PROVEN", evidence="- `after-1-home.png` — New page")
        (folder / "after-1-home.png").write_bytes(b"image")
        (self.root / "reject-push").touch()
        for failure in ("reject-pr-edit", "reject-status"):
            with self.subTest(failure=failure):
                marker = self.root / failure
                marker.touch()
                self.start_approver()
                saved = factory.jobfiles.load_job(factory.JOBS, self.job["id"])
                self.assertTrue(saved["proof"]["evidence_fallback"])
                self.assertTrue(saved["proof"]["publication_pending"])
                self.assertIn(proof.TEXT_FALLBACK, (self.root / "prompt").read_text())
                with patch.object(factory, "next_steps", side_effect=lambda _: []), \
                        patch.object(factory, "check_comments", return_value=False), \
                        patch.object(factory, "comments_tell", return_value=None):
                    self.assertIn(("tell", proof.TEXT_FALLBACK), factory.steps_and_comments(self.job))
                    marker.unlink()
                    factory.record_proof(self.job)
                    self.assertTrue(self.job["proof"]["evidence_fallback"])
                    self.assertNotIn("publication_pending", self.job["proof"])
                    self.assertNotIn(("tell", proof.TEXT_FALLBACK), factory.steps_and_comments(self.job))
                self.job.pop("proof")

    def test_failed_publication_is_eligible_for_retry(self):
        self.spec("new")
        self.report("PROVEN")
        for failure in ("reject-pr-edit", "reject-status"):
            with self.subTest(failure=failure):
                self.job.pop("proof", None)
                marker = self.root / failure
                marker.touch()
                factory.record_proof(self.job)
                self.assertNotIn("proof", self.job)
                marker.unlink()
                factory.record_proof(self.job)
                self.assertEqual(self.job["proof"]["state"], "PROVEN")
                self.assertEqual((self.root / "pr-body").read_text().count("<!-- factory:proof -->"), 1)

    def test_evidence_image_count_and_total_size_caps(self):
        folder = self.report("PROVEN")
        names = [f"after-{n}-page.png" for n in range(13)]
        for name in names:
            (folder / name).write_bytes(b"x")
        self.assertEqual([path.name for path in proof.uploadable(folder, names)], names[:12])
        for name in names:
            with (folder / name).open("wb") as file:
                file.truncate(proof.MB)
        self.assertEqual([path.name for path in proof.uploadable(folder, names)], names[:6])

    def test_prune_keeps_recent_jobs_and_writes_an_orphan(self):
        folder = self.report("PROVEN")
        path = folder / "after-1-home.png"
        path.write_bytes(b"image")
        branch = proof.EvidenceBranch(self.repo)
        with patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"}):
            old, _ = branch.publish("12-old", self.head, [path])
        recent, _ = branch.publish("17-proof", self.head, [path])
        self.assertEqual(self.git("rev-parse", f"{recent}^", cwd=self.remote), old)
        self.install_checkout_only_push_hook()
        self.assertEqual(branch.prune(7), 1)
        tip = self.git("rev-parse", proof.REF, cwd=self.remote)
        self.assertEqual(self.git("rev-list", "--count", tip, cwd=self.remote), "1")
        self.assertEqual(self.git("ls-tree", "-r", "--name-only", tip, cwd=self.remote),
                         f"17-proof/{self.head[:7]}/after-1-home.png")
        self.assertEqual(branch.prune(7), 0)

    def test_evidence_push_retries_once_after_a_competing_push(self):
        path = self.report("PROVEN") / "after-1-home.png"
        path.write_bytes(b"image")
        (self.root / "race-push").touch()
        commit, prefix = proof.EvidenceBranch(self.repo).publish("17-proof", self.head, [path])
        self.assertEqual(self.git("rev-list", "--count", commit, cwd=self.remote), "2")
        self.assertEqual(self.git("show", f"{commit}:{prefix}{path.name}", cwd=self.remote), "image")
        self.assertEqual((self.root / "pushes").read_text().count("push "), 2)

    def test_local_tracker_records_verdict_without_publishing(self):
        self.spec("new")
        self.report("BLOCKED")
        with patch.object(factory, "GITHUB", False), patch.object(factory, "TICKETS") as tickets:
            factory.record_proof(self.job)
        tickets.comment.assert_called_once_with("17", "### Factory proof\n\n**BLOCKED** — Login unavailable.")
        self.assertFalse((self.root / "pushes").exists())
        self.assertFalse((self.root / "statuses").exists())
