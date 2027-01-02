"""The observe -> decide -> act loop, its stop conditions, and the run logs.

`browser` needs observe(), act(decision), console and network (lists of str).
`model` needs decide(goal, observation, history, timeout), group(notes, result, timeout)
and tokens_in/tokens_out.
"""

import json
import re
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.parse import quote, quote_plus

TIMEOUT_SECONDS = 300
MAX_FAILURES = 3
GROUP_TIMEOUT = 60
LAYOUT_TIMEOUT = 120
MAX_SHOTS = 20  # about 1,400 input tokens each
UNSENT_TITLE = "No request was seen sending this form's data"
UNSENT_NOTE = "This does not show the data was lost: an app may save it in the browser."
SEVERITIES = ("blocker", "major", "minor")


class Refused(Exception):
    """The model declined. Retrying will not help."""


MIN_MASKED = 4  # shorter values would mangle unrelated text


def redact(text, secrets, typed=()):
    """Passwords become [REDACTED]. Other typed values keep only their length."""
    marks = [(v, "[REDACTED]") for v in secrets]
    marks += [(v, f"[typed {len(v)} chars]") for v in typed
              if len(v) >= MIN_MASKED and v not in secrets]
    for value, mark in sorted(marks, key=lambda m: len(m[0]), reverse=True):
        # As typed, URL-encoded, and as it appears inside a JSON string.
        for form in {value, quote(value, safe=""), quote_plus(value), json.dumps(value)[1:-1]}:
            text = re.sub(re.escape(form), lambda _: mark, text, flags=re.IGNORECASE)
    return text


def redact_goal(goal):
    # For a run that ends before the password is ever typed. Heuristic.
    return re.sub(
        r"(?i)\b(password|passcode|pwd)(\s*[:=]\s*|\s+is\s+|\s+)(\S+)",
        r"\1\2[REDACTED]",
        goal,
    )


def check_findings(raw, notes):
    """Trust nothing about the grouping: real step numbers only, and no note lost.

    Returns (findings, warnings). Raises if the shape is unusable.
    """
    by_step = {n["step"]: n for n in notes}
    findings, warnings, covered = [], [], set()

    def add(title, severity, numbers):
        findings.append({"title": title, "severity": severity, "steps": numbers,
                         "url": by_step[numbers[0]]["url"]})
        covered.update(numbers)

    for item in raw:
        title, severity = " ".join(item["title"].split()), item["severity"]
        if not title or severity not in SEVERITIES:
            raise ValueError(f"Bad finding: {item!r}")
        numbers = sorted({n for n in item["steps"] if n in by_step})
        unknown = [n for n in item["steps"] if n not in by_step]
        if unknown:
            warnings.append(f"Removed step numbers with no note {unknown} from: {title}")
        if numbers:
            add(title, severity, numbers)
    for number, note in by_step.items():
        if number not in covered:
            warnings.append(f"Step {number} was left out by the grouping and is listed on its own.")
            add(" ".join(note["confusion"].split()), "minor", [number])
    findings.sort(key=lambda f: (SEVERITIES.index(f["severity"]), f["steps"][0]))
    return findings, warnings


def unsent_findings(unsent):
    """Findings from what the code observed. `unsent` is [(step, url)]."""
    by_url = {}
    for step, url in unsent:
        by_url.setdefault(url, []).append(step)
    return [{"title": UNSENT_TITLE, "severity": "major", "steps": steps, "url": url,
             "source": "code", "note": UNSENT_NOTE} for url, steps in by_url.items()]


def layout_findings(shots, urls, raw):
    """`shots` is [(step, png)]. Real step numbers only; anything else is dropped."""
    shown = {step for step, _ in shots}
    return [{"title": " ".join(item["title"].split()), "severity": item["severity"],
             "steps": [item["step"]], "url": urls[item["step"]], "source": "screenshot",
             "note": "Seen in a screenshot, not in the page text."}
            for item in raw
            if item["step"] in shown and item["severity"] in SEVERITIES and item["title"].strip()]


def run_agent(browser, model, run_dir, goal, url, max_steps=20,
              timeout=TIMEOUT_SECONDS, clock=time.monotonic, keep_values=False):
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    start = clock()
    steps, history, secrets, failures = [], [], set(), Counter()
    unsent, shots, seen_shots = [], [], set()
    typed = set()  # what was typed (not passwords)

    def saved(text):
        # Everything written or printed goes through here. What the model is
        # sent is only ever redacted with `secrets`, as before.
        return redact(text, secrets, () if keep_values else typed)
    result, detail = "max_steps", f"Reached the limit of {max_steps} steps."

    def flush():
        # Rewritten whole each step, so a password learned late is also
        # removed from earlier lines.
        def write(name, lines):
            (run_dir / name).write_text(
                "".join(saved(line) + "\n" for line in lines))

        def clean(value):
            return saved(value) if isinstance(value, str) else value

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
                if history and seen.get("appeared"):  # caused by the previous step's click
                    history[-1]["appeared"] = seen["appeared"]
                step["url"] = seen["url"]
                try:  # a view already shown is not sent again
                    png = browser.screenshot() if hasattr(browser, "screenshot") else None
                    if png and hash(png) not in seen_shots and len(shots) < MAX_SHOTS:
                        seen_shots.add(hash(png))
                        shots.append((number, png))
                        (run_dir / "screenshots").mkdir(exist_ok=True)
                        (run_dir / "screenshots" / f"step-{number}.png").write_bytes(png)
                except Exception:
                    pass  # a missing screenshot must not stop the run
                key = "no_action"
                decision = model.decide(goal, seen, history, remaining)
                action = decision["action"]
                target = next((e["desc"] for e in seen["elements"]
                               if e["id"] == decision.get("element")), "")
                if action == "type" and decision.get("text") and re.search(r"(?i)passw|passcode", target):
                    secrets.add(decision["text"])
                elif action == "type" and decision.get("text") and not target.startswith("select"):
                    typed.add(decision["text"])  # a dropdown choice is page text, not typed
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
                try:
                    browser.act(decision)
                finally:
                    if getattr(browser, "unsent", None):
                        unsent.append((number, browser.unsent))
                        browser.unsent = None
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
                print(saved(f"[{number}] {step['action']} {step['error']}".rstrip()), flush=True)
            history.append({"step": number, "action": step["action"],
                            "error": step["error"]})
    except KeyboardInterrupt:
        result, detail = "interrupted", "Stopped by the user."

    flush()
    elapsed = clock() - start
    notes = [{"step": s["step"], "url": redact(s["url"], secrets),
              "confusion": redact(s["confusion"], secrets)}
             for s in steps if s["confusion"].strip()]
    findings, warnings = None, []
    before = model.tokens_in, model.tokens_out
    if notes and result != "interrupted":
        try:
            outcome = redact(f"{result}: {detail}", secrets)
            findings, warnings = check_findings(
                model.group(notes, outcome, GROUP_TIMEOUT), notes)
            for finding in findings:
                finding["title"] = redact(finding["title"], secrets)
        except (Exception, KeyboardInterrupt) as exc:
            findings, warnings = None, []
            print(saved(f"Grouping failed, writing the ungrouped report: {type(exc).__name__}: {exc}"),
                  file=sys.stderr)

    mid = model.tokens_in, model.tokens_out
    from_shots = []
    if shots and result != "interrupted":
        try:
            urls = {s["step"]: redact(s["url"] or "", secrets) for s in steps}
            from_shots = layout_findings(shots, urls, model.layout(shots, LAYOUT_TIMEOUT))
            for finding in from_shots:
                finding["title"] = redact(finding["title"], secrets)
        except (Exception, KeyboardInterrupt) as exc:
            print(saved(f"Screenshot review failed: {type(exc).__name__}: {exc}"), file=sys.stderr)

    grouped = findings is not None
    from_code = unsent_findings(unsent) + from_shots
    everything = sorted(from_code + (findings or []),
                        key=lambda f: (SEVERITIES.index(f["severity"]), f["steps"][0]))
    if grouped or from_code:
        (run_dir / "findings.json").write_text(saved(json.dumps(everything, indent=2)) + "\n")
    lines = ["# Stumblerun report", ""]
    if grouped or from_code:
        lines += ["## Findings", ""]
        for f in everything:
            numbers = ", ".join(map(str, f["steps"]))
            lines.append(f"- **{f['severity']}**: {f['title']} (steps {numbers}; {f['url']})"
                         + (" [from screenshots]" if f.get("source") == "screenshot" else ""))
            if f.get("note"):
                lines.append(f"  - {f['note']}")
        lines += [f"- Note: {w}" for w in warnings]
        lines += ["", "Raw notes are in steps.jsonl.", "", "## Run", ""]
    lines += [
        f"- URL: {url}",
        f"- Goal: {redact_goal(goal)}",
        f"- Result: **{result}**: {detail}",
        f"- Total steps: {len(steps)}",
        f"- Time: {elapsed:.1f}s",
        f"- Tokens: {model.tokens_in} input, {model.tokens_out} output",
    ]
    for label, a, b in (("grouping", before, mid), ("screenshots", mid, (model.tokens_in, model.tokens_out))):
        if b != a:
            lines.append(f"  - of which {label}: {b[0] - a[0]} input, {b[1] - a[1]} output")
    # Once grouped, confusion notes are covered above; only errors are left to list.
    struggles = [s for s in steps if s["error"] or (s["confusion"] and not grouped)]
    lines += ["", "## Errors" if grouped else "## Where it struggled", ""]
    for s in struggles:
        lines.append(f"- Step {s['step']} ({s['url']}): {s['action']}")
        if s["confusion"] and not grouped:
            lines.append(f"  - Confusing: {s['confusion']}")
        if s["error"]:
            lines.append(f"  - Error: {s['error']}")
    if not struggles:
        lines.append("None." if grouped else "Nothing reported.")
    (run_dir / "report.md").write_text(saved("\n".join(lines)) + "\n")
    return result
