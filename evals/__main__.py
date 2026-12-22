"""
Command line for the eval harness.

    python -m evals list
    python -m evals run [--mode scripted|live] [--task ID ...] [--json out.json] [--judge-model M] [-v]
                        [--repeat N] [--price-in USD --price-out USD]
    python -m evals compare before.json after.json
    python -m evals serve [--host 127.0.0.1] [--port 8421]

`run` exits 1 if any task fails or errors, so it can gate CI, and 2 if it
could not run (bad API key, unknown model or task).
"""

from __future__ import annotations

import argparse
import json
import sys

from evals.checks import LiveAccessError
from evals.runner import cost_usd, live_available, live_key_name, pass_rates, run_suite, summarize
from evals.tasks import SUITE

GREEN, RED, DIM, RESET = "\033[32m", "\033[31m", "\033[2m", "\033[0m"


def _cmd_list(_args) -> int:
    for t in SUITE:
        kind = "scripted+live" if t.scripted else "live only"
        print(f"{t.id:36} {t.category:13} {kind:14} {t.name}")
    return 0


def _cmd_run(args) -> int:
    known = {t.id for t in SUITE}
    unknown = sorted(set(args.task or []) - known)
    if unknown:
        print(f"unknown task id(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    if args.mode == "live" and not live_available():
        print(f"live mode needs {live_key_name()} (set it in the environment or ~/.deimos/.env)", file=sys.stderr)
        return 2
    if args.repeat < 1:
        print("--repeat must be at least 1", file=sys.stderr)
        return 2
    if (args.price_in is None) != (args.price_out is None):
        print("give both --price-in and --price-out", file=sys.stderr)
        return 2
    for stream in (sys.stdout, sys.stderr):  # model output may not fit a Windows console's encoding
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    results = []

    def finish_summary() -> dict:
        summary = summarize(results)
        if args.price_in is not None:
            summary["cost_usd"] = cost_usd(summary, args.price_in, args.price_out)
        return summary

    def show(r):
        results.append(r)
        if args.json:  # after every task, so an interrupted run keeps what it paid for
            with open(args.json, "w", encoding="utf-8") as f:
                json.dump({"mode": args.mode, "model": args.model, "summary": finish_summary(), "results": results},
                          f, indent=2)
        colour = {"passed": GREEN, "failed": RED, "error": RED}.get(r["status"], DIM)
        m = r["metrics"]
        extra = f"{m.get('llm_calls', 0)} model calls, {m.get('tool_calls', 0)} tools, " \
                f"{m.get('input_tokens', 0) + m.get('output_tokens', 0)} tokens, {m.get('duration_s', 0)}s" \
            if r["status"] != "skipped" else (r["error"] or "")
        print(f"{colour}{r['status']:8}{RESET} {r['task_id']:36} {DIM}{extra}{RESET}")
        if r["status"] in ("failed", "error") or args.verbose:
            if r["error"] and r["status"] != "skipped":
                print(f"         error: {r['error']}")
            for c in r["checks"]:
                if not c["passed"]:
                    print(f"         {RED}x{RESET} {c['name']}")
                    for line in c["detail"].splitlines()[:6]:
                        print(f"             {line}")

    stopped = None
    try:
        run_suite(args.task or None, mode=args.mode, model=args.model, on_result=show,
                  judge_model=args.judge_model, repeat=args.repeat)
    except LiveAccessError as e:
        stopped = str(e)
    except KeyboardInterrupt:
        stopped = "interrupted"
    summary = finish_summary()
    rate = "n/a" if summary["pass_rate"] is None else f"{summary['pass_rate']:.0%}"
    judge = f", judge mean {summary['judge_mean']}/5" if summary.get("judge_mean") is not None else ""
    print(f"\n{summary['passed']}/{summary['ran']} passed ({rate}){judge}, {summary['skipped']} skipped, "
          f"{summary['input_tokens']} input + {summary['output_tokens']} output tokens, {summary['duration_s']}s")
    if "cost_usd" in summary:
        print(f"cost: about ${summary['cost_usd']:.4f} (before cached-input discounts)")
    for cat, c in sorted(summary.get("by_category", {}).items()):
        print(f"  {cat:<12} {c['passed']}/{c['ran']}")
    if args.repeat > 1:
        print("\nPass rate per task:")
        for tid, t in summary["by_task"].items():
            print(f"  {tid:<36} {t['passed']}/{t['ran']}")
    if args.json and results:
        print(f"wrote {args.json}")
    if stopped:
        print(f"stopped early: {stopped}", file=sys.stderr)
        return 2
    return 1 if summary["failed"] or summary["errors"] else 0


def _outcomes(results: list[dict]) -> dict[str, str]:
    """Per task: its status, or passed/ran when it ran several times."""
    rates = pass_rates(results)
    return {r["task_id"]: f"{t['passed']}/{t['ran']}" if (t := rates.get(r["task_id"])) and t["ran"] > 1
            else r["status"] for r in results}


def compare(before: dict, after: dict) -> str:
    """Side-by-side of two saved runs (from `run --json`): overall numbers and per-task changes."""
    sa, sb = before["summary"], after["summary"]

    def fmt(v, pct=False):
        return "n/a" if v is None else (f"{v:.0%}" if pct else str(v))

    rows = [("pass rate", fmt(sa.get("pass_rate"), True), fmt(sb.get("pass_rate"), True)),
            ("passed", f"{sa['passed']}/{sa['ran']}", f"{sb['passed']}/{sb['ran']}"),
            ("judge mean", fmt(sa.get("judge_mean")), fmt(sb.get("judge_mean"))),
            ("tokens", str(sa["input_tokens"] + sa["output_tokens"]), str(sb["input_tokens"] + sb["output_tokens"])),
            ("seconds", str(sa["duration_s"]), str(sb["duration_s"]))]
    lines = [f"{'':<12} {'before':>12} {'after':>12}"] + [f"{n:<12} {a:>12} {b:>12}" for n, a, b in rows]
    old, new = _outcomes(before["results"]), _outcomes(after["results"])
    changes = [(tid, old.get(tid, "-"), status) for tid, status in new.items() if old.get(tid) != status]
    if changes:
        lines.append("\nChanged tasks:")
        lines += [f"  {tid:<36} {a:>8} -> {b}" for tid, a, b in changes]
    return "\n".join(lines)


def _cmd_compare(args) -> int:
    with open(args.before, encoding="utf-8") as f:
        before = json.load(f)
    with open(args.after, encoding="utf-8") as f:
        after = json.load(f)
    print(compare(before, after))
    return 0


def _cmd_serve(args) -> int:
    import uvicorn
    from evals.app import create_app
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="warning")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals", description="Deimos eval harness")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="list tasks").set_defaults(fn=_cmd_list)

    run = sub.add_parser("run", help="run the suite")
    run.add_argument("--mode", choices=("scripted", "live"), default="scripted")
    run.add_argument("--task", action="append", help="task id (repeatable); default is all")
    run.add_argument("--model", help="live mode: override the model")
    run.add_argument("--json", help="write full results (traces included) to this file")
    run.add_argument("-v", "--verbose", action="store_true", help="show check details for passing tasks too")
    run.add_argument("--judge-model", help="live mode: model for llm_judge checks (default: the main model)")
    run.add_argument("--repeat", type=int, default=1, help="run every task this many times and report pass rates")
    run.add_argument("--price-in", type=float, help="USD per million input tokens, to report the cost")
    run.add_argument("--price-out", type=float, help="USD per million output tokens")
    run.set_defaults(fn=_cmd_run)

    cmp_ = sub.add_parser("compare", help="compare two saved runs (from run --json)")
    cmp_.add_argument("before")
    cmp_.add_argument("after")
    cmp_.set_defaults(fn=_cmd_compare)

    serve = sub.add_parser("serve", help="start the dashboard and API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8421)
    serve.set_defaults(fn=_cmd_serve)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
