`round-<N>/report.md` in the job folder is the gate's evidence report, written
by a script and left as it is. Its first line is
`REPORT: <n> contradictions, <m> untested` or
`REPORT: claims not checked, <m> untested` when the script found no readable
acceptance criteria in build.md. Use the spec and the branch to assess those
criteria.

- A contradiction is a claim in build.md that the branch disproves: a
  `Test:` reference whose file or test name isn't on the branch at HEAD, or
  a `## Changes` entry for a file the diff doesn't touch. `## Claims` marks
  each one **Contradiction.** Check it against build.md and any earlier
  review, where the builder may have explained it.
- Untested counts changed source files with no test link: no CodeGraph
  affected test and no changed test with a matching file name.
  `## Tests for the change` lists them. Weigh each one against the spec's
  acceptance criteria before you raise it as a finding.
- A `Test:` claim's gate-log note says what ran: `case passed` or
  `case failed` is the named test's own result; `file passed` or `file
  failed` covers only its file. `result unknown` (a file that ran without
  case results, or one a repeat header or command only names) is neither
  passed nor failed: check it yourself before you rely on it.
- `## Inputs` names what the script couldn't read (a missing build.md, no
  CodeGraph index, no LCOV file, a `Test` reference it can't parse). A
  section left empty for that reason is no evidence either way.
