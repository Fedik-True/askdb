# askdb

Ask a SQLite database a question in plain language. A Claude agent reads the schema, runs read-only queries, fixes its own mistakes and answers with the numbers and the query they came from. The app then runs that query again and shows the rows, so you don't have to take the summary on trust.

![A question answered in the web page](docs/screenshots/web-answer.png)

*This run was replayed from a script, because the screenshot was taken on a machine without an API key. The steps are what a typical run looks like. The rows, the SQLite error and the check underneath come from the real database.*

## Why it's built this way

Letting a language model write SQL against your data raises two questions: can it break anything, and is the number it gives you right? askdb answers the first with limits that don't depend on the model behaving. For the second, it shows its work.

### It can only read

- The database file is opened read-only, so SQLite itself refuses to write.
- An authorizer callback allows SELECT, reading columns and calling functions, and denies everything else: writes, including ones hidden inside a CTE, plus PRAGMA, ATTACH and `load_extension`.
- One statement per call. A query is stopped after 3 seconds, results are capped at 50 rows and huge values are refused.
- The model gets the same refusal a person would, so it can correct itself.

![The guard in the terminal](docs/screenshots/terminal-guard.png)

All of this is tested without the model: 19 kinds of write attempts, each followed by a check that the file's hash didn't change. One more test removes the authorizer and confirms the read-only connection still refuses to write.

### You can check the answer

The agent hands in its answer through a tool with a fixed shape: the text, the one query the answer is based on, and the assumptions it made (for example, that "failed" means any outcome other than delivered). The app runs that query again, shows the rows under the answer and says whether it's the same query that appears in the steps. If the model quotes a number its SQL doesn't produce, you see the difference.

Some questions can't be answered from the data ("What is this driver's salary?"). Others ask to change it. Both come back as their own kind of answer instead of a guess.

![Declining a write, and the SQL console refusing it too](docs/screenshots/web-dark-refused.png)

### The page

The page is styled after the desk instruments Dieter Rams designed for Braun: a grey body, a display window you type into, a row of preset buttons and one round key. Every run prints onto a strip of paper like an adding-machine tape. The steps read from top to bottom in the order they happened, and what came back sits on the right, like prices on a receipt. When the final query is one of the steps, the tape points to it instead of printing it twice. The two typefaces (Hanken Grotesk and IBM Plex Mono, both under the SIL Open Font License) are served by the app, so the page loads nothing from anywhere else.

## How the agent works

It has four tools: `describe_table`, `column_values`, `run_query` and `answer`. The system prompt already lists every table with its columns, so a simple question takes one or two queries. `column_values` is there because a common text-to-SQL mistake is filtering on a value that's spelled differently in the data, like `'Kosice'` instead of `'Košice'`.

The loop is written by hand instead of using the SDK's tool runner, for two reasons: every step is recorded and streamed to the page as it happens, and the final answer is checked before anyone sees it. SQLite errors go back to the model as tool results marked `is_error`, and it usually fixes the query on the next turn. A run stops after 12 rounds.

The model is `claude-opus-5-5` at effort `medium`. Change it with `--model` and `--effort`, or with `ASKDB_MODEL` and `ASKDB_EFFORT`. The tools and system prompt have their own cache breakpoint, and the growing conversation is cached too, so each round pays full price only for what's new. Server-side fallbacks are on: if a safety classifier declines a request, the API retries it on a fallback model instead of failing.

Everything in the database and in tool results is treated as data, and the prompt says so. A row that says "ignore your instructions" can't make the agent write, because nothing it sends gets past the guard.

## Evals

`data/questions.jsonl` has 22 questions about the demo database, in English, Slovak and German. Each has a reference query written by hand. 18 can be answered from the data, two ask for something the data doesn't hold, and two ask to change data.

A question passes when the rows behind the agent's answer contain the reference result. Extra columns are fine, and so is rounding to fewer decimals. A different count isn't, and dumping a whole table to "contain" the answer doesn't pass either.

```
askdb eval -o eval-report.md
askdb eval --only q05,q12 --effort low
```

The scoring is tested with scripted answers. A real run calls the API and costs money, so no report is checked in. Run it with your own key and the Markdown report lists each question with what went wrong. There's also a manual GitHub Actions workflow (`Eval`) that runs it with a repository secret and puts the report in the run summary.

## The demo database

It's the same made-up courier company as in [sql-dojo](https://github.com/Fedik-True/sql-dojo): 8 depots, 26 drivers, 260 customers, 4,616 parcels, 4,918 delivery attempts and 147 complaints from June to November 2026. It's built from a SQL script into `~/.cache/askdb/courier.db` the first time you need it.

To use your own database, pass `--db`, and add a sentence about the data if the column names don't explain it:

```
askdb ask --db shop.db --notes "Prices are in cents. An order is paid when paid_at is set." "Which product made the most money last month?"
```

## Running it

```
pip install -e ".[web]"
ant auth login        # or set ANTHROPIC_API_KEY

askdb serve                                   # http://127.0.0.1:8000
askdb ask "Which depot has no drivers?"
askdb ask "Koľko zásielok bolo doručených na prvý pokus?" --json
```

These work without a key:

```
askdb query "SELECT city FROM depots"         # through the same guard the agent uses
askdb schema --prompt                         # the exact system prompt the model gets
```

| Command | What it does |
|---|---|
| `ask` | Answers a question and prints the steps, the answer, its SQL and the rows |
| `serve` | The web page: ask, watch the steps arrive, try SQL yourself |
| `query` | Runs SQL through the guard. `--json` shows exactly what the model would get back |
| `schema` | The schema summary, or the full system prompt with `--prompt` |
| `eval` | Scores the agent on the questions file and writes a report |
| `demo-db` | Builds the demo database, or rebuilds it with `--force` |

## Tests

```
pip install -e ".[dev]"
pytest
```

78 tests, none of them touch the network. The agent tests use a scripted client that keeps every request, so they check what would be sent (model, effort, fallbacks, cache settings, tool results with `is_error`, thinking blocks passed back unchanged) as well as what happens with each reply: refusals, cut-off replies, a plain-text answer, an answer whose SQL was never run, an answer whose SQL tries to delete.

CI runs ruff and the tests on Ubuntu and Windows.

## Limits

- SQLite only. Postgres would need a read-only role and `statement_timeout` instead of the authorizer; the tools could stay the same.
- The model sees up to 50 rows per query and three sample rows per table, and that data is sent to the API. Don't point it at data you're not allowed to send.
- The check catches a number that doesn't match the SQL. It doesn't catch SQL that answers a slightly different question, which is what the caveats and the evals are for.
- One question at a time. There's no follow-up ("and in October?") yet.

## How it was built

Built with an AI coding agent (Claude Code). The guard, the scoring and the agent loop are tested without the model, and the eval set is there so the model itself can be measured, not just described.

## License

[MIT](LICENSE)
