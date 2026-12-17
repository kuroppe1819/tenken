# 👷 tenken

Shows your code diff for each thing you want to check, with nothing left out.

## Why

An AI can gather the changes for each check, but its output is probabilistic, so you can never be sure it picked up every change related to that check.

tenken takes every committed change from git and links the diffs to each check. Diffs that fit no check are picked up mechanically and shown too, so it guarantees that no change is missed.

## How it works

```mermaid
flowchart TD
  D[(git diff)] --> S1[script: split every change into hunks, each ID'd by a content hash]
  S1 --> AI[AI: write checks, and list the related hunks for each]
  AI --> S2[script: build the page]
  S1 -. all hunks .-> S2
  S2 --> P[hunks per check, plus hunks in no check]
  P --> You[you: read and tick]
```

## Usage

A Claude Code skill. Requires Python 3.9 or later and git.

Note: tested only on macOS so far.

Clone this repository into `~/.claude/skills/tenken`, then run `/tenken` in the repository to review. Only committed changes are reviewed, as in a pull request, so commit your work first.

## Test

```sh
python3 -m unittest discover -s tests
```
