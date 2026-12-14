#!/usr/bin/env python3
"""tenken: build an HTML page for reviewing a diff against an AI-written checklist.

The list of diff hunks (runs of changed lines) and their IDs is produced here,
deterministically. The AI only writes checklist.json (the checks and the IDs of
the hunks that are evidence for each). This script does not judge whether the
checklist is right: it rejects malformed input and reports IDs that are not in
the diff, nothing more.

The tool is meant to be run again and again while a change is being fixed.
Hunk IDs are derived from hunk content, so a hunk untouched by a fix keeps its
ID, and an old checklist.json still renders.

Usage (run inside the repository to review):
  python3 tenken.py hunks [--base <rev>] [--head <rev>] [-- <pathspec>...]
    Write hunks.txt: the commit messages, then every hunk with its ID, its
    lines and surrounding context (read this when writing checklist.json).
    base defaults to origin/HEAD, head to the current branch. Pathspecs are
    relative to the repository root.
  python3 tenken.py render [<name>]
    Read checklist.json, write tenken.html and open it. hunks.txt is rewritten
    too, so it matches the new head after fixes. <name> is the name `hunks`
    printed; it defaults to the current branch.

Files live in <git-common-dir>/tenken/<name>/, so they are never committed.
`hunks` also saves the range there (range.json), so `render` uses the same one.
The diff runs from the merge base of base and head to head (the same range as a
GitHub pull request). Standard library only, so the skill works right after a
clone.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import webbrowser
from pathlib import Path

CONTEXT = 3

# Pin how the diff is computed so that the user's git configuration cannot change it.
# IDs come from the diff content, so a config that splits the diff differently would
# change the IDs and drop every tick. All of these are git's defaults, so IDs stay the
# same for anyone on the default configuration.
# --ignore-submodules=none: otherwise diff.ignoreSubmodules, or submodule.<name>.ignore in a
# committed .gitmodules, hides submodule changes from both the extraction and the numstat
# check, and they vanish without the check noticing.
DIFF_OPTS = ["--no-color", "--no-ext-diff", "--no-textconv", "--diff-algorithm=myers", "--indent-heuristic", "--ignore-submodules=none"]


def fail(msg):
    print(msg, file=sys.stderr)
    sys.exit(1)


def parse_args(argv):
    if not argv or argv[0] not in ("hunks", "render"):
        fail("usage: tenken.py hunks [--base <rev>] [--head <rev>] [-- <pathspec>...] | tenken.py render [<name>]")
    opts = {"command": argv[0], "pathspec": [], "base": None, "head": None, "name": None}
    rest = argv[1:]
    i = 0
    while i < len(rest):
        a = rest[i]
        if opts["command"] == "hunks" and a == "--":
            opts["pathspec"] = rest[i + 1:]
            break
        if opts["command"] == "hunks" and a in ("--base", "--head"):
            i += 1
            if i >= len(rest):
                fail(f"missing value for {a}")
            opts[a[2:]] = rest[i]
        elif opts["command"] == "render" and not a.startswith("-") and opts["name"] is None:
            opts["name"] = a
        else:
            fail(f"unknown argument: {a}")
        i += 1
    return opts


def git(repo, args, errors="replace"):
    """Run git and return its output as text.

    File contents may not be UTF-8; undecodable bytes become U+FFFD instead of
    stopping the run (IDs and display are both based on that text).
    Paths are read with errors="surrogateescape": the undecodable bytes survive
    and can be passed back to git, so files with non-UTF-8 names can still be
    extracted. Display and IDs use the name cleaned up by shown().
    """
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True)
    if r.returncode != 0:
        fail(f"git {' '.join(args)} failed:\n{r.stderr.decode('utf-8', 'replace')}")
    return r.stdout.decode("utf-8", errors)


def git_try(repo, args):
    """Like git(), but return None instead of stopping when git fails."""
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True)
    return r.stdout.decode("utf-8", "replace").strip() if r.returncode == 0 else None


def shown(raw_path):
    """Turn a path read with surrogateescape into text for display and IDs.

    Undecodable bytes become U+FFFD. A valid UTF-8 path comes back unchanged.
    """
    return raw_path.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def list_files(repo, base, head, pathspec):
    """List the changed files from `git diff --raw -z`.

    With -z, paths are not quoted, so any file name is read as is.
    """
    parts = git(repo, ["diff", "--raw", "-z", "-M", "--no-color", "--ignore-submodules=none", base, head, "--", *pathspec], "surrogateescape").split("\0")
    files = []
    i = 0
    while i < len(parts):
        meta = parts[i]
        i += 1
        if not meta:
            continue
        old_mode, new_mode, old_oid, new_oid, status = meta[1:].split(" ")[:5]
        kind = status[0]
        p1 = parts[i]
        i += 1
        p2 = None
        if kind in ("R", "C"):
            p2 = parts[i]
            i += 1
        files.append({
            "kind": kind,
            "old_mode": old_mode,
            "new_mode": new_mode,
            "old_oid": old_oid,
            "new_oid": new_oid,
            "old_path": None if kind == "A" else p1,
            "new_path": None if kind == "D" else (p2 if p2 is not None else p1),
        })
    return files


HUNK_HEADER = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)", re.DOTALL)


def looks_binary(repo, oid):
    """git's own test without attributes: a NUL byte in the first 8000 bytes."""
    if set(oid) == {"0"}:  # the missing side of an added or deleted file
        return False
    r = subprocess.run(["git", "-C", repo, "cat-file", "blob", oid], capture_output=True)
    if r.returncode != 0:
        fail(f"git cat-file blob {oid} failed:\n{r.stderr.decode('utf-8', 'replace')}")
    return b"\0" in r.stdout[:8000]


def file_hunks(repo, base, head, f):
    """Diff one file with -U0 and split it into hunks.

    Paths are not parsed from this output (list_files supplies them), so the
    header format does not matter.
    """
    hunks, binary = parse_diff(diff_file(repo, base, head, f, []))
    # Attributes (-diff, binary) from .gitattributes, .git/info/attributes or
    # core.attributesFile make git call a text file binary and hide its lines. Those
    # come from outside the reviewed commits, so recheck the content and diff it as text.
    if binary and not looks_binary(repo, f["old_oid"]) and not looks_binary(repo, f["new_oid"]):
        hunks, binary = parse_diff(diff_file(repo, base, head, f, ["--text"]))
    return hunks, binary


def diff_file(repo, base, head, f, extra):
    paths = list(dict.fromkeys(p for p in (f["old_path"], f["new_path"]) if p is not None))
    # --inter-hunk-context=0: if diff.interHunkContext merges nearby hunks, the
    # context lines between them are dropped and line numbers shift.
    return git(repo, [
        "--literal-pathspecs", "diff", "-U0", "--inter-hunk-context=0", "-M", *DIFF_OPTS, *extra,
        "--src-prefix=a/", "--dst-prefix=b/", base, head, "--", *paths,
    ])


def parse_diff(text):
    hunks = []
    hunk = None
    binary = False
    # Not splitlines(): it also splits on \r and U+2028. git separates lines with \n only.
    for line in text.split("\n"):
        # Even for one file, a type change (status T, e.g. file to symlink) comes out
        # as two sections, a deletion and an addition. Close the current hunk so the
        # next section's --- and +++ lines are not counted as its lines.
        if line.startswith("diff --git "):
            hunk = None
            continue
        m = HUNK_HEADER.fullmatch(line)
        if m:
            o_start, o_count, n_start, n_count, func = m.groups()
            hunk = {
                "header": f"@@ -{o_start}{'' if o_count is None else ',' + o_count} +{n_start}{'' if n_count is None else ',' + n_count} @@",
                "func": func,
                "old_start": int(o_start),
                "old_count": 1 if o_count is None else int(o_count),
                "new_start": int(n_start),
                "new_count": 1 if n_count is None else int(n_count),
                "lines": [],
            }
            hunks.append(hunk)
            continue
        if hunk is None:
            if line.startswith("Binary files "):
                binary = True
            continue
        # Keep "\ No newline at end of file". Without it, a hunk that only changes
        # the final newline would show two identical lines.
        if line.startswith(("+", "-", "\\")):
            hunk["lines"].append(line)
    return hunks, binary


def file_units(f, binary, hunk_count):
    """Turn changes that have no hunk (renames and the like) into file-level hunks.

    Without these, coverage could reach 100% while a change was never looked at.
    """
    kind = f["kind"]
    units = []
    if kind == "R":
        units.append(f"renamed: {shown(f['old_path'])} → {shown(f['new_path'])}")
    if kind == "T":
        units.append(f"type changed: {f['old_mode']} → {f['new_mode']}")
    elif kind not in ("A", "D") and f["old_mode"] != f["new_mode"]:
        units.append(f"mode changed: {f['old_mode']} → {f['new_mode']}")
    if binary:
        # The blob IDs make the ID change when the content changes; otherwise a tick
        # would survive replacing the file again.
        old, new = f["old_oid"][:7], f["new_oid"][:7]
        units.append({"A": f"binary file added ({new})", "D": f"binary file deleted ({old})"}.get(kind, f"binary file changed ({old} → {new})"))
    if not units and hunk_count == 0:
        units.append({"A": "empty file added", "D": "empty file deleted"}.get(kind, "changed without a content diff"))
    return units


def collect(repo, base, head, pathspec):
    out = []
    for f in list_files(repo, base, head, pathspec):
        hunks, binary = file_hunks(repo, base, head, f)
        raw_path = f["new_path"] if f["new_path"] is not None else f["old_path"]
        path = shown(raw_path)
        for label in file_units(f, binary, len(hunks)):
            out.append({"path": path, "raw_path": raw_path, "header": "file change", "func": "", "lines": [label], "unit": True, "file": f})
        for h in hunks:
            out.append({"path": path, "raw_path": raw_path, **h, "unit": False, "file": f})
    # The ID is a hash of the content (path and changed lines). Line numbers are left
    # out, so lines added or removed above a hunk do not change its ID. Identical hunks
    # in one file are told apart by their occurrence count.
    # When changing this, check that existing IDs stay the same: a changed ID drops every tick.
    seen = {}
    ids = set()
    for h in out:
        body = f"{h['path']}\0" + "\n".join(h["lines"])
        n = seen.get(body, 0) + 1
        seen[body] = n
        h["id"] = hashlib.sha256(f"{body}\0{n}".encode("utf-8")).hexdigest()[:8]
        if h["id"] in ids:
            fail(f"hunk ID collision ({h['id']}); use more digits for IDs")
        ids.add(h["id"])
    return out


def verify_against_numstat(repo, base, head, pathspec, hunks):
    """Check per file that no hunk was missed, against git's own count (--numstat).

    A total over all files could hide mismatches that cancel out, so each file is
    compared on its own. With --numstat -z, a rename record is "added\\tdeleted\\t"
    followed by the old and new paths, each NUL-terminated.
    """
    # Use the same context size as the extraction (-U0). git trims the common tail
    # according to the context size before diffing, so for large files numstat with
    # 3 context lines and -U0 can produce different diffs. Passing -U0 would also
    # print the patch, so set the context through config instead.
    parts = git(repo, ["-c", "diff.context=0", "diff", "--numstat", "-z", "-M", *DIFF_OPTS, base, head, "--", *pathspec], "surrogateescape").split("\0")
    expected = {}
    i = 0
    while i < len(parts):
        rec = parts[i]
        i += 1
        if not rec:
            continue
        added, deleted, path = rec.split("\t", 2)
        key = path
        if path == "":
            i += 1  # old path
            key = parts[i]
            i += 1
        expected[key] = None if added == "-" else (int(added), int(deleted))
    actual = {}
    for h in hunks:
        c = actual.setdefault(h["raw_path"], [0, 0])
        if h["unit"]:
            continue
        for l in h["lines"]:
            if l.startswith("+"):
                c[0] += 1
            elif l.startswith("-"):
                c[1] += 1
    errors = []
    for path, e in expected.items():
        a = actual.get(path)
        if a is None:
            errors.append(f"file not extracted: {shown(path)}")
        # numstat has no line counts for binary files; only check that the file is there
        elif e is not None and (e[0], e[1]) != (a[0], a[1]):
            errors.append(f"line counts differ: {shown(path)} (git: +{e[0]} -{e[1]}, extracted hunks: +{a[0]} -{a[1]})")
    for path in actual:
        if path not in expected:
            errors.append(f"file not in git's diff: {shown(path)}")
    if errors:
        fail("The extracted diff does not match git's count. This is a bug in tenken.py:\n" + "\n".join(f"  {e}" for e in errors))


def context_for(repo, base, head, hunks):
    """Take the lines around a hunk from the new file (the old file for pure deletions).

    Context stops short of the neighbouring hunks in the same file: with -U0 they can
    be one line away, and their changed lines would otherwise show as unchanged code
    with wrong line numbers.
    """
    cache = {}
    by_file = {}
    for h in hunks:
        if not h["unit"]:
            by_file.setdefault(id(h["file"]), []).append(h)

    def file_lines(rev, path):
        key = f"{rev}:{path}"
        if key not in cache:
            lines = git(repo, ["show", key]).split("\n")
            if lines and lines[-1] == "":
                lines.pop()
            cache[key] = lines
        return cache[key]

    def context(h, n):
        if h["unit"]:
            return [], []
        # A submodule pointer (gitlink) has no content for git show; its diff is a single
        # "Subproject commit" line.
        if "160000" in (h["file"]["old_mode"], h["file"]["new_mode"]):
            return [], []
        use_new = h["new_count"] > 0
        lines = file_lines(head, h["file"]["new_path"]) if use_new else file_lines(base, h["file"]["old_path"])
        side = "new" if use_new else "old"
        start, count = h[f"{side}_start"], h[f"{side}_count"]
        first, last = max(1, start - n), start + count - 1 + n  # 1-based lines to show
        for o in by_file[id(h["file"])]:
            if o is h:
                continue
            s, c = o[f"{side}_start"], o[f"{side}_count"]
            # A hunk with count 0 sits between line s and line s + 1 on this side.
            o_first, o_last = (s, s + c - 1) if c > 0 else (s + 1, s)
            if o_last < start:
                first = max(first, o_last + 1)
            elif o_first > start + count - 1:
                last = min(last, o_first - 1)
        return lines[first - 1:start - 1], lines[start - 1 + count:last]

    return context


NONE = "__none__"  # must match NONE.id in template.html


def check_checklist(doc, known):
    """Validate the shape of checklist.json.

    IDs that are not in the diff are returned rather than rejected: the hunk was
    removed by a fix, or the ID was mistyped.
    """
    errors = []
    missing = []
    ids = set()
    questions = set()

    def text(v):
        return isinstance(v, str) and v != ""

    checklist = doc.get("checklist") if isinstance(doc, dict) else None
    if not isinstance(checklist, list) or not checklist:
        errors.append("no checklist")
        checklist = []
    for c in checklist:
        if not isinstance(c, dict):
            errors.append(f"check is not an object: {json.dumps(c, ensure_ascii=False)}")
            continue
        cid = c.get("id")
        label = cid if text(cid) else json.dumps(cid, ensure_ascii=False)
        if not text(cid):
            errors.append(f"check without a string id: {json.dumps(c.get('check'), ensure_ascii=False)}")
        elif cid in ids:
            errors.append(f"duplicate check id: {cid}")
        # The page uses __none__ for "Not in the checklist", both as an item ID and as a tick key.
        elif cid == NONE:
            errors.append(f"reserved check id: {NONE}")
        else:
            ids.add(cid)
        check = c.get("check")
        if not text(check):
            errors.append(f"missing check (the question, a string): {label}")
        # Ticks are keyed by the question text, so two identical questions would share ticks.
        elif check in questions:
            errors.append(f"two checks ask the same question: {label}")
        elif check == NONE:
            errors.append(f"reserved question text: {NONE}")
        else:
            questions.add(check)
        if not text(c.get("short")):
            errors.append(f"missing short (the check's short name, a string): {label}")
        hunks = c.get("hunks")
        if not isinstance(hunks, list):
            errors.append(f"missing hunks (an array of hunk IDs): {label}")
            continue
        seen = set()
        for hid in hunks:
            if not text(hid):
                errors.append(f"hunk ID is not a string: {label} {json.dumps(hid, ensure_ascii=False)}")
                continue
            if hid in seen:
                errors.append(f"duplicate hunk within one check: {label} {hid}")
            seen.add(hid)
            if hid not in known:
                missing.append(f"{label} {hid}")
    return errors, missing


def rows_of(h, before, after):
    """Give every displayed line its old and new line numbers (two columns, as on GitHub).

    Context line numbers are computed from the header (@@ -a,b +c,d @@). When a
    count is 0, the header's start points at the line before the change, so where
    the surrounding lines sit depends on whether the count is 0.
    """
    if h["unit"]:
        return [{"kind": "meta", "o": None, "n": None, "t": t} for t in h["lines"]]
    old_last = h["old_start"] - 1 if h["old_count"] > 0 else h["old_start"]
    new_last = h["new_start"] - 1 if h["new_count"] > 0 else h["new_start"]
    old_next = h["old_start"] + h["old_count"] if h["old_count"] > 0 else h["old_start"] + 1
    new_next = h["new_start"] + h["new_count"] if h["new_count"] > 0 else h["new_start"] + 1
    rows = []
    for i, t in enumerate(before):
        back = len(before) - 1 - i
        rows.append({"kind": "ctx", "o": old_last - back, "n": new_last - back, "t": t})
    o = h["old_start"]
    n = h["new_start"]
    for l in h["lines"]:
        if l.startswith("-"):
            rows.append({"kind": "del", "o": o, "n": None, "t": l[1:]})
            o += 1
        elif l.startswith("+"):
            rows.append({"kind": "add", "o": None, "n": n, "t": l[1:]})
            n += 1
        else:
            rows.append({"kind": "meta", "o": None, "n": None, "t": l})
    for j, t in enumerate(after):
        rows.append({"kind": "ctx", "o": old_next + j, "n": new_next + j, "t": t})
    return rows


def reject_constant(name):
    raise ValueError(f"not a JSON value: {name}")


def current_branch(repo):
    """The checked-out branch, or the commit ID when HEAD is detached."""
    return git_try(repo, ["symbolic-ref", "-q", "--short", "HEAD"]) or git(repo, ["rev-parse", "HEAD"]).strip()


def dir_name(rev):
    """A relative directory path for a revision, kept inside the tenken directory.

    "/" stays a separator, so feature/foo and feature-foo do not collide (git itself
    cannot hold both feature and feature/foo). Other characters outside letters,
    digits, ".", "_" and "-" become "-", and ".", ".." and empty segments are dropped.
    """
    segments = [re.sub(r"[^\w.-]+", "-", s) for s in rev.split("/")]
    return "/".join(s for s in segments if s not in ("", ".", "..")) or "head"


def work_dir(repo, name, create):
    # The common dir is shared by every worktree, so all worktrees see the same reviews.
    # Older git prints it relative to the directory git runs in (repo); joining keeps an
    # absolute answer as is. --path-format=absolute would need git 2.31.
    common = Path(repo) / git(repo, ["rev-parse", "--git-common-dir"]).strip()
    d = common / "tenken" / name
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d


def resolve(repo, rng):
    """Resolve a saved range to (merge base, head commit)."""
    base = git(repo, ["merge-base", rng["base"], rng["head"]]).strip()
    head = git(repo, ["rev-parse", rng["head"]]).strip()
    return base, head


def commits_text(repo, base, head):
    """Commit messages from base to head, oldest first. Bodies are indented by two spaces."""
    out = []
    log = git(repo, ["log", "--reverse", "--no-color", "--no-show-signature", "--format=%h %s%n%b%x00", f"{base}..{head}"])
    for entry in log.split("\0"):
        lines = entry.strip("\n").split("\n")
        if lines == [""]:
            continue
        out.append(lines[0])
        out.extend(f"  {l}" if l else "" for l in lines[1:])
    return out


def extract(repo, rng):
    """Extract and verify every hunk of a saved range, and write nothing."""
    base, head = resolve(repo, rng)
    hunks = collect(repo, base, head, rng["pathspec"])
    verify_against_numstat(repo, base, head, rng["pathspec"], hunks)
    return base, head, hunks, context_for(repo, base, head, hunks)


def write_hunks_txt(path, repo, base, head, hunks, context):
    commits = commits_text(repo, base, head)
    out = [f"# commits: {sum(1 for l in commits if l and not l.startswith(' '))}"]
    out.extend(commits)
    out.append(f"# hunks: {len(hunks)} (lines indented by two spaces are surrounding context)")
    for h in hunks:
        # Keep each header on one line even when the path contains a newline (IDs use the real path).
        p = h["path"].replace("\n", "\\n").replace("\r", "\\r")
        out.append(f"### {h['id']} {p} {h['header']}{' ' + h['func'] if h['func'] else ''}")
        before, after = context(h, CONTEXT)
        out.extend(f"  {l}" for l in before)
        out.extend(h["lines"])
        out.extend(f"  {l}" for l in after)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def warn_if_dirty(repo, head):
    if git(repo, ["rev-parse", "HEAD"]).strip() == head and git(repo, ["status", "--porcelain"]).strip():
        print("note: the working tree has uncommitted changes; they are not included")


def cmd_hunks(repo, opts):
    # Store the head as a branch name when there is one, so `render` after new commits
    # on the branch reviews the new head.
    head_rev = current_branch(repo) if opts["head"] in (None, "HEAD") else opts["head"]
    base_rev = opts["base"] or "origin/HEAD"
    if opts["base"] is None and git_try(repo, ["rev-parse", "--verify", "-q", "origin/HEAD"]) is None:
        # Guessing a default branch could review the wrong range, so stop instead.
        fail("origin/HEAD is not set. Pass --base <rev> (or set it with: git remote set-head origin --auto)")
    rng = {"base": base_rev, "head": head_rev, "pathspec": opts["pathspec"]}
    base, head, hunks, context = extract(repo, rng)
    warn_if_dirty(repo, head)

    name = dir_name(head_rev)
    d = work_dir(repo, name, create=True)
    (d / "range.json").write_text(json.dumps(rng, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_hunks_txt(d / "hunks.txt", repo, base, head, hunks, context)
    print(f"name: {name}")
    print(f"range: {base_rev}...{head_rev}" + (f" -- {' '.join(rng['pathspec'])}" if rng["pathspec"] else ""))
    print(f"hunks: {len(hunks)}")
    print(f"read: {d / 'hunks.txt'}")
    print(f"write: {d / 'checklist.json'}")


def cmd_render(repo, opts):
    name = dir_name(opts["name"] or current_branch(repo))
    d = work_dir(repo, name, create=False)
    try:
        rng = json.loads((d / "range.json").read_text(encoding="utf-8"))
    except OSError:
        fail(f"no range for {name}; run `tenken.py hunks` first")
    except ValueError as e:
        fail(f"cannot read range.json; run `tenken.py hunks` again: {e}")
    base, head, hunks, context = extract(repo, rng)
    warn_if_dirty(repo, head)
    # Rewrite hunks.txt for the current head, so redoing the checklist after fixes reads new IDs.
    write_hunks_txt(d / "hunks.txt", repo, base, head, hunks, context)

    try:
        # NaN and Infinity are not JSON. Accepting them would break the page's JavaScript.
        doc = json.loads((d / "checklist.json").read_text(encoding="utf-8"), parse_constant=reject_constant)
    except (OSError, ValueError) as e:
        fail(f"cannot read checklist.json: {e}")
    known = {h["id"] for h in hunks}
    errors, missing = check_checklist(doc, known)
    if errors:
        fail("checklist.json has problems:\n" + "\n".join(f"  {e}" for e in errors))
    # Drop IDs that are not in the diff; for a hunk removed by a fix, that is correct.
    # Pass only the fields the page uses; anything else would just vary the output.
    checklist = [
        {"id": c["id"], "short": c["short"], "check": c["check"], "hunks": [i for i in c["hunks"] if i in known]}
        for c in doc["checklist"]
    ]

    assigned = {i for c in checklist for i in c["hunks"]}
    unassigned = [h for h in hunks if h["id"] not in assigned]

    data = {
        "checklist": checklist,
        "hunks": [{"id": h["id"], "path": h["path"], "rows": rows_of(h, *context(h, CONTEXT))} for h in hunks],
    }
    template = (Path(__file__).resolve().parent.parent / "assets" / "template.html").read_text(encoding="utf-8")
    # The JSON goes inside a <script> element; escape < so a "</script>" in the diff cannot close it.
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    # A lone surrogate (such as \ud800 in checklist.json) cannot be written as UTF-8; keep it escaped.
    payload = re.sub("[\ud800-\udfff]", lambda m: f"\\u{ord(m.group()):04x}", payload)
    if template.count("/*__DATA__*/null") != 1:
        fail("template.html must contain exactly one data placeholder (/*__DATA__*/null)")
    # Encode before writing, so a failure cannot leave a half-written file behind.
    html = template.replace("/*__DATA__*/null", payload).encode("utf-8")
    out = d / "tenken.html"
    out.write_bytes(html)

    pairs = sum(len(c["hunks"]) for c in checklist)
    print(f"hunks: {len(hunks)}")
    print(f"checks: {len(doc['checklist'])}")
    print(f"coverage total (checks × evidence hunks + not in checklist): {pairs + len(unassigned)}")
    print(f"not in checklist: {len(unassigned)}")
    for h in unassigned:
        print(f"  {h['id']} {h['path']} {h['header']}")
    print(f"hunk IDs not in the diff (removed by a fix, or mistyped): {len(missing)}")
    for m in missing:
        print(f"  {m}")
    print(f"wrote: {out}")
    # webbrowser works on macOS, Windows and Linux; set BROWSER=true to skip opening.
    webbrowser.open(out.as_uri())


def main():
    # Always write UTF-8. Under some locales, printing characters from the diff would fail.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    opts = parse_args(sys.argv[1:])
    # Run git at the top level, so pathspecs mean the same from any subdirectory and
    # the range saved by `hunks` means the same to `render`.
    repo = git(os.getcwd(), ["rev-parse", "--show-toplevel"]).strip()
    if opts["command"] == "hunks":
        cmd_hunks(repo, opts)
    else:
        cmd_render(repo, opts)


if __name__ == "__main__":
    main()
