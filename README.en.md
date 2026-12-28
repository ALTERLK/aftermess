# Aftermess

[中文](README.md)

Aftermess checks whether a Python bug fix is complete. Give it a written explanation of the change and two Git commits. It picks out what the explanation says was fixed, varies the input slightly and runs each variant against both revisions. If the new revision still fails, it prints a card with both outputs and a command that reproduces them.

It does not work well yet. On four sets of projects that played no part in development, it found no confirmed problem. The last set scored 0 out of 4 against a target of 40% that was set beforehand, and the experiment stopped there. If you get no card, that does not mean the fix is good.

The command-line output and most of the documentation are in Chinese.

## Try the demo

You need Git, uv and Python 3.12 or later. Once the dependencies are installed, the demo runs offline.

```powershell
uv sync --locked
. .\.venv\Scripts\Activate.ps1
python -m aftermess demo
```

```bash
uv sync --locked
source .venv/bin/activate
python -m aftermess demo
```

The demo builds a temporary repository with two commits. The explanation says a duration parser now accepts `auto` in any case. The new revision does parse `auto`, but `AUTO` still raises `ValueError`. The model replies are [written by hand](src/aftermess/demo_replies/). Running both versions, comparing them and choosing the card all happen on your machine.

`python -m aftermess demo --reproduce` rebuilds the same two commits and calls the function directly, without the search or the comparison.

## Results on unseen projects

| Set | Cases | Version and scope | Result |
| --- | ---: | --- | --- |
| 1 | 7 | `45a5d6e`, fixes and side effects | 3 cards, none valid. All three came from the same file-read failure in both revisions. |
| 2 | 15 | `9b5886d`, fixes and side effects | Found 0 of 10. No cards. |
| 3 | 12 | `d708225`, fixes only | Found 0 of 5. No cards. |
| 4 | 12 | `42291dc`, fixes only | Found 0 of 4. The one card was wrong. Leaving out the cases that could not be evaluated, 0 of 2. |

Each score comes from a single run of the version frozen for that set. Problems were confirmed by hand from the raw output of both revisions. In sets 2 to 4, the second number counts the cases with such a problem and the first number those that got at least one valid card.

On the 16 cases used during development, the last run before a freeze found 2 of 4 known problems. Both hits came from older probes that were kept, so this score says nothing about new projects.

## Check a real change

Only use it on repositories you trust. It imports and runs the project's code, and the worktrees keep the two revisions apart but are not a security sandbox. If at least one function can be imported and the request is not cached, the explanation, the relevant source and example calls are sent to the API you configure. The API must support `/chat/completions` with JSON responses.

Set `AFTERMESS_BASE_URL`, `AFTERMESS_MODEL` and `AFTERMESS_API_KEY`, then run:

```sh
python -m aftermess audit path/to/repo HEAD~1 HEAD "The explanation that came with the change"
```

`python -m aftermess audit --help` lists the other options.

## Known limits

- Bugs that depend on real state, process start-up order or external events are usually out of reach of a generated call.
- A call is rejected before it runs when the constructor arguments or the receiver are unknown.
- Changes outside functions can be missed. If only module-level code or start-up configuration changed and there is no function to check, the result is "out of scope" (`超出范围`).
- The project under test needs Python 3.9 or later. Aftermess itself needs 3.12.
- The environment for each project is set up by hand. Missing packages, version conflicts or imports that read files or use the network can stop a check.

## Licence

[MIT](LICENSE)
