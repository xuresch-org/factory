- When your file tells the builder to run a command (a test runner flag, a
  script), run it once yourself first, with `--help` or a dry run
  (`vitest run <file> --repeats 2 --reporter=verbose`, say), and write the
  form that works. A repeat run uses a reporter that names each test file and
  case, so the job report can match the log to `Test:` lines.
