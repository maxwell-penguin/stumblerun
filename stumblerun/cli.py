import argparse
import os
import secrets
import sys
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

from .agent import run_agent
from .browser import BrowserSession
from .model import ClaudeModel
from .score import ScoreError, score


def load_env(path=Path(".env")):
    """KEY=value lines only. Real environment variables win."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        value = value.strip().strip("\"'")
        if sep and value and not key.startswith("#"):
            os.environ.setdefault(key.strip(), value)


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def claude():
    return ClaudeModel(os.environ.get("ANTHROPIC_MODEL") or "claude-sonnet-5-6")


def score_command(args, parser):
    def make_model():
        if not os.environ.get("ANTHROPIC_API_KEY"):
            parser.error("set ANTHROPIC_API_KEY in .env")
        return claude()

    try:
        code, text = score(args.key, args.runs, make_model, args.matches)
    except ScoreError as exc:
        print(f"No score: {exc}", file=sys.stderr)
        return 2
    print(text)
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(prog="stumblerun")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="try a goal as a first-time user")
    scoring = commands.add_parser("score", help="score runs against a human answer key")
    scoring.add_argument("--key", required=True, type=Path)
    scoring.add_argument("--runs", required=True, nargs="+", type=Path)
    scoring.add_argument("--matches", type=Path, help="default: matches.json beside the key")
    run.add_argument("--url", required=True)
    run.add_argument("--goal", required=True)
    run.add_argument("--keep-values", action="store_true",
                     help="do not mask typed values in saved text (passwords are always masked)")
    run.add_argument("--max-steps", type=positive, default=20)
    args = parser.parse_args(argv)

    load_env()
    if args.command == "score":
        return score_command(args, parser)
    if not args.url.startswith(("http://", "https://")):
        parser.error("--url must start with http:// or https://")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        parser.error("set ANTHROPIC_API_KEY in .env")
    model = claude()

    run_dir = Path("runs") / f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    run_dir.mkdir(parents=True)
    try:
        with sync_playwright() as playwright:
            chromium = playwright.chromium.launch()
            with BrowserSession(chromium, args.url, run_dir) as browser:
                result = run_agent(browser, model, run_dir, args.goal, args.url, args.max_steps,
                                    keep_values=args.keep_values)
            chromium.close()
    except Exception as exc:
        print(f"Run failed: {str(exc).split(chr(10) + 'Call log:')[0]}", file=sys.stderr)
        return 2
    print(f"Result: {result}\nReport: {run_dir / 'report.md'}")
    return 0 if result == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
