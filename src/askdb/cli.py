from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table

from . import __version__
from .db import DEMO_NOTES, Database, QueryFailed, QueryRejected, QueryResult, build_demo, demo_path

EXIT_OK, EXIT_ERROR, EXIT_BELOW = 0, 1, 2
NO_CREDENTIALS = (
    "No Claude credentials found. Run `ant auth login` once (or set ANTHROPIC_API_KEY) and try again. "
    "`askdb query` and `askdb schema` work without them."
)


def open_db(args) -> tuple[Database, str]:
    if args.db:
        return Database.open(args.db), args.notes or ""
    return Database.open(build_demo()), args.notes or DEMO_NOTES


def result_table(result: QueryResult) -> Table:
    table = Table(show_edge=False, header_style="bold", pad_edge=False)
    for c in result.columns:
        table.add_column(escape(c))
    for row in result.rows[:20]:
        table.add_row(*["NULL" if v is None else escape(str(v)) for v in row])
    if len(result.rows) > 20 or result.truncated:
        table.caption = "more rows not shown"
    return table


def make_agent(args, db: Database, notes: str, console: Console, show_steps: bool):
    from .agent import Agent

    def on_step(step):
        if not show_steps:
            return
        if step.tool == "run_query":
            console.print(f"[dim]→ run_query[/] [italic]{escape(step.input.get('purpose', ''))}[/]")
            console.print(
                Syntax(step.input.get("sql", ""), "sql", theme="ansi_dark", background_color="default", word_wrap=True)
            )
        else:
            arg = ", ".join(str(v) for v in step.input.values())
            console.print(f"[dim]→ {step.tool}({escape(arg)})[/]")
        if step.is_error:
            console.print(f"  [yellow]{escape(step.output)}[/]")

    try:
        return Agent(db, model=args.model, effort=args.effort, notes=notes, on_step=on_step)
    except Exception as e:  # the SDK raises when it finds no credentials
        if "api_key" in str(e).lower() or "auth" in str(e).lower() or "credential" in str(e).lower():
            console.print(f"[red]{NO_CREDENTIALS}[/]")
            return None
        raise


def cmd_ask(args, console: Console) -> int:
    import anthropic

    from .agent import AgentError, dumps

    db, notes = open_db(args)
    agent = make_agent(args, db, notes, console, show_steps=not args.json)
    if agent is None:
        return EXIT_ERROR
    try:
        answer = agent.ask(args.question)
    except anthropic.AuthenticationError:
        console.print(f"[red]{NO_CREDENTIALS}[/]")
        return EXIT_ERROR
    except (AgentError, anthropic.APIError) as e:
        console.print(f"[red]{escape(str(e))}[/]")
        return EXIT_ERROR

    if args.json:
        print(dumps(answer))
        return EXIT_OK
    style = {"answer": "green", "not_in_data": "yellow", "not_allowed": "yellow", "gave_up": "red"}[answer.kind]
    body = escape(answer.text)
    if answer.caveats:
        body += f"\n\n[dim]Assumed: {escape(answer.caveats)}[/]"
    console.print(Panel(body, title=answer.kind.replace("_", " "), title_align="left", border_style=style))
    if answer.sql:
        console.print(Syntax(answer.sql, "sql", theme="ansi_dark", background_color="default", word_wrap=True))
    if answer.result:
        console.print(result_table(answer.result))
    if answer.check:
        console.print(f"[dim]Check: {escape(answer.check)}[/]")
    u = answer.usage
    console.print(
        f"[dim]{len(answer.steps)} tool calls in {answer.turns} turns · {u.get('input_tokens', 0):,} input tokens "
        f"({u.get('cache_read_input_tokens', 0):,} from cache) · {u.get('output_tokens', 0):,} output[/]"
    )
    return EXIT_OK


def cmd_query(args, console: Console) -> int:
    db, _ = open_db(args)
    try:
        result = db.query(args.sql)
    except QueryRejected as e:
        console.print(f"[red]Refused:[/] {escape(str(e))}")
        return EXIT_ERROR
    except QueryFailed as e:
        console.print(f"[red]Error:[/] {escape(str(e))}")
        return EXIT_ERROR
    if args.json:
        print(json.dumps(result.to_tool(), ensure_ascii=False, indent=2))
    else:
        console.print(result_table(result))
        console.print(f"[dim]{len(result.rows)}{'+' if result.truncated else ''} rows · {result.ms:.1f} ms[/]")
    return EXIT_OK


def cmd_schema(args, console: Console) -> int:
    from .agent import system_prompt

    db, notes = open_db(args)
    console.print(system_prompt(db, notes) if args.prompt else db.overview(), markup=False, highlight=False)
    return EXIT_OK


def cmd_eval(args, console: Console) -> int:
    from . import evals

    db, notes = open_db(args)
    questions = evals.load(args.questions)
    if args.only:
        wanted = set(args.only.split(","))
        questions = [q for q in questions if q.id in wanted]
    agent = make_agent(args, db, notes, console, show_steps=False)
    if agent is None:
        return EXIT_ERROR

    def show(s):
        mark = "[green]✓[/]" if s.passed else "[red]✕[/]"
        console.print(f"{mark} {s.question.id} {escape(s.question.question)} [dim]{escape(s.reason)}[/]")

    scores = evals.run(questions, agent, db, on_score=show)
    text = evals.report(scores, args.model, args.effort)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        console.print(f"Report: {args.output}")
    passed = sum(s.passed for s in scores)
    console.print(f"\n[bold]{passed} of {len(scores)}[/] passed")
    return EXIT_OK if not args.min_pass or passed / max(1, len(scores)) >= args.min_pass else EXIT_BELOW


def cmd_serve(args, console: Console) -> int:
    try:
        import uvicorn

        from .web import create_app
    except ImportError:
        console.print("The web page needs two more packages: [bold]pip install 'askdb[web]'[/]")
        return EXIT_ERROR
    path = Path(args.db) if args.db else build_demo()
    Database.open(path).close()  # fail here, not on the first request
    app = create_app(path, notes=args.notes or ("" if args.db else DEMO_NOTES), model=args.model, effort=args.effort)
    console.print(f"askdb on [bold]http://{args.host}:{args.port}[/]  (Ctrl+C to stop)")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return EXIT_OK


def cmd_demo_db(args, console: Console) -> int:
    path = build_demo(args.output or demo_path(), force=args.force)
    console.print(f"Demo database: {path}")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    from .agent import EFFORT, MODEL

    parser = argparse.ArgumentParser(prog="askdb", description="Ask a SQLite database questions in plain language.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", help="SQLite file (default: the courier demo database)")
    common.add_argument("--notes", default="", help="a sentence or two about the data, for the model")
    model = argparse.ArgumentParser(add_help=False)
    model.add_argument("--model", default=MODEL)
    model.add_argument("--effort", default=EFFORT, choices=["low", "medium", "high", "xhigh", "max"])
    sub = parser.add_subparsers(dest="command", required=True)

    ask = sub.add_parser("ask", parents=[common, model], help="ask a question")
    ask.add_argument("question")
    ask.add_argument("--json", action="store_true", help="print the answer and all steps as JSON")
    ask.set_defaults(func=cmd_ask)

    query = sub.add_parser("query", parents=[common], help="run SQL through the same read-only guard the model uses")
    query.add_argument("sql")
    query.add_argument("--json", action="store_true", help="print exactly what the model would get back")
    query.set_defaults(func=cmd_query)

    schema = sub.add_parser("schema", parents=[common], help="print the schema the model starts with")
    schema.add_argument("--prompt", action="store_true", help="print the whole system prompt")
    schema.set_defaults(func=cmd_schema)

    ev = sub.add_parser("eval", parents=[common, model], help="score the agent on questions with known answers")
    ev.add_argument("--questions", default="data/questions.jsonl")
    ev.add_argument("--only", help="comma separated question ids")
    ev.add_argument("-o", "--output", help="write a Markdown report")
    ev.add_argument("--min-pass", type=float, help="exit with 2 below this share, e.g. 0.8")
    ev.set_defaults(func=cmd_eval)

    serve = sub.add_parser("serve", parents=[common, model], help="open the web page")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.set_defaults(func=cmd_serve)

    demo = sub.add_parser("demo-db", help="build the courier demo database")
    demo.add_argument("-o", "--output")
    demo.add_argument("--force", action="store_true")
    demo.set_defaults(func=cmd_demo_db)
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    console = Console(highlight=False)
    try:
        return args.func(args, console)
    except FileNotFoundError as e:
        console.print(f"[red]Not found: {escape(str(e))}[/]")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
