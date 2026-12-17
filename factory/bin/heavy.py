#!/usr/bin/env python3
"""Usage: factory/bin/heavy [--pool heavy|browser] <cmd...>

Run a command in a shared slot for this repository and machine.
"""

import fcntl
import hashlib
import json
import math
import os
import re
import select
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

import jobfiles
import report_job

SLOT_ENVS = {"heavy": "FACTORY_HEAVY_SLOT", "browser": "FACTORY_BROWSER_SLOT"}
POLL_SECONDS = 0.1
STOP_GRACE_SECONDS = 2
CHECKS_INPUT_ERRORS = (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError)


def main_checkout(cwd):
    result = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            cwd=cwd, capture_output=True, text=True, check=True)
    common = Path(result.stdout.strip())
    root = common.parent
    if common.name == ".git" and (root / "factory" / "config.json").is_file():
        return root
    # Repositories with a separate Git directory need the first worktree's path.
    trees = subprocess.check_output(["git", "worktree", "list", "--porcelain", "-z"], cwd=cwd)
    return Path(os.fsdecode(trees.split(b"\0", 1)[0].removeprefix(b"worktree ")))


def pool_dir(repo, pool):
    return repo / "factory" / "jobs" / f"_{pool}" / socket.gethostname()


def holder(path):
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def active_holders(repo):
    for pool in SLOT_ENVS:
        for info in pool_holders(pool_dir(repo, pool)):
            yield dict(info, pool=pool)


def pool_holders(directory):
    for path in sorted(directory.glob("slot-*.lock")):
        # Check the lock, rather than the recorded PID: flock releases it
        # when the holder dies, and the PID alone may have been reused.
        try:
            with path.open("r+b") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    info = holder(path)
                    if info:
                        yield info
        except FileNotFoundError:
            continue


def describe(info):
    if not info:
        return "another heavy command"
    place = " ".join(filter(None, (info.get("job"), info.get("role")))) or info["cwd"]
    return f"{place}: {info['command']}"


def gate_holder(info):
    if info.get("role") == "gate" and info.get("job"):
        return f"{info['job']}'s gate"
    return describe(info)


@dataclass
class Result:
    returncode: int
    stdout: str | None = None
    seconds: float = 0
    waited: float = 0
    blocked_by: dict | None = None
    passed_commit: str | None = None
    passed_output: str | None = None
    refused: bool = False


class Stopped(Exception):
    pass


@contextmanager
def slot(repo, config, info, stopped, *, pool, prefix, env):
    default = 2 if pool == "browser" else config.get("gate_parallel", 1)
    slot_env = SLOT_ENVS[pool]
    limit = 0 if slot_env in env else int(config.get(f"{pool}_parallel", default) or 0)
    if limit <= 0:
        yield env, 0, None
        return

    directory = pool_dir(repo, pool)
    directory.mkdir(parents=True, exist_ok=True)
    paths = [directory / f"slot-{n}.lock" for n in range(1, limit + 1)]
    started, blocker = time.monotonic(), None
    while not stopped():
        for path in paths:
            with path.open("a+") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                lock.seek(0)
                lock.truncate()
                json.dump(dict(info, pid=os.getpid(), since=time.time()), lock)
                lock.flush()
                waited = time.monotonic() - started if blocker is not None else 0
                yield dict(env, **{slot_env: str(path)}), waited, blocker
                return
        if blocker is None:
            blocker = holder(paths[0])
            since = time.strftime("%H:%M", time.localtime(blocker["since"])) if blocker.get("since") else "?"
            who = gate_holder(blocker) if prefix == "gate" else describe(blocker)
            print(f"{prefix}: waiting for {who} (since {since})", file=sys.stderr, flush=True)
        time.sleep(POLL_SECONDS)
    raise Stopped


def communicate(child, stopped):
    while not stopped():
        try:
            return child.communicate(timeout=POLL_SECONDS)[0]
        except subprocess.TimeoutExpired:
            continue
    with suppress(ProcessLookupError):
        os.killpg(child.pid, stopped())
    try:
        return child.communicate(timeout=STOP_GRACE_SECONDS)[0]
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        return child.communicate()[0]
    finally:
        # If the group leader exited first, also stop its remaining descendants.
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)


def checks_script(cmd, cwd):
    """Recognize the direct checks.sh entry points, including bash -- <script>."""
    args = cmd
    if Path(cmd[0]).name in {"bash", "sh"}:
        args = cmd[1:]
        if args and args[0] == "--":
            args = args[1:]
    if not args or args[0].startswith("-"):
        return None
    script = Path(cwd, args[0])
    return script if script.parts[-2:] == ("factory", "checks.sh") else None


def git_value(cwd, env, *args, **spawn):
    result = subprocess.run(["git", *args], cwd=cwd, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, errors="replace", **spawn)
    return result.stdout.strip() if result.returncode == 0 else None


def checks_log(repo, cwd, env, job, round_number):
    jobs = repo / "factory" / "jobs"
    # Older prompts and manual invocations may omit FACTORY_JOB. Associate a
    # standard job or slice branch with its round without changing its command's env.
    if not job:
        branch = git_value(cwd, env, "symbolic-ref", "--short", "HEAD") or ""
        if branch.startswith("factory/"):
            job = branch.removeprefix("factory/")
            if Path(job).name == job and not jobfiles.job_path(jobs, job).is_file():
                job = re.sub(r"-s\d+$", "", job)
    if job and job != ".." and Path(job).name == job:
        if round_number is None:
            with suppress(OSError, ValueError):
                round_number = jobfiles.load_job(jobs, job).get("round")
        if isinstance(round_number, int):
            return jobs / job / f"round-{round_number}" / "checks-runs.jsonl"
    return jobs / "_checks-runs.jsonl"


def checks_identity(script, cwd, env, **spawn):
    base = env.get("FACTORY_BASE_REF")
    return {
        "commit": git_value(cwd, env, "rev-parse", "--verify", "HEAD^{commit}", **spawn),
        "base": git_value(cwd, env, "rev-parse", "--verify", "--end-of-options",
                          base + "^{commit}", **spawn) if base else None,
        "checks_sh": hashlib.sha1(script.read_bytes()).hexdigest(),
        "mode": env.get("FACTORY_GATE"),
    }


def tree_status(cwd, env, **spawn):
    return git_value(cwd, env, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none", **spawn)


def clean_tree(cwd, env, **spawn):
    return tree_status(cwd, env, **spawn) == ""


def coverage_state(cwd, config):
    report = config.get("report")
    lcov = report.get("coverage_lcov") if isinstance(report, dict) else None
    return report_job.coverage_snapshot(cwd, lcov)


def builder_command(repo, cmd, script):
    """Only the gate's own script and invocation can stand in for its checks."""
    direct = len(cmd) == 1 or (Path(cmd[0]).name == "bash" and cmd[1:-1] in ([], ["--"]))
    return direct and script.resolve() == (repo / "factory" / "checks.sh").resolve()


def same_checks_across_modes(script):
    return not any("FACTORY_GATE" in line for line in script.read_text().splitlines()
                   if not line.lstrip().startswith("#"))


def checks_key(run):
    if stopped_diagnostic(run):
        return None
    key = run["commit"], run["base"], run["checks_sh"]
    if not all(isinstance(value, str) and value for value in key):
        raise ValueError("missing checks identity")
    return key


def completed_check(run):
    code = run["exit_code"]
    if type(code) is not int or type(run["stopped"]) is not bool:
        raise ValueError("invalid checks exit")
    return not (run["stopped"] and code in (130, 143))


def stopped_diagnostic(run):
    return isinstance(run, dict) and run.get("diagnostic_only") is True and not completed_check(run)


def saved_checks(directory, run):
    """Read the complete, verified output of an eligible PASS."""
    if (run["exit_code"] or run["stopped"] or run["passed_commit"] is not None
            or run["clean_before"] is not True or run["clean_after"] is not True):
        raise ValueError("not a clean full checks pass")
    for number in (run["started_at"], run["duration_s"]):
        if type(number) not in (int, float) or not math.isfinite(number) or number < 0:
            raise ValueError("invalid checks timing")
    coverage = json.loads(run["coverage"])
    if not isinstance(coverage, list) or len(coverage) != 3 or type(run["coverage_updated"]) is not bool:
        raise ValueError("invalid checks coverage")
    digest = run["output"]
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("invalid checks output")
    output = (directory / f"builder-{digest}.log").read_bytes()
    if hashlib.sha256(output).hexdigest() != digest:
        raise ValueError("checks output does not match")
    return output.decode()


def markdown_diff(cwd, env, ancestor, head, **spawn):
    """True for an ancestor with a nonempty diff confined to Markdown paths."""
    if not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", ancestor):
        raise ValueError("invalid ancestor commit")
    ancestry = subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, head], cwd=cwd, env=env,
                              capture_output=True, **spawn)
    if ancestry.returncode == 1:
        return False
    ancestry.check_returncode()
    diff = subprocess.check_output(
        ["git", "diff", "--raw", "-z", "--no-renames", "--no-ext-diff",
         "--ignore-submodules=none", ancestor, head, "--"], cwd=cwd, env=env, stderr=subprocess.DEVNULL, **spawn)
    if not diff.endswith(b"\0"):
        return False
    fields = diff[:-1].split(b"\0")
    modes = {b"A": (b":000000", b"100644"), b"D": (b":100644", b"000000"), b"M": (b":100644", b"100644")}
    if len(fields) % 2:
        return False
    for metadata, path in zip(fields[::2], fields[1::2]):
        parts = metadata.split()
        if len(parts) != 5 or tuple(parts[:2]) != modes.get(parts[4]) or not path.endswith(b".md"):
            return False
    return True


def markdown_pass(log, cwd, env, identity, script, **spawn):
    """Find a full checks PASS in this job with the same base and script."""
    if not re.fullmatch(r"round-[1-9][0-9]*", log.parent.name):
        return None
    try:
        head, base, script_hash = checks_key(identity)
        same_modes = same_checks_across_modes(script)
        current = int(log.parent.name.split("-")[1])
        rounds = sorted(
            (int(path.name.split("-")[1]), path) for path in log.parent.parent.iterdir()
            if re.fullmatch(r"round-[1-9][0-9]*", path.name))
        seen = set()
        for number, directory in reversed(rounds):
            if number > current:
                continue
            try:
                records = (directory / log.name).read_text().splitlines()
            except FileNotFoundError:
                continue
            for line in reversed(records):
                run = json.loads(line)
                key = checks_key(run)
                if key is None:
                    continue
                commit, run_base, run_script = key
                if (run_base, run_script) != (base, script_hash) or commit in seen or not completed_check(run):
                    continue
                if commit == head and run["exit_code"]:
                    return None
                if commit != head and not markdown_diff(cwd, env, commit, head, **spawn):
                    seen.add(commit)
                    continue
                passed = run["passed_commit"]
                if passed is not None:
                    if not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", passed):
                        return None
                    seen.add(commit)
                    continue
                if commit == head:
                    return None
                mode = run["mode"]
                if mode not in (None, "full", "round", "merge"):
                    return None
                if not same_modes and mode != identity["mode"]:
                    continue
                if not (run["role"] == "builder" or
                        (run["role"], run["runner"], run["mode"]) == ("gate", "gate", "round")):
                    return None
                return commit, saved_checks(directory, run)
    except (*CHECKS_INPUT_ERRORS, subprocess.CalledProcessError):
        pass
    return None


def stream_builder(child, stopped, saved, capture):
    """Tee the child to disk and the terminal. Only EOF proves a complete log."""
    digest = hashlib.sha256()
    deadline = None
    forward = not capture
    with child.stdout as stream:
        child.stdout = None  # communicate() still owns signal forwarding and wait
        while not stopped():
            if child.poll() is not None:
                # A detached descendant may still hold the pipe.
                deadline = deadline or time.monotonic() + STOP_GRACE_SECONDS
                if time.monotonic() >= deadline:
                    break
            if not select.select([stream], [], [], POLL_SECONDS)[0]:
                continue
            chunk = os.read(stream.fileno(), 65536)
            if not chunk:
                return digest.hexdigest() if saved else None, False
            if saved:
                try:
                    saved.write(chunk)
                    digest.update(chunk)
                except OSError as exc:
                    print(f"heavy: could not save builder output: {exc}", file=sys.stderr)
                    saved = None
            if forward:
                view = memoryview(chunk)
                try:
                    while view and not stopped():
                        try:
                            view = view[os.write(1, view):]
                        except BlockingIOError:
                            started = time.monotonic()
                            select.select([], [1], [], POLL_SECONDS)
                            if deadline is not None:
                                deadline += time.monotonic() - started
                except BrokenPipeError:
                    return None, True
                except OSError:
                    forward = False
    return None, False


def save_builder_run(identity, script, cwd, env, config, before, digest, **spawn):
    identity["clean_after"] = clean_tree(cwd, env, **spawn)
    if not identity["clean_before"] or not identity["clean_after"] or not digest:
        return
    if any(identity[k] != v for k, v in checks_identity(script, cwd, env, **spawn).items()):
        return
    after = coverage_state(cwd, config)
    identity.update(output=digest, coverage=json.dumps(after, default=str), coverage_updated=before != after)


def builder_temp(directory):
    """Hold the lock until publication, even after the slot is released."""
    while True:
        saved = tempfile.NamedTemporaryFile(dir=directory, prefix="builder-", suffix=".tmp", delete=False)
        fcntl.flock(saved, fcntl.LOCK_EX)
        if os.fstat(saved.fileno()).st_nlink:  # pruning may have won the race before flock
            return saved
        saved.close()


def prune_builder_logs(log, directory):
    """Only the latest completed record per head, base and script can be reused."""
    for path in directory.glob("builder-*.tmp"):
        with suppress(FileNotFoundError, BlockingIOError):
            with path.open("rb") as temp:
                fcntl.flock(temp, fcntl.LOCK_EX | fcntl.LOCK_NB)
                path.unlink()

    latest, known, uncertain = {}, set(), set()
    incomplete = False
    log.seek(0)
    for line in log:
        try:
            run = json.loads(line)
            if stopped_diagnostic(run):
                continue
            key = run["commit"], run["base"], run["checks_sh"]
            digest = run.get("output")
            if (type(run["exit_code"]) is not int or type(run.get("stopped", False)) is not bool
                    or not all(isinstance(v, str) or v is None for v in (*key, digest))):
                raise ValueError("invalid checks identity")
        except (ValueError, KeyError, TypeError, RecursionError):
            incomplete = True
            uncertain.update(re.findall("[0-9a-f]{64}", line))
            continue
        if run.get("stopped") is True and run.get("exit_code") in (130, 143):
            continue
        known.add(digest)
        latest[key] = digest if all(key) and run.get("stopped") is False else None
    needed = set(latest.values()) | uncertain
    for path in directory.glob("builder-*.log"):
        digest = path.stem.removeprefix("builder-")
        if incomplete and digest not in known:
            continue  # An unreadable record might be its only reference.
        if re.fullmatch("[0-9a-f]{64}", digest) and digest not in needed:
            path.unlink(missing_ok=True)


def record_checks(path, identity, started_at, result, role, runner, saved=None, interrupted=None):
    def line():
        return json.dumps(dict(identity, started_at=started_at, duration_s=result.seconds,
                               exit_code=result.returncode, role=role, runner=runner)) + "\n"

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+", encoding="utf-8", errors="surrogateescape") as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            if "output" in identity:
                Path(saved.name).replace(path.parent / f"builder-{identity['output']}.log")
            if interrupted:
                interrupted()
            offset = log.seek(0, os.SEEK_END)
            log.write(line())
            log.flush()
            if "stopped" in identity:
                try:
                    prune_builder_logs(log, path.parent)
                except OSError as exc:
                    print(f"heavy: could not prune builder logs: {exc}", file=sys.stderr)
            if interrupted and interrupted():
                # The command has finished, but publication can still be interrupted.
                log.truncate(offset)
                log.write(line())
    except OSError as exc:
        print(f"heavy: could not record checks.sh run: {exc}", file=sys.stderr)


def run(repo, config, cmd, *, cwd=None, env=None, job=None, role=None, prefix="heavy", capture=False, pool="heavy",
        round_number=None, allow_pass=True, allow_markdown=True):
    cwd = str(cwd or Path.cwd())
    env = os.environ.copy() if env is None else env.copy()
    env.pop("FACTORY_PASSED_COMMIT", None)
    info = {"job": job, "role": role, "command": shlex.join(cmd).replace("\n", r"\n"), "cwd": cwd}
    script = checks_script(cmd, cwd)
    reuse = script and config.get("gate_reuse_builder") is True
    builder = role == "builder" or re.fullmatch(r"builder-s[1-9][0-9]*", role or "")

    def refuse_dirty(**spawn):
        status = tree_status(cwd, env, **spawn)
        if status == "":
            return None
        message = "Cannot confirm a clean worktree for checks.sh."
        if status is not None:
            paths = status.splitlines()
            message = "Commit or remove these changes before running checks.sh:\n" + "\n".join(paths[:50])
            if len(paths) > 50:
                message += f"\n... and {len(paths) - 50} more paths"
        if not capture:
            print(f"heavy: {message}", file=sys.stderr)
        return Result(2, message, refused=True)

    if reuse and builder and (refusal := refuse_dirty()):
        return refusal
    log, identity = None, None
    if script:
        try:
            log = checks_log(repo, cwd, env, job, round_number)
        except OSError as exc:
            print(f"heavy: could not locate the checks.sh log: {exc}", file=sys.stderr)
    saved = None
    interrupted, sender = None, {}
    started_at = None
    waited, blocker = 0, None
    recorded_interrupt = False
    runner = "gate" if prefix == "gate" else "heavy"
    retry = False

    def on_signal(signum, _frame):
        nonlocal interrupted
        interrupted = interrupted or signum

    def stopped():
        nonlocal interrupted, sender
        if mask is not None and not interrupted:
            if event := signal.sigtimedwait(previous, 0):
                interrupted = event.si_signo
                if event.si_pid > 0:
                    sender["signal_sender_pid"] = event.si_pid
                    with suppress(OSError):
                        cmdline = Path(f"/proc/{event.si_pid}/cmdline").read_bytes()
                        if cmdline:
                            sender["signal_sender_command"] = os.fsdecode(cmdline.rstrip(b"\0").replace(b"\0", b" "))
        return interrupted

    def mark_interrupted():
        nonlocal recorded_interrupt
        if stopped() and not recorded_interrupt:
            result.returncode = 128 + interrupted
            identity.update(signal=signal.Signals(interrupted).name, stopped=True, **sender)
            recorded_interrupt = True
            return True
        return False

    previous = {sig: signal.signal(sig, on_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
    # sigtimedwait provides the kernel's sender info. Restore the original
    # mask in the child so forwarding to the child group still works.
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, previous) if script and hasattr(signal, "sigtimedwait") else None
    spawn = {"preexec_fn": lambda: signal.pthread_sigmask(signal.SIG_SETMASK, mask)} if mask is not None else {}
    try:
        with slot(repo, config, info, stopped, pool=pool, prefix=prefix, env=env) as (child_env, waited, blocker):
            if stopped():
                raise Stopped
            if reuse and builder and (refusal := refuse_dirty(**spawn)):
                refusal.waited, refusal.blocked_by = waited, blocker
                return refusal
            passed, passed_output = None, None
            if log:
                try:
                    identity = checks_identity(script, cwd, child_env, **spawn)
                    if reuse:
                        identity["passed_commit"] = None
                    round_gate = role == "gate" and prefix == "gate" and identity["mode"] == "round"
                    if (reuse and allow_pass and (role == "builder" or round_gate)
                            and builder_command(repo, cmd, script)
                            and git_value(cwd, child_env, "rev-parse", "--show-prefix", **spawn) == ""):
                        identity["clean_before"] = clean_tree(cwd, child_env, **spawn)
                        if identity["clean_before"]:
                            if allow_markdown and (anchor := markdown_pass(log, cwd, child_env, identity, script, **spawn)):
                                passed, passed_output = anchor
                            before = coverage_state(cwd, config)
                            log.parent.mkdir(parents=True, exist_ok=True)
                            saved = builder_temp(log.parent)
                except (OSError, RuntimeError) as exc:
                    print(f"heavy: could not identify checks.sh run: {exc}", file=sys.stderr)
            if passed:
                child_env = dict(child_env, FACTORY_PASSED_COMMIT=passed)
                identity["passed_commit"] = passed
            if stopped():
                raise Stopped
            started_at = time.time()
            started = time.monotonic()
            output = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT} if capture or saved else {}
            broken = False
            with subprocess.Popen(cmd, cwd=cwd, env=child_env, start_new_session=True,
                                  text=capture and not saved, **output, **spawn) as child:
                if saved:
                    digest, broken = stream_builder(child, stopped, saved, capture)
                stdout = communicate(child, stopped)
            code = 128 + interrupted if stopped() else child.returncode
            if broken and code == 0:
                code = 128 + signal.SIGPIPE
            result = Result(code if code >= 0 else 128 - code, stdout, time.monotonic() - started,
                            waited, blocker, passed, passed_output)
            if saved:
                try:
                    if capture and (role == "gate" or code):
                        # The gate needs the full log. The builder hook shows only the tail.
                        saved.seek(0 if role == "gate" else max(0, saved.tell() - 65536))
                        result.stdout = saved.read().decode(errors="replace")
                    saved.flush()
                    if code == 0:
                        save_builder_run(identity, script, cwd, child_env, config, before, digest, **spawn)
                except (OSError, RuntimeError) as exc:
                    print(f"heavy: could not save builder output: {exc}", file=sys.stderr)
            # A shortened check must still describe the tree it started on.
            retry = bool(passed and code == 0 and (not identity.get("clean_after") or "output" not in identity))
        if identity:
            sig = -child.returncode if child.returncode < 0 else None
            if sig:
                try:
                    name = signal.Signals(sig).name
                except ValueError:
                    name = f"SIGRTMIN+{sig - signal.SIGRTMIN}"
                identity["signal"] = name
            if reuse:
                identity["stopped"] = sig is not None
            mark_interrupted()
            record_checks(log, identity, started_at, result, role, runner, saved, mark_interrupted)
    except Stopped:
        result = Result(128 + interrupted, waited=waited, blocked_by=blocker)
    finally:
        if saved:
            with suppress(OSError):
                saved.close()
            with suppress(OSError):
                Path(saved.name).unlink(missing_ok=True)
        if mask is not None:
            stopped()
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if interrupted:
        result.returncode = 128 + interrupted
        if log and not recorded_interrupt:
            diagnostic = dict(signal=signal.Signals(interrupted).name, stopped=True, diagnostic_only=True, **sender)
            record_checks(log, diagnostic, started_at, result, role, runner)
        return result
    if retry:
        print("heavy: shortened checks lost their evidence; running full checks.", file=sys.stderr)
        return run(repo, config, cmd, cwd=cwd, env=env, job=job, role=role, prefix=prefix, capture=capture,
                   pool=pool, round_number=round_number, allow_pass=allow_pass, allow_markdown=False)
    return result


def wait_blocker(info, job):
    info = info or {}
    holder_job, role = info.get("job"), info.get("role")
    if not holder_job:
        return role or "another heavy command"
    label = f"gate {holder_job}" if role == "gate" else " ".join(filter(None, (holder_job, role)))
    return label + (" (self-queueing)" if holder_job == job else "")


def record_wait(repo, job, role, result, pool="heavy"):
    if job and role and result.waited > 0:
        # Release this slot before taking the job lock.
        try:
            subprocess.run([str(repo / "factory" / "bin" / "job"), "_heavy-wait", job, role,
                            str(result.waited), wait_blocker(result.blocked_by, job), pool],
                           cwd=repo, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        except OSError as exc:
            print(f"heavy: could not record wait: {exc}", file=sys.stderr)


def main(argv):
    if not argv or argv == ["--help"]:
        print(__doc__.strip(), file=sys.stdout if argv else sys.stderr)
        return 0 if argv else 2
    pool = "heavy"
    if argv[0] == "--pool":
        if len(argv) < 3 or argv[1] not in SLOT_ENVS:
            print(__doc__.strip(), file=sys.stderr)
            return 2
        pool, argv = argv[1], argv[2:]
    try:
        env = os.environ.copy()
        env.pop("FACTORY_PASSED_COMMIT", None)
        job, role = env.get("FACTORY_JOB"), env.get("FACTORY_ROLE")
        nested = SLOT_ENVS[pool] in env
        needs_base = job and "FACTORY_BASE_REF" not in env
        cwd = Path.cwd()
        script = checks_script(argv, cwd)
        if nested and not needs_base and not script:
            os.execvpe(argv[0], argv, env)
        # Browser scripts can take heavy slots. Forbid the reverse order.
        if pool == "browser" and not nested and SLOT_ENVS["heavy"] in os.environ:
            raise ValueError("start the browser session before taking a heavy slot")
        try:
            repo = main_checkout(cwd)
        except subprocess.CalledProcessError:
            if nested:
                os.execvpe(argv[0], argv, env)
            raise
        else:
            if needs_base:
                # Job state is optional for running heavy commands.
                with suppress(OSError, ValueError, KeyError, TypeError):
                    state = jobfiles.load_job(repo / "factory" / "jobs", job)
                    _, base_ref = jobfiles.builder_check_context(state, role=role, cwd=cwd)
                    if base_ref:
                        env["FACTORY_BASE_REF"] = base_ref
        if nested and not script:
            os.execvpe(argv[0], argv, env)
        try:
            config = json.loads((repo / "factory" / "config.json").read_text())
            if not isinstance(config, dict):
                raise ValueError("expected config.json to contain an object")
        except (OSError, ValueError):
            if not nested:
                raise
            config = {}
        result = run(repo, config, argv, env=env, job=job, role=role, pool=pool, prefix=pool)
    except subprocess.CalledProcessError as exc:
        print(f"heavy: cannot find the factory's Git checkout: {exc.stderr}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"heavy: {exc}", file=sys.stderr)
        return 127 if isinstance(exc, FileNotFoundError) else 126 if isinstance(exc, PermissionError) else 2
    record_wait(repo, job, role, result, pool)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
