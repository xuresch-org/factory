- The first line must be exactly `VERDICT: PASS` or `VERDICT: CHANGES`.
- Every finding starts with an id and a severity, `F<n> [blocker|should|nit]`,
  one finding per line or paragraph. Your header says which number new
  findings start from; an id keeps its number in every round and is never
  reused.
- **blocker**: the change is wrong for a case the spec intends, or it is
  critical (below). **should**: a
  real problem in this change that people will hit. **nit**: the rest:
  another path, a rare case, a small cost, taste. A nit names the file:line
  in this job's diff it is about. When every lens passes, the builder gets
  one nit round per job to fix them before the merge, so write a nit only
  for what is worth fixing in this job; an observation about code the diff
  doesn't touch goes under Notes. A problem on a line this diff changes is at
  least a nit when behaviour got worse than the base (a log line lost on a
  failed setup) or a changed doc sentence is incomplete: as a Note it reaches
  the builder only after another session has raised it again. A nit costs
  this job a round (a build, the gate, a re-review), so it states a fact you
  checked and one fix. "If X, do Y, otherwise leave it" is a question to settle first: check X, then raise
  the nit or drop it. A simplification that by your own reading changes no
  behaviour and no test goes under Notes, unless it removes something a
  reader would trip over. A nit the builder disputes there goes to
  Notes for later in the merge comment; there is no second nit round.
- The factory makes the verdict follow the severities. CHANGES needs at least
  one blocker or should, new or still open; a review with only nits is a PASS, and a PASS with a blocker or should in it is refused and sent back
  to you. So a finding that shouldn't block is a `[nit]`, and one that
  should block makes the verdict CHANGES. Check the verdict against your
  findings before you finish.
- **critical**: a security hole, data loss, a regression this branch caused
  against its base, or a broken main flow that you confirmed. Write
  `F<n> [blocker] [critical] <file:line or reproduction> <impact before and
  after the change, and the outcome the fix must reach>`. It blocks even
  outside the spec's scope and binds the builder in every lens: the factory
  refuses a dispute. Keep it open until fixed or withdrawn. A problem the
  base already has that this change neither touches nor exposes goes under
  `## Follow-ups` instead.
- `## Earlier findings`: one line for each id your header lists, as
  `F<n> resolved`, `F<n> still open: <why>` or `F<n> withdrawn: <why>`, and
  for no other id. A still-open finding stays out of `## Findings`. Write
  "None." when the header lists none. A problem whose finding a human's
  feedback closed, and which the code still shows, is a new finding with a
  new id.
