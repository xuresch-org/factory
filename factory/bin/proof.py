"""Read proof reports and publish their evidence without touching a checkout."""

import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

import jobfiles


CONTEXT = "factory/proof"
REF = "refs/heads/factory-evidence"
TEXT_FALLBACK = "Proof evidence fell back to text on the PR. See proof/proof.md for local evidence."
IMAGE = re.compile(r"\.(?:png|jpe?g|webp|gif)$", re.I)
VIDEO = re.compile(r"\.(?:webm|mp4)$", re.I)
EVIDENCE = re.compile(r"^- `([\w.-]+)`\s*(?:—|-|:)\s*(.+)$", re.M)
FRAME = re.compile(r"^(before|after)-(\d+)-")
MB = 1024 * 1024


def kind(spec):
    claim = jobfiles.section(spec, "Main claim") if spec.is_file() else None
    match = re.search(r"^Kind:\s*(new|changed|none)\s*$", claim or "", re.I | re.M)
    return match[1].lower() if match else None


def result(path, head):
    state = jobfiles.verdict("proof", path)
    if not head or state in {jobfiles.PENDING, jobfiles.INVALID}:
        return None
    fields = jobfiles.header(path)
    if fields.get("HEAD") != head:
        return None
    heading = {"FAILED": "Failure", "BLOCKED": "Blocked"}.get(state)
    detail = jobfiles.section(path, heading) if heading else fields.get("CLAIM")
    why = next(iter((detail or "").splitlines()), "").strip()
    return {"state": state, "head": head, "why": why or {
        "PROVEN": "the scenario demonstrated the claim",
        "FAILED": "the scenario did not demonstrate the claim",
        "BLOCKED": "the scenario could not run",
    }[state]}


def evidence(path):
    """Only listed image and video files beside proof.md can be published."""
    captions = {}
    for name, caption in EVIDENCE.findall(jobfiles.section(path, "Evidence") or ""):
        if IMAGE.search(name) or VIDEO.search(name):
            captions.setdefault(name, caption)
    return captions


def uploadable(folder, names):
    images, videos, total = 0, 0, 0
    for name in names:
        path = folder / name
        if path.is_symlink() or not path.is_file():
            continue
        size = path.stat().st_size
        if IMAGE.search(name):
            if not 0 < size <= MB or images >= 12 or total + size > 6 * MB:
                continue
            images += 1
            total += size
        else:
            if not 0 < size <= 10 * MB or videos:
                continue
            videos += 1
        yield path


class EvidenceBranch:
    def __init__(self, repo):
        self.repo = repo

    def git(self, *args, index=None, input=None, check=True):
        env = dict(os.environ, GIT_INDEX_FILE=str(index)) if index is not None else None
        return subprocess.run(["git", *args], cwd=self.repo, env=env, input=input,
                              capture_output=True, text=True, check=check, timeout=60)

    def tip(self):
        remote = self.git("ls-remote", "--refs", "origin", REF).stdout
        if not remote:
            return None
        tip = remote.partition("\t")[0]
        self.git("fetch", "--no-tags", "--no-write-fetch-head", "origin", tip)
        return tip

    def commit(self, tip, edit, message, *, orphan=False):
        with tempfile.TemporaryDirectory(prefix="factory-evidence-") as directory:
            index = Path(directory) / "index"
            self.git("read-tree", tip or "--empty", index=index)
            edit(index)
            tree = self.git("write-tree", index=index).stdout.strip()
            if tip and not orphan and tree == self.git("rev-parse", f"{tip}^{{tree}}").stdout.strip():
                return tip
            parent = ("-p", tip) if tip and not orphan else ()
            return self.git("commit-tree", tree, *parent, "-m", message).stdout.strip()

    def publish(self, job_id, head, files):
        prefix = f"{job_id}/{head[:7]}/"
        objects = {
            prefix + path.name: self.git("hash-object", "-w", "--no-filters", "--", str(path)).stdout.strip()
            for path in files
        }

        def add(index):
            entries = "".join(f"100644 {sha}\t{name}\0" for name, sha in objects.items())
            self.git("update-index", "-z", "--index-info", index=index, input=entries)

        for attempt in range(2):
            tip = self.tip()
            commit = self.commit(tip, add, f"chore(evidence): add proof for {head[:7]}")
            if commit == tip:
                break
            # The evidence commit contains media and has no working checkout for the project hook.
            push = self.git("push", "--no-verify", "origin", f"{commit}:{REF}", check=False)
            if push.returncode == 0:
                break
            # A competing append (or branch creation) can race this push.
            if attempt or self.tip() == tip:
                raise RuntimeError((push.stderr or push.stdout).strip())
        return commit, prefix

    def prune(self, days):
        tip = self.tip()
        if not tip:
            return 0
        cutoff = time.time() - days * 86400
        latest, preserved = {}, {}
        stamp = 0
        for line in self.git("log", "--format=@%ct%n%b", "--name-only", "--diff-filter=AM",
                             tip, "--").stdout.splitlines():
            if line.startswith("@"):
                stamp = int(line[1:])
            elif line.startswith("Factory-Evidence-Job: "):
                _, when, job_id = line.split(maxsplit=2)
                preserved[job_id] = int(when)
            elif "/" in line:
                job_id = line.split("/", 1)[0]
                latest.setdefault(job_id, preserved.get(job_id, stamp))
        tracked = self.git("ls-tree", "-r", "--name-only", "-z", tip).stdout.split("\0")
        drop = [path for path in tracked if "/" in path and latest.get(path.split("/", 1)[0], 0) < cutoff]
        if not drop:
            return 0

        def remove(index):
            self.git("update-index", "--force-remove", "-z", "--stdin", index=index,
                     input="\0".join(drop) + "\0")

        history = "\n".join(f"Factory-Evidence-Job: {when} {job_id}"
                            for job_id, when in sorted(latest.items()) if when >= cutoff)
        commit = self.commit(tip, remove, f"chore(evidence): prune old proof files\n\n{history}", orphan=True)
        self.git("push", "--no-verify", f"--force-with-lease={REF}:{tip}", "origin", f"{commit}:{REF}")
        return len({path.split("/", 1)[0] for path in drop})


def render(path, record, captions, links):
    fields = jobfiles.header(path)
    lines = ["## Proof", "", f"**{record['state']}** on `{record['head'][:7]}` — {record['why']}"]
    before = fields.get("BEFORE")
    changed = fields.get("KIND", "").lower() == "changed"
    if before and changed:
        lines += [f"Before: {before} ({fields.get('BASE', 'unknown')})."]
    if steps := jobfiles.section(path, "Steps"):
        lines += ["", "### Steps", "", steps]
    paired, other = {}, []
    for name, caption in captions.items():
        caption = caption.replace("|", r"\|")
        url = links.get(name)
        if not url:
            item = f"`proof/{name}` (local only) — {caption}"
        elif IMAGE.search(name):
            alt = caption.replace("]", r"\]")
            item = f"![{alt}]({url})"
        else:
            item = f"[{name}]({url}) — {caption}"
        if (match := FRAME.match(name)) and IMAGE.search(name):
            paired.setdefault(int(match[2]), {}).setdefault(match[1], []).append(item)
        else:
            other.append(item)
    if paired and changed:
        lines += ["", "| Before | After |", "| --- | --- |"]
        for _, row in sorted(paired.items()):
            cells = ["<br>".join(row.get(side, [])) or "—" for side in ("before", "after")]
            lines.append("| " + " | ".join(cells) + " |")
    else:
        for _, row in sorted(paired.items()):
            other.extend(row.get("after", []) + row.get("before", []))
    if other:
        lines += ["", *[f"- {item}" for item in other]]
    return "\n".join(lines)


def links(repo_url, commit, prefix, files):
    return {path.name: f"{repo_url}/blob/{commit}/{quote(prefix + path.name)}?raw=true"
            for path in files}
