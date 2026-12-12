- A defect you can see on a page the diff changes is a finding, even when a
  page the diff doesn't touch has the same defect: "the neighbouring page does
  it too" doesn't pass it. A defect the page had before this change is a
  finding too when its fix is small (a class, a few lines), and the builder
  fixes it in this job; when it needs more, it goes under `## Follow-ups`.
  A defect the spec's Out of scope names (the page, the component, the
  behaviour; a blanket line such as "anything not in the requirements above"
  names nothing) goes under `## Follow-ups` instead, even on a page the diff
  changes, unless it is critical; when you keep it
  a finding after the builder cites that exclusion, say it overrides Out of
  scope, so the builder lists the fix as a deviation for a human. A defect only on pages the diff leaves alone goes
  under `## Notes` with who owns it (the shared component, the page, a
  follow-up), not under Findings.
