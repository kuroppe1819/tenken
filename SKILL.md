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

- Turn the user's viewpoints into checks first.
- `check`: one yes/no question answerable from the diff, using its identifiers. No reasons or generic items. End with "(guess)" if inferred.
- `short`: 30 characters at most.
- One sentence per question; split otherwise. Group hunks one question can judge.
- 5 to 10 checks: definitions, then bulk changes, then judgment calls.
- Read each hunk and list it under every check it supports. No catch-all check.
- Tests, stories and mocks get file-specific questions too.

## 3. Render

```sh
python3 "${CLAUDE_SKILL_DIR}/scripts/tenken.py" render [<name>]
```

Pass the `name` from step 1 if it is not the current branch. This opens the page.

## 4. Hand over

Report the checks, what the hunks in no check seem to be, and any part of a hunk no check covers.

## 5. Changes

Never reword a question you are not changing: ticks are keyed by its text.

- New viewpoints: edit checklist.json and rerun step 3.
- After fix commits: rerun step 3. Redo step 2 if many hunks are in no check or the checks no longer fit.
