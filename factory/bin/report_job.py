"""Generate the round gate's evidence report from the branch and its check run."""

import json
import re
import shutil
import stat
import subprocess
from datetime import datetime
from pathlib import Path
from time import monotonic

import jobfiles


SOURCE_SUFFIXES = set(".bash .c .cc .cjs .clj .cpp .cs .css .dart .ex .exs .go .h .hpp .html "
                      ".java .js .jsx .kt .lua .m .mjs .php .py .rb .rs .scala .sh .sql .svelte "
                      ".swift .ts .tsx .vue .zig .zsh".split())
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "e2e"}
TEST_PREFIX = re.compile(r"^(?:test|spec)[_.-]")
TEST_SUFFIX = re.compile(r"(?:[_.-](?:test|spec|testcase|integration|e2e|node))+$")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.M)
CRITERION = re.compile(r"^([ \t]*)(?:(\d+)[.)]|[-*+])\s+(?:\[[ xX]\]\s+)?(.+)$")
TEST_REF = re.compile(r"\bTest(?::[ \t]*|[ \t]+(?=`|\S+::))")
EACH_NAME = re.compile(r"\b(?:it|test|describe)(?:\.\w+)*\.each\s*(?:\(.*?\)|`.*?`)\s*"
                       r"\(\s*(['\"`])([^\n]*?)\1", re.S)
TEMPLATE_NAME = re.compile(r"(?<![\w$.])(?:it|test|describe)\s*\(\s*`((?:\\.|[^`\\])*)`")
TEST_PARAMETER = re.compile(r"%[sdifjoOp#$]|(?<!\\)\$\{[^{}\n]+\}|\$[A-Za-z_]\w*(?:\.\w+)*|\$#")
WEB_TEST_FILE = r"\.(?:test|spec)\.[cm]?[jt]sx?"
WEB_TEST_PATH = re.compile(rf"(?<![\w/])([\w./-]+{WEB_TEST_FILE})(?=[:\s]|$)")
RESULT_MARK = r"✓|✔|ok|PASS|✗|✘|×|FAIL|✕|✖"
WEB_TEST_RESULT = re.compile(
    rf"^\s*(?:\d+\s+)?({RESULT_MARK})\s+(?:\d+\s+)?(?:(?:\[[^\n]+?\]\s+›|\|[^\n]+?\|)\s+)?"
    rf"([\w./-]+{WEB_TEST_FILE})(?=[:\s]|$)(.*)$")
WEB_TEST_HEADER = re.compile(rf"^\s*([\w./-]+{WEB_TEST_FILE}):\s*$")
WEB_CASE_RESULT = re.compile(rf"^\s*({RESULT_MARK})\s+(.+)$")
NODE_SPEC_RESULT = re.compile(r"^\s*([✔✖])\s+(.+?)\s+\(\d+(?:\.\d+)?ms\)\s*$")
NODE_TAP_RESULT = re.compile(r"^\s*(ok|not ok) \d+ - (.+)$")
PYTEST_RESULT = re.compile(r"^\s*([\w./-]+\.py)::(.+?)\s+(PASSED|FAILED|ERROR)\b")
FAILED_MARKS = {"✗", "✘", "×", "✕", "✖", "FAIL", "FAILED", "ERROR", "not ok"}
CHANGE_START = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?(?:\*\*)?")
CHANGE_PATHS = re.compile(r"^(`[^`]+`(?:(?:\s*,\s*|\s+and\s+)`[^`]+`)*)")
CHANGE_ENTRY = re.compile(r"^([^\s:*]+)")
CHANGE_NON_PATH = re.compile(r"\$?[A-Z][A-Z0-9_]+|[0-9]+(?:\.[0-9]+)+")
SYMBOL = re.compile(r"^- `([^`]+)` \([^\n]+?\).* — :(\d+)[ \t]*$", re.M)
CALLER_LIMIT = 5
AFFECTED_TEST_LIMIT = 10
COMMAND_TIMEOUT = 15
CODEGRAPH_BUDGET = 120
INPUT_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


class GraphBudgetExhausted(Exception):
    pass


def command(worktree, *args, timeout=COMMAND_TIMEOUT):
    return subprocess.run(args, cwd=worktree, check=True, capture_output=True,
                          text=True, errors="replace", timeout=timeout).stdout


def graph_command(worktree, deadline, *args):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise GraphBudgetExhausted
    try:
        return command(worktree, "codegraph", *args, timeout=min(COMMAND_TIMEOUT, remaining))
    except subprocess.TimeoutExpired:
        if remaining <= COMMAND_TIMEOUT or monotonic() >= deadline:
            raise GraphBudgetExhausted from None
        raise


def changed_paths(worktree, revision):
    fields = iter(command(worktree, "git", "diff", "--name-status", "-z", "--find-renames",
                          revision, "--").rstrip("\0").split("\0"))
    paths = {}
    for status in fields:
        if status:
            path = next(fields)
            paths[next(fields) if status.startswith(("R", "C")) else path] = (status, path)
    return dict(sorted(paths.items()))


def diff_ranges(worktree, revision, path, original):
    patch = command(worktree, "git", "--literal-pathspecs", "diff", "--no-color", "--no-ext-diff", "--no-textconv",
                    "--find-renames", "--unified=0", revision, "--", *dict.fromkeys((original, path)))
    return [(int(start), int(start) + int(count or 1) - 1) for start, count in HUNK.findall(patch)]


def read_input(path, label, inputs):
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        inputs.append(f"{label}: missing.")
    except INPUT_ERRORS:
        inputs.append(f"{label}: could not read.")
    return None


def repository_path(value):
    return value.removeprefix("./")


def is_branch_directory(worktree, path):
    try:
        return command(worktree, "git", "cat-file", "-t", f"HEAD:{path}").strip() == "tree"
    except INPUT_ERRORS:
        return False


def parameterized_name_pattern(template):
    parts = TEST_PARAMETER.split(template)
    if len(parts) > 1 and any(parts):
        return re.compile(".*?".join(map(re.escape, parts)))


def parameterized_name_matches(template, name):
    pattern = parameterized_name_pattern(template)
    return bool(pattern and pattern.fullmatch(name))


def test_templates(content):
    templates = [template for _, template in EACH_NAME.findall(content)]
    return [pattern for template in templates + TEMPLATE_NAME.findall(content)
            if (pattern := parameterized_name_pattern(template))]


def test_name_found(content, name, templates=None):
    if name in content:
        return True
    return any(pattern.fullmatch(name) for pattern in (test_templates(content) if templates is None else templates))


def runner_results(log):
    """Result rows from Vitest, Jest, Bun, Playwright, pytest and node --test."""
    results = []
    bun_file = None
    tap = False
    for line in log.splitlines():
        if line.startswith("TAP version "):
            tap = True
            continue
        if tap and (match := NODE_TAP_RESULT.match(line)):
            mark, name = match.groups()
            if re.search(r"\s+#\s*(?:skip|todo)\b", name, re.I):
                continue
            path = None
        elif match := WEB_TEST_RESULT.match(line):
            mark, path, tail = match.groups()
            name = re.sub(r"^:\d+:\d+\s*", "", tail).lstrip()
            name = re.sub(r"^[>›]\s*|\s+\(?\d+(?:\.\d+)?\s*m?s\)?\s*$", "", name) if name.startswith((">", "›")) else ""
        elif match := PYTEST_RESULT.match(line):
            path, name, mark = match.groups()
        elif match := WEB_TEST_HEADER.match(line):
            bun_file = match[1]
            continue
        elif bun_file and (match := WEB_CASE_RESULT.match(line)):
            mark, name = match.groups()
            path = bun_file
            name = re.sub(r"\s*[\[(]\d+(?:\.\d+)?\s*m?s[)\]]\s*$", "", name)
        elif match := NODE_SPEC_RESULT.match(line):
            mark, name = match.groups()
            path = None
        else:
            if tap and line.startswith("# tests "):
                tap = False
            if line.strip():
                bun_file = None
            continue
        results.append((repository_path(path) if path else None, name, "failed" if mark in FAILED_MARKS else "passed"))
    return results


def gate_log_evidence(log, results, listed, file, name, node_owners=None):
    if log is None:
        return "gate log unavailable"
    # Reporters can print paths relative to their package or config directory.
    matches = [(case, state) for path, case, state in results if path and (path == file or file.endswith("/" + path))]
    case_results = {state for case, state in matches if case and any(
        name == candidate or parameterized_name_matches(name, candidate)
        for candidate in [case, *(case[m.end():] for m in re.finditer(r" [>›] ", case))])}
    if "failed" in case_results:
        return "case failed in the gate log"
    if "passed" in case_results:
        return "seen in the gate log (case passed)"
    if any(state == "failed" for _, state in matches):
        return "file failed in the gate log (case result unknown)"
    if node_owners:
        cases = [(state, node_owners[case]) for path, case, state in results
                 if path is None and (name == case or parameterized_name_matches(name, case))]
        if any(file in owners and len(owners) > 1 for _, owners in cases):
            return "node --test name is ambiguous across referenced files (case result unknown)"
        states = {state for state, owners in cases if owners == {file}}
        if "failed" in states:
            return "case failed in the gate log (node --test, matched by name only)"
        if "passed" in states:
            return "seen in the gate log (case passed, node --test, matched by name only)"
    if ("", "passed") in matches:
        return "seen in the gate log (file passed)"
    if matches:
        return "file ran in the gate log (case result unknown)"
    if file in log or any(path == file or file.endswith("/" + path) for path in listed):
        return "file listed in the gate log (result unknown)"
    return "not seen in the gate log"


def acceptance_criteria(build):
    sections = re.split(r"^(#{1,6}) +([^\n]+)\n", build, flags=re.M)
    criteria = []
    criteria_level = None
    for marks, heading, body in zip(sections[1::3], sections[2::3], sections[3::3]):
        title, level = heading.strip().lower(), len(marks)
        if criteria_level is not None and level <= criteria_level:
            criteria_level = None
        if title == "acceptance criteria" and criteria_level is None:
            criteria_level = level
        if criteria_level is None:
            continue
        block, indent = [], None
        for line in body.splitlines():
            match = CRITERION.match(line)
            if (match and not TEST_REF.match(match[3])
                    and (indent is None or len(match[1].expandtabs(4)) <= indent)):
                indent = len(match[1].expandtabs(4))
                block.append((match[2], match[3]))
            elif block and line.strip():
                number, criterion = block[-1]
                block[-1] = (number, criterion + "\n" + line.strip())
        criteria.extend(block)
    numbers = [number for number, _ in criteria if number is not None]
    repeated = len(set(numbers)) != len(numbers)
    return [(str(position) if repeated or number is None else number, criterion)
            for position, (number, criterion) in enumerate(criteria, 1)]


def claims(worktree, build, log, paths, inputs):
    lines, contradictions = [], 0
    if build is None:
        return lines, None
    criteria = acceptance_criteria(build)
    changes = re.findall(r"^#{1,6} +Changes[ \t]*\n(.*?)(?=^#{1,6} +|\Z)", build, re.I | re.M | re.S)
    if not criteria:
        inputs.append("build.md: no criteria found.")
    results = runner_results(log or "")
    listed = {repository_path(path) for path in WEB_TEST_PATH.findall(log or "")}
    blobs, references, names = {}, [], {}
    for index, criterion in criteria:
        refs = TEST_REF.split(criterion)[1:]
        parsed = []
        references.append((index, criterion, parsed))
        for ref in refs:
            ref = ref.lstrip().split("\n", 1)[0].rstrip()
            if ref.startswith("`"):
                ref, close, _ = ref[1:].partition("`")
                if not close:
                    ref = ""
            file, _, name = map(str.strip, ref.partition("::"))
            file = repository_path(file)
            if not file or not name:
                inputs.append(f"build.md: criterion {index} has an unreadable `Test` reference. Use `path::name`.")
                continue
            names.setdefault(file, set()).add(name)
            if file not in blobs:
                try:
                    blobs[file] = command(worktree, "git", "cat-file", "blob", f"HEAD:{file}")
                except subprocess.CalledProcessError:
                    blobs[file] = None
                except INPUT_ERRORS:
                    inputs.append(f"Git: could not read `{file}` at HEAD.")
                    continue
            parsed.append((file, name))

    templates = {file: test_templates(content) for file, content in blobs.items() if content is not None}
    node_owners = {}
    for case in {case for path, case, _ in results if path is None}:
        owners = set()
        for file, file_names in names.items():
            if not re.search(r"\.[cm]?[jt]sx?$", file):
                continue
            content = blobs.get(file)
            if content is not None:
                owns_case = test_name_found(content, case, templates[file])
            else:
                owns_case = any(name == case or parameterized_name_matches(name, case) for name in file_names)
            if owns_case:
                owners.add(file)
        node_owners[case] = owners
    for index, criterion, refs in references:
        if not TEST_REF.search(criterion):
            text = criterion.replace("\n", " ")
            lines.append(f"- Criterion {index} has no `Test:` reference ({text}).")
        for file, name in refs:
            content = blobs[file]
            found = content is not None and test_name_found(content, name, templates[file])
            outcomes = ["file exists on branch" if content is not None else "file missing on branch"]
            if content is not None:
                outcomes.append("name found in file" if found else "name missing from file")
            outcomes.append("file changed" if paths is not None and file in paths else
                            "file unchanged" if paths is not None else "diff unavailable")
            outcomes.append(gate_log_evidence(log, results, listed, file, name, node_owners if found else None))
            contradicts = not found
            contradictions += contradicts
            label = " **Contradiction.**" if contradicts else ""
            lines.append(f"- Criterion {index}, `{file}::{name}`.{label} " + ", ".join(outcomes) + ".")

    if not changes:
        inputs.append("build.md: no Changes section found.")
    elif paths is not None:
        named = set()
        by_basename = {}
        for path in paths:
            by_basename.setdefault(Path(path).name, []).append(path)
        for line in "\n".join(changes).splitlines():
            leading = CHANGE_START.sub("", line, count=1)
            quoted = CHANGE_PATHS.match(leading)
            entries = re.findall(r"`([^`]+)`", quoted[1]) if quoted else CHANGE_ENTRY.findall(leading)
            if not quoted and entries and "`" in leading:
                first = entries[0].rstrip(",")
                if (first not in by_basename and "/" not in first and not Path(first).suffix
                        and not is_branch_directory(worktree, first)):
                    quoted = re.search(r"`([^`]+)`", leading)
                    if quoted:
                        entries = [quoted[1]]
            for entry in entries:
                entry = entry.rstrip(",")
                if CHANGE_NON_PATH.fullmatch(entry):
                    continue
                matches = by_basename.get(entry, []) if quoted else []
                if len(matches) > 1:
                    candidates = ", ".join(f"`{path}`" for path in sorted(matches))
                    note = f"build.md: `## Changes` name `{entry}` is ambiguous. Matches {candidates}."
                    if note not in inputs:
                        inputs.append(note)
                else:
                    named.add(matches[0] if matches else repository_path(entry))
        covered = set()
        rename_sources = {original for status, original in paths.values() if status.startswith("R")}
        for file in sorted(named):
            if file in paths:
                covered.add(file)
                if paths[file][0] != "D":
                    continue
            directory = file.endswith("/") or is_branch_directory(worktree, file)
            if directory:
                prefix = file.rstrip("/") + "/"
                descendants = {path for path in paths if path.startswith(prefix)}
                covered.update(descendants)
                if descendants or any(path.startswith(prefix) for path in rename_sources):
                    continue
            if file not in paths and (directory or "/" in file or Path(file).suffix or file.isupper()):
                lines.append(f"- **Contradiction.** `## Changes` names `{file}`, which the diff does not touch.")
                contradictions += 1
        for file in sorted(paths.keys() - covered):
            lines.append(f"- The diff changes `{file}` without an entry in `## Changes` (not a contradiction).")
    return lines, contradictions if criteria else None


def test_key(path):
    return TEST_SUFFIX.sub("", TEST_PREFIX.sub("", Path(path).stem))


def is_test(path):
    return bool(TEST_DIRS.intersection(Path(path).parts[:-1])) or test_key(path) != Path(path).stem


def graph(worktree, path, ranges, inputs, deadline):
    """Read CodeGraph's symbol map and its JSON lists, without parsing source code."""
    affected, symbols = [], []
    try:
        output = json.loads(graph_command(worktree, deadline, "affected", "--json", "--", path))
        tests = output.get("affectedTests") if isinstance(output, dict) else None
        if not isinstance(tests, list) or not all(isinstance(test, str) for test in tests):
            raise ValueError("expected affectedTests")
        affected = sorted(set(tests))
    except INPUT_ERRORS:
        inputs.append(f"CodeGraph: affected tests unavailable for `{path}`.")

    try:
        output = graph_command(worktree, deadline, "node", "--symbols-only", "--file", path)
    except INPUT_ERRORS:
        inputs.append(f"CodeGraph: symbol map unavailable for `{path}`.")
        return affected, symbols
    if f"**{path}**" not in output:
        inputs.append(f"CodeGraph: no indexed symbol map for `{path}`.")
        return affected, symbols
    rows = sorted((int(start), name) for name, start in SYMBOL.findall(output))
    starts = sorted({start for start, _ in rows})
    boundaries = dict(zip(starts, starts[1:]))
    more = re.search(r"^- … \+(\d+) more$", output, re.M)
    if more:
        inputs.append(f"CodeGraph: `{path}` symbol map omits {more[1]} symbols.")
    for start, symbol in rows:
        # node prints start lines only. Attribute each hunk to the nearest preceding
        # declaration in the returned map. With a truncated map, stop at its last start.
        end = boundaries.get(start, start + 1 if more else float("inf"))
        if not any(lo < end and max(lo, hi) >= start for lo, hi in ranges):
            continue
        try:
            result = json.loads(graph_command(worktree, deadline, "callers", "--json", "--limit",
                                              "2147483647", "--", symbol))
            callers = sorted({f"{row['name']} ({row['filePath']}:{row['startLine']})" for row in result["callers"]})
            listing = ", ".join(f"`{caller}`" for caller in callers[:CALLER_LIMIT]) or "none returned"
            if len(callers) > CALLER_LIMIT:
                listing += f", and {len(callers) - CALLER_LIMIT} more"
        except (*INPUT_ERRORS, KeyError, TypeError):
            listing = "unavailable from CodeGraph"
        symbols.append(f"  - `{symbol}` at line {start}. Callers: {listing}.")
    return affected, symbols


def coverage_snapshot(worktree, config):
    """Remember the configured file before checks so a prior run cannot supply coverage."""
    if not config:
        return None, None, "LCOV: report.coverage_lcov is unset."
    try:
        root = Path(worktree).resolve()
        path = (root / config).resolve()
        if Path(config).is_absolute() or not path.is_relative_to(root) or path == root:
            raise ValueError("expected a path in the worktree")
        try:
            info = path.stat()
        except FileNotFoundError:
            return path, None, None
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("expected a regular file")
        return path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns), None
    except (*INPUT_ERRORS, RuntimeError, TypeError):
        return None, None, "LCOV: report.coverage_lcov must name an accessible file inside the worktree."


def coverage_records(worktree, before, after, inputs):
    path, stamp, message = after
    message = message or before[2]
    if message:
        inputs.append(message)
    elif stamp is None:
        inputs.append("LCOV: configured file is missing.")
    elif stamp == before[1] and path == before[0]:
        inputs.append("LCOV: configured file was not updated by this gate run.")
    else:
        records, hits = {}, None
        root = Path(worktree).resolve()
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith("SF:"):
                    file = Path(line[3:])
                    if file.is_relative_to(root):
                        file = file.relative_to(root)
                    hits = records.setdefault(file.as_posix(), set())
                elif line.startswith("DA:") and hits is not None:
                    number, count, *_ = line[3:].split(",")
                    if int(count) > 0:
                        hits.add(int(number))
                elif line == "end_of_record":
                    hits = None
            if not records:
                raise ValueError("expected source records")
            return records
        except INPUT_ERRORS:
            inputs.append("LCOV: could not read source line records.")
    return None


def line_ranges(lines):
    spans = []
    for line in sorted(lines):
        if spans and spans[-1][1] == line - 1:
            spans[-1][1] = line
        else:
            spans.append([line, line])
    return ", ".join(str(lo) if lo == hi else f"{lo}-{hi}" for lo, hi in spans) or "none"


def idle_times(history):
    """List time waiting for a builder after overlap and for the next stage after a report."""
    rows = []
    for i, entry in enumerate(history):
        following = history[i + 1] if i + 1 < len(history) else None
        ready = entry.get("ready_at")
        waits = [w for w in entry.get("overlap_waits", []) if "ended" in w]
        if ready is None and not waits:
            continue
        start = entry.get("t") or datetime.fromisoformat(entry["at"].replace("Z", "+00:00")).timestamp()
        end = float("inf") if following is None else (
            following.get("t") or datetime.fromisoformat(following["at"].replace("Z", "+00:00")).timestamp())
        stage = f"{entry['stage']} (round {entry.get('round', '–')})"
        for wait in waits:
            started, ended, resumed = wait.get("started"), wait["ended"], wait.get("resumed")
            if not start <= ended <= end:
                continue
            overlap = (f"{(ended - started) / 60:.1f} min waiting" if started is not None and start <= started <= ended
                       else "wait duration unavailable")
            after = (f"{(resumed - ended) / 60:.1f} min from release to {wait['role']} start"
                     if resumed is not None and ended <= resumed <= end else f"{wait['role']} start not recorded")
            rows.append(f"- {stage}, overlap with {wait['blocker']}: {overlap}, {after}")
        if following is not None and ready is not None and start <= ready <= end:
            rows.append(f"- {stage}: {(end - ready) / 60:.1f} min")
    return rows or ["No completed idle intervals recorded."]


IDLE_HEADING = "Stage idle time"


def refresh_idle_times(job_dir, history):
    """Add completed intervals to the latest report as the job advances past its gate."""
    for n in range(history[-1]["round"], 0, -1):
        path = job_dir / f"round-{n}" / "report.md"
        try:
            old = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        lines = "\n".join(idle_times(history))
        section = f"## {IDLE_HEADING}\n\n{lines}\n"
        pattern = rf"^## {IDLE_HEADING}\n[\s\S]*?(?=^## |\Z)"
        report, replaced = re.subn(pattern, lambda _: section + "\n", old, count=1, flags=re.M)
        if not replaced:
            report = old.rstrip() + "\n\n" + section
        if report != old:
            tmp = path.with_suffix(".idle.tmp")
            tmp.write_text(report, encoding="utf-8")
            tmp.replace(path)
        return


NIT_DEVIATIONS_HEADING = "Deviations requested by reviewers"


def nit_deviation_rows(job, round_number=None):
    rows = {}
    for n, items in job.get("nit_deviations", {}).items():
        if round_number is not None and n != str(round_number):
            continue
        for item in items:
            origin = item.get("carried_from")
            carried = f", carried from round {origin}" if origin is not None else ""
            rows[(origin or int(n), item["nit"], item["text"])] = (
                f"- `{item['nit']}` (round {n}{carried}): {item['text']}")
    return list(rows.values())


def refresh_nit_deviations(round_dir, job):
    """Relabel the nit evidence in a report copied when CI recovered."""
    path = round_dir / "report.md"
    try:
        old = path.read_text(encoding="utf-8")
        rows = "\n".join(nit_deviation_rows(job, job["round"]))
        section = f"## {NIT_DEVIATIONS_HEADING}\n\n{rows}\n"
        pattern = rf"^## {NIT_DEVIATIONS_HEADING}\n[\s\S]*?(?=^## |\Z)"
        report, replaced = re.subn(pattern, lambda _: section + "\n", old, count=1, flags=re.M)
        path.write_text(report if replaced else old.rstrip() + "\n\n" + section, encoding="utf-8")
    except INPUT_ERRORS:
        return


def write(worktree, base_ref, round_dir, verdict, lcov_before, lcov_after, *, passed_commit=None, passed_output=None):
    inputs = []
    revision = f"{base_ref}...HEAD"
    try:
        paths = changed_paths(worktree, revision)
    except INPUT_ERRORS:
        inputs.append("Git: branch diff unavailable.")
        paths = None
    build = read_input(round_dir.parent / "build.md", "build.md", inputs)
    log = read_input(round_dir / "checks.log", "checks.log", inputs)
    claims_lines, contradictions = claims(worktree, build, passed_output if passed_output is not None else log,
                                          paths, inputs)
    if passed_commit:
        label = (f"Test results below use the saved full checks output from commit `{passed_commit}`."
                 if passed_output is not None else
                 f"Saved full checks output from commit `{passed_commit}` is unavailable.")
        claims_lines.insert(0, label + "\n")
    coverage = coverage_records(worktree, lcov_before, lcov_after, inputs)
    indexed = (Path(worktree) / ".codegraph").is_dir()
    if not indexed:
        inputs.append("CodeGraph: no worktree index (.codegraph/ missing).")
    elif not shutil.which("codegraph"):
        inputs.append("CodeGraph: CLI unavailable.")
        indexed = False
    else:
        inputs.append("CodeGraph: each changed line is listed under the nearest declaration above it in the index's symbol map.")

    deadline = monotonic() + CODEGRAPH_BUDGET if indexed else None
    sources, tests, covered = [], [], []
    source_count, untested = 0, 0
    affected_left = AFFECTED_TEST_LIMIT
    changed_tests = [file for file, (status, _) in (paths or {}).items()
                     if not status.startswith("D") and Path(file).suffix in SOURCE_SUFFIXES and is_test(file)]
    for file, (status, original) in (paths or {}).items():
        source = Path(file).suffix in SOURCE_SUFFIXES and not is_test(file)
        if not source and coverage is None:
            continue
        use_graph = indexed and source and status != "D"
        within_budget = use_graph and monotonic() < deadline
        ranges = []
        if coverage is not None or within_budget:
            try:
                ranges = diff_ranges(worktree, revision, file, original)
            except INPUT_ERRORS:
                inputs.append(f"Git: changed line ranges unavailable for `{file}`.")
                ranges = None
        if source:
            source_count += 1
            nearby = [test for test in changed_tests if test_key(test) == Path(file).stem]
            affected, symbols = [], []
            if within_budget:
                try:
                    affected, symbols = graph(worktree, file, ranges or [], inputs, deadline)
                except GraphBudgetExhausted:
                    deadline = monotonic()
                    within_budget = False
            if use_graph and not within_budget:
                inputs.append(f"CodeGraph: skipped (time budget) for `{file}`.")
            sources.append(f"- `{file}`" + (" (deleted)" if status == "D" else ""))
            sources.extend(symbols)
            links = []
            if affected:
                shown = affected[:affected_left]
                affected_left -= len(shown)
                listing = ", ".join(f"`{test}`" for test in shown)
                omitted = len(affected) - len(shown)
                if omitted:
                    listing += f", and {omitted} more" if shown else f"{omitted} omitted"
                links.append("CodeGraph affected tests: " + listing)
            if nearby:
                links.append("changed tests with a matching filename stem: " + ", ".join(f"`{test}`" for test in nearby))
            if not links:
                untested += 1
                links.append("no test link found: no CodeGraph affected test and no changed test with a matching filename stem")
            tests.append(f"- `{file}`: " + "; ".join(links) + ".")
        if coverage is not None:
            added = {line for lo, hi in ranges or [] for line in range(lo, hi + 1)}
            if ranges is None:
                detail = "changed lines unavailable"
            elif not added:
                detail = "no changed lines in HEAD"
            elif file not in coverage:
                detail = "no LCOV source record"
            else:
                hits = added & coverage[file]
                detail = (f"{len(hits)}/{len(added)} changed lines covered ({len(hits) / len(added):.1%}). "
                          f"Changed lines without a recorded hit: {line_ranges(added - hits)}")
            covered.append(f"- `{file}`: {detail}.")

    if contradictions is None:
        claims_status = "claims not checked"
        claims_summary = "- Build claims not checked: build.md has no acceptance criteria the report could read."
    else:
        claims_status = f"{contradictions} contradictions"
        claims_summary = f"- {contradictions} build claim contradictions."
    summary = [f"- Round gate: {verdict}.", claims_summary,
               f"- {source_count} changed source files identified, {untested} with no test link found.",
               f"- Changed-line coverage: {'LCOV records available' if coverage is not None else 'unavailable'}."]
    if passed_commit:
        summary.insert(1, f"- The round gate received Markdown-only changes and ran checks.sh with "
                          f"`FACTORY_PASSED_COMMIT` from the full PASS at commit `{passed_commit}`.")
    try:
        job = jobfiles.read_job(round_dir.parent / "job.json")
    except INPUT_ERRORS:
        job = {}
    parts = [("Summary", summary), ("Claims", claims_lines or ["No claims to list."]),
             ("Changed code", sources or ["No changed source files listed."]),
             ("Tests for the change", tests or ["No changed source files to link to tests."]),
             ("Coverage", covered or ["No changed-line coverage to list."]),
             (IDLE_HEADING, idle_times(job.get("history") or [])),
             ("Inputs", [f"- {item}" for item in inputs] or ["All inputs available."])]
    if deviations := nit_deviation_rows(job, round_dir.name.removeprefix("round-")):
        parts.insert(-1, (NIT_DEVIATIONS_HEADING, deviations))
    report = f"REPORT: {claims_status}, {untested} untested\n\n"
    report += "\n\n".join(f"## {title}\n\n" + "\n".join(body) for title, body in parts) + "\n"
    (round_dir / "report.md").write_text(report, encoding="utf-8")
