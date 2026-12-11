"""Decide a job's next transition from parsed reports and observed facts."""

from dataclasses import dataclass, field

from jobfiles import PENDING

TERMINAL = {"merged", "rejected"}
WAITING = {"needs-info", "needs-human", "paused"}
REJECTABLE = {"spec", "build", "gate", "review", "approve"}
REWINDABLE = REJECTABLE | {"paused", "needs-human"}
EXTRA_CONFLICT_ROUNDS = 2

TRANSITIONS = {
    "intake": {"needs-info", "rejected", "spec", "build", "needs-human"},
    "needs-info": {"intake", "rejected"},
    "spec": {"build", "rejected", "needs-human"},
    "build": {"gate", "needs-human", "rejected"},
    "gate": {"review", "build", "needs-human", "rejected"},
    "review": {"approve", "build", "needs-human", "rejected"},
    "approve": {"merging", "build", "needs-human", "rejected"},
    "merging": {"needs-human", "build"},
    "needs-human": {"build", "rejected", "merging"},
    "paused": {"rejected"},
}


@dataclass(frozen=True)
class Facts:
    report: str | None = None
    problem: str | None = None
    protected: tuple = ()
    inline_spec: str | None = None
    inline_spec_base: str | None = None
    intake_why: str | None = None
    slices: list[dict] | None = None
    gate: dict | None = None
    head: str | None = None
    dirty: bool = False
    builder_answers: dict | None = None
    pull_request: dict | None = None
    reviews: dict = field(default_factory=dict)
    review_problems: dict = field(default_factory=dict)
    review_ci: str | None = None
    disputes: tuple = ()
    continues_left: bool = False
    replied: bool = False
    rejection: bool = False
    approval: bool = False
    feedback: bool = False
    merge_only_feedback: bool = False
    merged: bool = False
    merge_outcome: str | None = None
    merge_reason: str | None = None
    critical_findings: str | None = None
    proof: str | None = None
    nits: dict = field(default_factory=dict)
    nit_notes: tuple = ()


@dataclass(frozen=True)
class Effect:
    name: str
    args: tuple = ()


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    stage: str | None = None
    effects: tuple[Effect, ...] = ()
    legacy_target: str | None = None


def rounds_left(job):
    return max(0, job["round_limit"] - job["round"])


def nit_round_available(job):
    return rounds_left(job) > 0 and not job.get("nit_round")


def _round_reason(job):
    return f'round {job["round"]} of {job["round_limit"]}'


def _transition(stage, reason, *effects, legacy_target=None):
    if stage == "needs-human":
        effects += (Effect("request_human"),)
    if stage in TERMINAL:
        effects += (Effect("cleanup"),)
    return Decision("advance", reason, stage, effects + (Effect("finish"),), legacy_target)


def _rewind(job, target, max_rounds, facts):
    if target not in {"intake", "spec", "build"}:
        return Decision("refuse", "rewind to intake, spec or build")
    from_merge = job["stage"] == "merging" and target == "build"
    if from_merge:
        if facts.merged:
            return Decision("refuse", "the pull request is already merged" if job.get("pr")
                            else "the branch is already merged")
        if not rounds_left(job):
            return Decision("refuse", "the job has reached its round limit")
    elif job["stage"] not in REWINDABLE:
        return Decision("refuse", f'{job["id"]} is in {job["stage"]}; '
                        f'only {", ".join(sorted(REWINDABLE))} jobs can be rewound')
    allowance = job["round_limit"] if from_merge else max(job["round_limit"], job["round"] + max_rounds)
    effects = (Effect("reset_after_feedback", (allowance,)),)
    if target == "build":
        effects += (Effect("next_round"), Effect("sync_with_base"))
    if from_merge and facts.nits:
        effects += (Effect("open_nit_round", (facts.nits,)),)
    return Decision("rewind", "the operator requested a rewind", target, effects)


def _gate(job, facts):
    gate = facts.gate or {}
    verdict = gate.get("verdict", PENDING)
    if verdict == PENDING:
        return Decision("rerun-gate", f'run the gate first: factory/bin/gate {job["id"]}')
    if verdict not in {"PASS", "FAIL"}:
        return Decision("rerun-gate", "checks.md's first line isn't `GATE: PASS` or `GATE: FAIL`; run the gate again")
    if gate.get("commit") != facts.head or facts.head is None:
        return Decision("rerun-gate", "checks.md was written for another commit; run the gate again")
    report = Effect("publish_round_report")
    if verdict == "PASS":
        return _transition("review", "the gate passed", report, Effect("open_review", (facts.head,)))
    ci = Effect("record_round_ci", (facts.head,))
    if rounds_left(job):
        return _transition("build", f"gate FAIL ({_round_reason(job)})", report, ci, Effect("next_round"))
    reason = (f'The gate failed in round {job["round"]}, the last allowed round. '
              f'See round-{job["round"]}/checks.md.')
    return _transition("needs-human", f"gate FAIL ({_round_reason(job)})", report, ci, Effect("escalate", (reason,)))


def _review(job, facts):
    missing = [lens for lens, verdict in facts.reviews.items() if verdict == PENDING]
    if missing:
        return Decision("refuse", f'round {job["round"]} is missing reviews from: {", ".join(missing)}')
    if facts.review_problems:
        lens, why = next(iter(facts.review_problems.items()))
        return Decision("refuse", f"review-{lens}.md doesn't count: {why}. Send the reviewer-{lens} worker this message.")
    invalid = [lens for lens, verdict in facts.reviews.items() if verdict not in {"PASS", "CHANGES"}]
    if invalid:
        return Decision("refuse", f'invalid Verdicts from: {", ".join(invalid)}')
    if facts.dirty:
        return Decision("refuse", "the worktree changed during review; a reviewer edited files")
    if facts.head != job.get("review_head"):
        return Decision("refuse", "HEAD moved during review; a reviewer committed")
    changes = tuple(lens for lens, verdict in facts.reviews.items() if verdict == "CHANGES")
    record = (Effect("record_review_verdicts", (facts.reviews,)),
              Effect("record_round_ci", (facts.head, facts.review_ci)))
    pr = Effect("update_pr_review")
    deferred = Effect("record_nit_notes", (facts.nit_notes + tuple(facts.nits.values()),))
    outside = Effect("record_nit_notes", (facts.nit_notes,))
    if not changes:
        notes = outside if nit_round_available(job) else deferred
        if facts.review_ci and facts.review_ci.startswith("CI: FAIL\n"):
            rerun = ((job.get("ci_reruns") or {}).get(facts.head) or {}).get("runs")
            state = "CI: FAIL after rerun" if rerun else "CI: FAIL"
            reason = f'{state} on PR #{job["pr"]}. See round-{job["round"]}/ci.md.'
            if rounds_left(job):
                return _transition("build", reason, *record, notes, Effect("remember_reviewed", (True,)),
                                   Effect("next_round"), pr, legacy_target="approve")
            reason += " The job has reached its round limit."
            return _transition("needs-human", reason, *record, notes, Effect("escalate", (reason,)), pr,
                               legacy_target="approve")
        if nit_round_available(job) and facts.nits:
            return _nit_round(facts, *record, pr, legacy_target="approve")
        return _transition("approve", "every review passed", *record, notes, Effect("open_approval"), pr)
    if facts.disputes:
        keys = ", ".join(dispute["key"] for dispute in facts.disputes)
        return _transition("needs-human", f"{keys} stayed disputed", *record, deferred,
                           Effect("escalate_disputes", (facts.disputes,)), pr)
    if rounds_left(job):
        return _transition("build", f"reviews requested changes ({', '.join(changes)})", *record,
                           outside, Effect("maybe_fall_back", (changes,)), Effect("remember_reviewed"),
                           Effect("next_round"), Effect("carry_review_nits", (facts.nits,)), pr)
    reason = (f'Review rounds exhausted. Outstanding CHANGES in round-{job["round"]}/ '
              f'from: {", ".join(changes)}.')
    return _transition("needs-human", f"review rounds exhausted ({', '.join(changes)})",
                       *record, deferred, Effect("escalate", (reason,)), pr)


def _nit_round(facts, *effects, legacy_target):
    return _transition("build", "address small findings in this job", *effects,
                       Effect("record_nit_notes", (facts.nit_notes,)), Effect("remember_reviewed"),
                       Effect("next_round"), Effect("open_nit_round", (facts.nits,)), legacy_target=legacy_target)


def _merge_failure(job, facts):
    reason = facts.merge_reason
    conflict = facts.merge_outcome == "conflict"
    at_gate = job["stage"] == "gate"
    ci_failed = facts.merge_outcome == "ci-fail"
    reviewed = () if at_gate else (Effect("remember_reviewed", ("merge" if ci_failed else False,)),)
    head = facts.head if at_gate else job.get("review_head")
    ci = (Effect("record_round_ci", (head,)),) if head else ()
    if conflict or facts.merge_outcome in {"recoverable", "ci-fail"}:
        extra = conflict and job.get("merge_conflict_rounds", 0) < EXTRA_CONFLICT_ROUNDS
        if extra or rounds_left(job):
            allowance = (Effect("grant_conflict_round"),) if extra else ()
            return _transition("build", reason, *reviewed, *ci, *allowance, Effect("next_round"),
                               Effect("record_merge_failure", (reason,)), legacy_target="needs-human" if conflict else None)
    keep = reviewed if conflict else ()
    escalation = Effect("escalate", (reason, True)) if conflict else Effect("escalate", (reason,))
    return _transition("needs-human", reason, *keep, *(ci if at_gate else ()), escalation)


def _progression(job, facts, target, max_rounds):
    stage, report = job["stage"], facts.report
    if target == "merged":
        if facts.merged:
            return _transition("merged", "the job is merged", Effect("close_merged"))
        return Decision("refuse", facts.problem or "the job isn't merged")
    if target == "rejected" and (stage != "intake" or facts.rejection):
        if facts.rejection:
            return _transition("rejected", "the operator rejected the job", Effect("reject"))
        return Decision("refuse", "use `job reject` to reject a job")
    if facts.problem:
        return Decision("refuse", facts.problem)

    if stage == "intake":
        if report == "ACCEPT":
            if not job.get("agents"):
                return Decision("route", "route the job first: factory/bin/route " + job["id"])
            accepted = (Effect("prepare_worktree", (facts.inline_spec_base,)), Effect("post_intake", ("ACCEPT",)))
            if facts.inline_spec is None:
                return _transition("spec", "intake accepted", *accepted)
            accepted += (Effect("write_inline_spec", (facts.inline_spec,)),)
            if facts.protected:
                return _transition("needs-human", "intake's spec names only protected paths", *accepted,
                                   Effect("stop_protected", (facts.protected, facts.intake_why)), legacy_target="spec")
            return _transition("build", "intake supplied the spec", *accepted, Effect("next_round"), legacy_target="spec")
        if report == "NEEDS-INFO":
            return _transition("needs-info", "intake needs information", Effect("post_intake", ("NEEDS-INFO",)),
                               Effect("wait_for_info"))
        if report == "REJECT":
            return _transition("rejected", "intake rejected", Effect("post_intake", ("REJECT",)), Effect("return_ticket"))
        if report == "PROTECTED":
            return _transition("needs-human", "intake listed only protected files",
                               Effect("stop_protected_intake", (facts.protected,)))
        return Decision("send", "intake.md needs a first line DECISION: ACCEPT, NEEDS-INFO, REJECT or PROTECTED. "
                                "Fix it and report again.")
    if stage == "needs-info":
        if target == "intake" or facts.replied:
            return _transition("intake", "intake is ready to run again", Effect("reopen_intake"))
        return Decision("wait", f'author: intake asked on {job["issue"]}; no answer yet')
    if stage == "spec":
        if facts.protected:
            return _transition("needs-human", f'every path spec.md names is protected ({", ".join(facts.protected)})',
                               Effect("stop_protected", (facts.protected, None)))
        effects = (Effect("set_slices", (facts.slices,)),) if facts.slices is not None else ()
        return _transition("build", "the spec is ready",
                           *effects, Effect("next_round"))
    if stage == "build":
        if report == "STATUS: READY":
            if facts.dirty:
                return Decision("refuse", "the worktree has uncommitted changes")
            return _transition("gate", "the build is ready",
                               Effect("record_build_gate", (facts.builder_answers, facts.pull_request)))
        if report == "STATUS: PARTIAL" and facts.continues_left:
            return Decision("continue", "the builder has continues left in this round")
        if report in {"STATUS: BLOCKED", "STATUS: PARTIAL"}:
            why = "the builder is blocked" if report.endswith("BLOCKED") else "the builder ran out of continues"
            return _transition("needs-human", why, Effect("escalate_build", (report,)))
        return Decision("send", f"build.md starts with {report}; its first line must be STATUS: READY, PARTIAL or BLOCKED.")
    if stage == "gate":
        return _merge_failure(job, facts) if facts.merge_outcome == "conflict" else _gate(job, facts)
    if stage == "review":
        return _review(job, facts)
    if stage == "approve":
        if facts.merge_outcome == "conflict":
            return _merge_failure(job, facts)
        if facts.proof == PENDING:
            return Decision("refuse", "the reviewed head needs a proof report; see `job next`")
        if facts.proof == "FAILED":
            if facts.dirty or facts.head != job.get("review_head"):
                return Decision("refuse", "the branch changed after review; the prover only writes under proof/")
            proof = Effect("record_proof")
            reason = "The main claim failed in proof/proof.md. See the Failure section."
            if rounds_left(job):
                return _transition("build", reason, proof, Effect("remember_reviewed"), Effect("next_round"))
            return _transition("needs-human", reason, proof, Effect("escalate", (reason,)))
        if report not in {"APPROVE", "ESCALATE", "REBUILD"}:
            return Decision("send", "decision.md must start with APPROVE, ESCALATE or REBUILD. Fix it and report again.")
        if facts.dirty or facts.head != job.get("review_head"):
            return Decision("refuse", "the branch changed after review; the approver only writes decision.md")
        proof = (Effect("record_proof"),)
        if report == "APPROVE":
            if nit_round_available(job) and facts.nits:
                return _nit_round(facts, *proof, legacy_target="merging")
            return _transition("merging", "the approver approved", *proof, Effect("record_approval", ("approver",)))
        if report == "REBUILD":
            if not facts.critical_findings:
                return Decision("send", "REBUILD needs a nonempty `## Critical findings` section in decision.md.")
            if rounds_left(job):
                return _transition("build", "the approver found a critical defect", *proof, Effect("next_round"))
            reason = "The approver found a critical defect in the last allowed round."
            return _transition("needs-human", reason, *proof,
                               Effect("escalate", (f"{reason}\n\n## Critical findings\n{facts.critical_findings}",)))
        return _transition("needs-human", "the approver escalated", *proof)
    if stage == "merging":
        reason = facts.merge_reason or "only `job merge` can apply a merge outcome"
        if facts.merge_outcome in {"conflict", "recoverable", "ci-fail", "escalate"}:
            return _merge_failure(job, facts)
        approved = job.get("approved") or {}
        human_approved = facts.approval and approved.get("by") == "human" and approved.get("round") == job["round"]
        if report == "ESCALATE" and not human_approved:
            return _transition("needs-human", "the operator escalated the merge")
        if target is None:
            return Decision("run-merge", "continue the merge")
        return Decision("refuse", reason)
    if stage == "needs-human":
        if target == "merging":
            if facts.approval:
                return _transition("merging", "the operator approved", Effect("record_approval", ("human",)),
                                   Effect("resume_ticket"))
            return Decision("refuse", "use `job approve` to merge an escalated job")
        if facts.feedback:
            allowance = job["round"] + max_rounds
            mode = "merge-only" if facts.merge_only_feedback else "feedback"
            return _transition("build", "the operator gave feedback",
                               Effect("reset_after_feedback", (allowance, mode)),
                               Effect("next_round"), Effect("resume_ticket"))
        return Decision("refuse", "use `job feedback` to send a job back to the builder")
    return Decision("refuse", f"no transition available from {stage}")


def legal_target(old, target):
    # A human can merge the PR while a job is in any unfinished stage.
    return target in TRANSITIONS.get(old, ()) or (target == "merged" and old not in TERMINAL)


def decide(job, facts=None, *, target=None, intent="advance", max_rounds=0):
    """Use the same decision for advice and application. A target is a check,
    except for explicit operator actions such as rejection and rewind."""
    if intent == "rewind":
        return _rewind(job, target, max_rounds, facts or Facts())
    old = job["stage"]
    if target is not None and not legal_target(old, target):
        return Decision("refuse", f'{job["id"]}: {old} → {target} is not a legal transition')
    facts = facts or Facts()
    if facts.merge_outcome is not None and not (
        old == "merging" or (old in {"gate", "approve"} and facts.merge_outcome == "conflict")
    ):
        return Decision("refuse", f'{job["id"]} is in {old}, not merging')
    decision = _progression(job, facts, target, max_rounds)
    if target is None or target in (decision.stage, decision.legacy_target):
        return decision
    reason = decision.reason
    if old == "spec" and decision.stage == "build":
        reason += ", so advance it to build"
    elif decision.stage:
        reason += f": go to {decision.stage}"
    return Decision("refuse", reason)
