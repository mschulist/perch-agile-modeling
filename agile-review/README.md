# agile-review

Review the classifier detections that matter most to an occupancy model.
Models come from ACORN: `cs` (classifier scores) and `comb` (scores plus point
counts).

Only `setup` exists so far. It reads your scores, media list and site
covariates, checks them, and builds a project folder.

```bash
uv sync
uv run agile-review setup my_project                       # asks questions
uv run agile-review setup my_project --config config.yaml  # reads a file
uv run agile-review setup my_project --config config.yaml --yes  # never asks
```

## Inputs

Each table can be CSV, TSV or Parquet. Column names can be anything: setup asks
which is which.

| Table | One row per | Columns |
| --- | --- | --- |
| Scores | window or image, per species | file, species, score, and for audio the window start (end is optional) |
| Media | file | file, site, date and time (optional for audio) |
| Sites | site | site, then one column per occupancy covariate |
| Point counts (`comb` only) | visit, per species | site, visit, species, count |

- File names must match between the scores and the media table, and be relative
  to the media folder (or start with its full path).
- Scores must be unbounded (logits). Setup can convert probabilities.
- Include every score. Saving only those above a threshold biases the results.
- Numeric covariates are standardized. Text covariates become 0/1 columns. Sites
  missing a covariate are left out and reported.
- Dates are used as written, with no time zone conversion.

## What gets reviewed

A review unit is one recording, or all images from one site on one day. Its score
is its highest window or image score, and only that window or image is reviewed.

## Project folder

- `config.yaml`: all settings. `review` and `mcmc` can be edited at any time. For
  anything else, run `setup` again.
- `project.db`: SQLite database with the data, and later the labels.

Media and score files are read in place, never copied. Setup won't rebuild a
project that already has labels.

## Development

```bash
uv run pytest
uvx ruff format src tests
uvx ruff check src tests
uvx pyrefly check
```
