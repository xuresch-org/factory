"""Project-level skills for builders and reviewers."""

import os
import re
import shutil
import subprocess
from pathlib import Path


def entries(config):
    configured = config.get("skills")
    if not isinstance(configured, list):
        return
    for item in configured:
        entry = {"name": item} if isinstance(item, str) else item
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name):
            continue
        paths = entry.get("paths")
        yield name, [path for path in paths if isinstance(path, str)] if isinstance(paths, list) else []


def resolve(checkout, name):
    local = checkout / ".agents" / "skills" / name / "SKILL.md"
    try:
        if local.is_file():
            return local
        global_skill = Path.home() / ".agents" / "skills" / name / "SKILL.md"
        if global_skill.is_file():
            return global_skill
    except (OSError, RuntimeError):
        return None
    return None


def prompt(checkout, config, role):
    skills = []
    for name, paths in entries(config):
        location = resolve(checkout, name)
        scope = ", ".join(paths) if paths else "all paths"
        skills.append(f"{name} ({location or 'missing'}, applies to {scope})")
    if not skills:
        return ""
    instruction = ("Read each applicable skill before editing its paths. List the skills read in build.md."
                   if role.startswith("builder") else "Check changes against the skills that apply under Standards.")
    return "Project skills: " + "; ".join(skills) + ". " + instruction


def warnings(checkout, config):
    names = {name for name, _ in entries(config)}
    if not names:
        return
    missing = {name for name in names if not resolve(checkout, name)}
    for name in sorted(missing):
        yield f"skill {name} is missing from .agents/skills here and in your home directory"
    installed = sorted(names - missing)
    if not installed or not shutil.which("npx"):
        return
    try:
        result = subprocess.run(["npx", "--offline", "--yes", "skills", "check", *installed],
                                cwd=checkout, env=dict(os.environ, CI="1", DISABLE_TELEMETRY="1", NO_COLOR="1"),
                                capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return
    # The CLI returns 1 for an available update as well as an error. Read only
    # explicit named update rows, including the format used by older releases.
    if result.returncode not in {0, 1}:
        return
    reported = set()
    for line in result.stdout.splitlines():
        if not re.search(r"has an update|update available|outdated|[↑→⟶]", line, re.I):
            continue
        reported.update(name for name in installed
                        if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", line))
    for name in sorted(reported):
        yield f"skill {name} has an available update"
