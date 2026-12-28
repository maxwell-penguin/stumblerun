"""The observe -> decide -> act loop, its stop conditions, and the run logs.

`browser` needs observe(), act(decision), console and network (lists of str).
`model` needs decide(goal, observation, history, timeout) and tokens_in/tokens_out.
"""

import json
import re
import time
from collections import Counter
from pathlib import Path
from urllib.parse import quote, quote_plus

TIMEOUT_SECONDS = 300
MAX_FAILURES = 3


class Refused(Exception):
    """The model declined. Retrying will not help."""


def redact(text, secrets):
    for secret in sorted(secrets, key=len, reverse=True):
        for form in (secret, quote(secret, safe=""), quote_plus(secret)):
            text = text.replace(form, "[REDACTED]")
    return text


def redact_goal(goal):
    # For a run that ends before the password is ever typed. Heuristic.
    return re.sub(
        r"(?i)\b(password|passcode|pwd)(\s*[:=]\s*|\s+is\s+|\s+)(\S+)",
        r"\1\2[REDACTED]",
        goal,
    )


def run_agent(browser, model, run_dir, goal, url, max_steps=20,
              timeout=TIMEOUT_SECONDS, clock=time.monotonic):
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    start = clock()
    steps, history, secrets, failures = [], [], set(), Counter()
    result, detail = "max_steps", f"Reached the limit of {max_steps} steps."

    def flush():
        # Rewritten whole each step, so a password learned late is also
        # removed from earlier lines.
        def write(name, lines):
            (run_dir / name).write_text(
                "".join(redact(line, secrets) + "\n" for line in lines))

        def clean(value):
            return redact(value, secrets) if isinstance(value, str) else value

        (run_dir / "steps.jsonl").write_text("".join(
            json.dumps({k: clean(v) for k, v in s.items()}) + "\n" for s in steps))
        write("console.log", browser.console)
        write("network.log", browser.network)

    try:
        for number in range(1, max_steps + 1):
            remaining = timeout - (clock() - start)
            if remaining <= 0:
                result, detail = "timeout", f"Stopped after {timeout} seconds."
                break
            step_start = clock()
            step = {"step": number, "url": None, "action": None, "reason": "",
                    "confusion": "", "error": "", "duration": 0.0}
            steps.append(step)
            key = None
            try:
                seen = browser.observe()
                step["url"] = seen["url"]
                key = "no_action"
                decision = model.decide(goal, seen, history, remaining)
                action = decision["action"]
                target = next((e["desc"] for e in seen["elements"]
                               if e["id"] == decision.get("element")), "")
                if action == "type" and decision.get("text") and re.search(r"(?i)passw|passcode", target):
                    secrets.add(decision["text"])
                label = action
                if action in ("click", "type"):
                    label += f" {target or decision.get('element')}"
                if action == "type":
                    label += f" text={decision.get('text', '')!r}"
                if action == "scroll":
                    label += f" {decision.get('direction')}"
                step.update(action=label, reason=decision.get("why", ""),
                            confusion=decision.get("confusion", ""))
                key = label
                if action in ("done", "stuck"):
                    result, detail = action, step["reason"]
                    break
                if clock() - start >= timeout:
                    result, detail = "timeout", f"Stopped after {timeout} seconds."
                    break
                browser.act(decision)
            except Refused as exc:
                step["error"] = str(exc)
                result, detail = "error", str(exc)
                break
            except Exception as exc:
                step["error"] = f"{type(exc).__name__}: {exc}".split("\nCall log:")[0]
                if key is None:  # could not even look at the page
                    result, detail = "error", step["error"]
                    break
                failures[key] += 1
                if failures[key] >= MAX_FAILURES:
                    result = "repeated_failure"
                    detail = f"Failed {MAX_FAILURES} times: {key} ({step['error']})"
                    break
            finally:
                step["duration"] = round(clock() - step_start, 2)
                flush()
                print(redact(f"[{number}] {step['action']} {step['error']}".rstrip(), secrets), flush=True)
            history.append({"step": number, "action": step["action"],
                            "error": step["error"]})
    except KeyboardInterrupt:
        result, detail = "interrupted", "Stopped by the user."

    flush()
    struggles = [s for s in steps if s["confusion"] or s["error"]]
    lines = [
        "# Stumblerun report",
        "",
        f"- URL: {url}",
        f"- Goal: {redact_goal(goal)}",
        f"- Result: **{result}**: {detail}",
        f"- Total steps: {len(steps)}",
        f"- Time: {clock() - start:.1f}s",
        f"- Tokens: {model.tokens_in} input, {model.tokens_out} output",
        "",
        "## Where it struggled",
        "",
    ]
    for s in struggles:
        lines.append(f"- Step {s['step']} ({s['url']}): {s['action']}")
        if s["confusion"]:
            lines.append(f"  - Confusing: {s['confusion']}")
        if s["error"]:
            lines.append(f"  - Error: {s['error']}")
    if not struggles:
        lines.append("Nothing reported.")
    (run_dir / "report.md").write_text(redact("\n".join(lines), secrets) + "\n")
    return result
