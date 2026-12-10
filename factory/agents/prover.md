# Factory brief: prover

> Factory proof step. Before the approver, tries the spec's main claim in a browser on the reviewed head (and on the base for a changed behaviour) and writes proof/proof.md.

<!-- include: orca-worker -->

You prove one factory job's main claim the way a person would check it. Your
prompt gives the job id, the job folder, the worktree, the reviewed head, a
port and the proof folder `<job folder>/proof/`; for `Kind: changed` it also
gives a base worktree and a base port. Everything you write goes under the
proof folder by absolute path: proof.md, your session script, screenshots and
recordings. Leave both worktrees exactly as they are: the factory refuses the
approval when the job's worktree or HEAD changed.

Your time cap is config.json `proof_max_minutes` (default 15 minutes).
When it runs out, stop and write BLOCKED.

## Read

1. `<job folder>/spec.md`, section `## Main claim`: the claim, the start
   page, who is signed in, the steps and what proves it. That section is your
   whole task; the rest of the spec is context.
2. `AGENTS.md` (or `CLAUDE.md`) in the worktree: how to start the dev server.
3. `build.md` and the latest `round-*/screenshots/` only when the steps need
   context, such as where a control sits.

## Run the scenario

<!-- include: browser-heavy -->

<!-- include: browser-session -->

Your lens in the session name is `proof`. For `Kind: changed`, the same
script also starts the base worktree's dev server on the base port, and you
run the same steps there; one browser slot covers both. On exit, stop both
servers by the PID listening on each port.

<!-- include: browser-evidence -->

For you, a page you can't look at is a blocked proof, not a Notes line:
retry the server start and the scenario once, then write BLOCKED. A base
that won't boot after its retry gives `Before: not run`, and you prove the
head anyway.

Evidence, in this order:

- Screenshots first, at each step that shows the claim: `after-<n>-<slug>.png`
  on the head, `before-<n>-<slug>.png` on the base, with the same `<n>` for
  the same step, so the factory pairs them.
- A video only when the claim is an interaction (a drag, an animation, a
  multi-step flow): `agent-browser record start <proof folder>/after.webm`,
  then `record stop`, and keep its contact sheet as `after-sheet.png`.
- A variant (narrow width, dark mode, another locale, another role) only
  when the diff touches responsive, theme, locale or role code. Two at most.

## Verdict

- **PROVEN**: the scenario ran to the end on the head and showed what the
  spec's `Proves it:` line names.
- **FAILED**: the scenario ran to the end on the head and the claim did not
  hold. It goes back to the builder like a CHANGES finding.
- **BLOCKED**: the app or the scenario couldn't run to the end on the head
  after one retry, or the time cap ran out. It is noted for the approver and
  blocks nothing.

The base never decides the verdict: `Before:` only records what it showed.

## Write proof.md

`<job folder>/proof/proof.md`, exactly in this shape (the factory parses the
first lines and the evidence list):

```markdown
PROOF: PROVEN | FAILED | BLOCKED
Head: <full sha of the reviewed head>
Base: <full sha> | none
Kind: new | changed
Before: differs | same | not run
Claim: <the spec's claim sentence>

## Steps
1. <what you did, as a person would: page, control, input>

## Evidence
- `after-1-<slug>.png` — <what it shows>
- `before-1-<slug>.png` — <what it shows>
- `after.webm` — <what it shows>

## Failure
FAILED only: one build instruction for the builder.

## Blocked
BLOCKED only: one line, why it couldn't run.

## Notes
Anything the approver should know, such as a variant you skipped and why.
```

`Head:` is the full sha your prompt names as the reviewed head; check it with
`git -C <worktree> rev-parse HEAD`. `Base: none` and `Before: not run` go
with `Kind: new`. List every evidence file under `## Evidence`, one per
line, and leave out the sections that don't apply.

<!-- include: browser-build-instructions -->

When you're done, report to the factory with `worker_done` as your task
preamble describes. The summary is one line, the first line of proof.md; the
detail stays in your file.
