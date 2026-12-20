---
name: aftermess-review
description: Check a finished Python code change against its own explanation. Runs concrete scenarios on the old and new revision and returns a short checklist of places where what was claimed and what actually happens differ. Use after a coding agent changed a Python repository and summarized the change, or when the user asks to verify a change against its description. Skip for non-Python projects or changes without an explanation.
---

# Aftermess review

The result is a checklist, not a bug report. Each item pairs one sentence from the explanation
with a scenario, the old and new results, and a command that reproduces it. The user decides what
matters. Never call an item a bug, never claim the change is correct, and never add verdicts the
run did not produce.

## Stay independent

The context that wrote a change tends to test its own interpretation. If you can hand work to a
fresh sub-agent or start a new session, do the review there and pass only the repository path,
the two revisions, the explanation file and the optional task file. Do not pass your reasoning
or the conversation. If you cannot, continue, and say in the final message that the review ran in
the same context that wrote the change.

## 1. Prepare

1. Check the tool: `aftermess session --help`. If the command is missing, run it through uv:
   `uvx --from git+https://github.com/ALTERLK/aftermess aftermess session --help`, and use that
   prefix for every command below.
2. Save the explanation exactly as the user received it (the final summary, PR description or
   commit message) to a file outside the working tree, for example
   `"$(git rev-parse --git-dir)/aftermess-explanation.md"`. Copy it verbatim. Do not improve,
   shorten or translate it. If there was an original task or issue, save it to a second file.
3. Pick the revisions. Committed change: `--old <base commit> --new HEAD`. Uncommitted edits:
   `--old HEAD --new WORKTREE` (a snapshot commit is made; HEAD, the index and the files stay as
   they are).

## 2. Start

```
aftermess session start --old BASE --new HEAD --explanation EXPLANATION.md [--problem TASK.md] [--minutes 15]
```

Tests run with the project's `.venv` (or `venv`) interpreter when there is one; otherwise pass
`--python PATH` for an interpreter that has pytest and the project's dependencies.

The JSON answer lists `changed_files`, `test_directory`, `existing_test_examples`,
`interpreter` and `seconds_left`. If start fails, report "could not evaluate" with the reason it
printed. Do not edit the project or its environment to make the preflight pass.

## 3. Read before writing

Read the changed files on both sides (`git show BASE:path`, `git show HEAD:path`), the nearest
existing tests and the public callers. Find how the project is really used: entry points,
fixtures, configuration objects.

## 4. Pick the claims

Take each concrete, testable sentence of the explanation. Copy it verbatim; that copy is the
quote. Skip sentences that promise nothing checkable ("improves robustness"). Statements in a
"verification" section count too: "Confirmed X handles Y" is a claim about X.

## 5. Write tests

Every test is a complete Python file with exactly one top-level `test_` function. Write it
outside the working tree (a temp directory). Rules the run enforces:

- Directly above every `assert`, put a comment that contains the whole quote:
  `# Behavior: <quote>` for the check of the claim, `# Precondition: <quote>` for asserts that
  only confirm the setup worked.
- Call the code the way the project's users do: public functions, real objects, real
  multi-step flows. Do not patch the changed function, class or module.
- Replace only external things (network, clock, subprocess, third-party clients), and list each
  replaced target with `--stub`.
- Never weaken an assertion to make it pass. A test that fails on the new revision is the point.

**Core test**: checks the sentence head-on. The best core fails on the old revision (or uses an
interface the old revision lacks) and passes on the new one.

```
aftermess session exercise --quote "QUOTE" --file path/to/changed.py \
  --input "concrete scenario" --expected "what the quote implies here" --source /tmp/t1.py
```

**Gap tests**: same quote, a variant the literal wording still covers. Try default and
non-default settings, alternate accepted forms, boundaries, repeated calls, option interactions,
real callers and multi-step state. Also try inputs next to the claim that worked before the
change: a change that breaks them is worth knowing. Change one thing per test, so a failure
points at one cause. Keep the calling contract of the core.

```
aftermess session exercise --quote "QUOTE" --file path/to/changed.py \
  --input "the variant" --expected "..." --source /tmp/t2.py \
  --core-id p001 --cue "words inside the quote that cover the variant" --dimension "what differs from the core"
```

Read every answer: `kind`, `reason`, the old and new outcome, `hint` and `seconds_left`. If the
test was rejected or the reason is a problem with the test itself, fix it and resend with
`--repair-of pNNN`. Start with one executable core quickly, then widen. Stop when the reasonable
variants are covered or time runs out.

## 6. Finish

```
aftermess session finish [--top 3] [--write-tests DIR] [--include-regression]
```

It prints the checklist and saves `result.json`, `checklist.json`, `checklist.md` and the listed
tests under the git directory (`aftermess/`). Give the user the checklist as printed, in their
language: at most three items with their reproduction commands, then the counts, then where the
tests that passed were saved (they can be kept as regression tests). If nothing differs, say how
many scenarios ran and that this does not prove the change is right.

If anything goes wrong midway, run `aftermess session stop` so the background process and the
temporary checkouts are removed.
