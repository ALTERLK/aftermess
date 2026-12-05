# Aftermess

An early experiment in helping developers review AI-generated Python changes with
executable examples. The repository currently contains the development setup only.

## Local development

Run these commands from the repository root with Python 3.12 and uv.

```sh
uv sync --locked
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest -q
```

The virtual environment lives in `.venv/`. The installation test checks that
Python imports the local package. No model credentials or GPU are needed.

Keep private transcripts, local review data and experiment outputs in `.local/`.
Keep keys in the environment or an ignored `.env` file.
