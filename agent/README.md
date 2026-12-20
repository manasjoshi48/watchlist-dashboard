# Market Analyst agent

Writes a short, neutral note per company in `docs/data/companies.json` and saves
them to `docs/data/analysis.json`. Code computes every number (latest close,
6-month and 1-year change, latest-quarter revenue and its year-over-year change,
days to earnings); the model only writes the words, and any number in its reply
that isn't in the supplied facts gets the note rejected.

## Setup

```sh
python3 -m venv agent/.venv
agent/.venv/bin/pip install -r agent/requirements.txt
cp agent/.env.example agent/.env   # then put your key in agent/.env
```

`agent/.env` and `agent/.venv/` are gitignored. Never commit the key.

## Modes

- `agent/.venv/bin/python agent/analyst.py --dry-run` (default when no flag is given):
  loads the key (only checks it's present), fetches price history from the Worker,
  computes the facts and prints them with the exact prompt for each company and a
  rough input-token estimate. No API call, no file written.
- `agent/.venv/bin/python agent/analyst.py --run`: does the above, then makes one
  `claude-sonnet-5-5` call per company (max 400 output tokens), checks the reply's
  JSON and numbers (one retry each), writes `docs/data/analysis.json` atomically and
  prints token usage per company and in total. Companies that fail are left out.

## Scheduled runs (GitHub Actions)

`.github/workflows/analyst.yml` runs `python agent/analyst.py --run` on weekdays at
22:30 UTC (after the US close), and also when started by hand from the Actions tab
(`workflow_dispatch`). It never runs on pushes or pull requests.

- **Key:** there is no `agent/.env` in CI, so the script reads `ANTHROPIC_API_KEY`
  from the environment. The value comes from the repository secret of the same name.
  If neither the file nor the variable is set, the script stops with the usual
  missing-key error. The key is never printed, and the workflow doesn't use `--debug`.
- **Exit status:** `--run` exits with status 1 when no company produced an accepted note.
  It also exits 1 when *some* companies failed, or when no company could be prepared
  (for example, the Worker was unreachable). A non-zero exit marks the workflow run as failed.
- **Commit:** only when the run succeeded *and* `docs/data/analysis.json` changed.
  The commit is made as `github-actions[bot]` with the message
  "Update analyst notes (automated)". A failed run, partial failures included, commits nothing.
