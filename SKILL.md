---
name: tenken
description: Lists what to check and lays out every related change for each. Changes that fit no check are shown too.
disable-model-invocation: true
---

# tenken

Run the script with `python3`, or `python` if `python3` is not available.

## 1. List the hunks

```sh
python3 "${CLAUDE_SKILL_DIR}/scripts/tenken.py" hunks [--base <rev>] [--head <rev>] [-- <pathspec>...]
```

Pass a range or a pathspec (from the repository root) only when the user asks.

## 2. Write checklist.json

```json
{"checklist": [{"id": "c1", "short": "Lookups by id", "check": "Is every value changed from name to id passed only to user lookups (selector, Map key)?", "hunks": ["3f9a12c0"]}]}
```

- Use the viewpoints or the intent of the change (a request, an issue, a PR description) the user gave, if any; otherwise write checks from the diff and the commit messages.
- One yes/no question per check, in one sentence; split it otherwise. Group the hunks one question can judge.
- No catch-all check: the script gathers the hunks in no check by itself.
- `short`: as short as you can.

## 3. Render

```sh
python3 "${CLAUDE_SKILL_DIR}/scripts/tenken.py" render [<name>]
```

Pass the `name` from step 1 if it is not the current branch. This opens the page.

## 4. Hand over

Report the checks, what the hunks in no check seem to be, and any part of a hunk no check covers. Ask whether to add or change checks.

## 5. Changes

Never reword a question you are not changing: ticks are keyed by its text.

- New viewpoints: edit checklist.json and rerun step 3.
- After fix commits: rerun step 3. Redo step 2 if many hunks are in no check or the checks no longer fit.
