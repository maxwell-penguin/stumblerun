"""Score runs' findings against a human answer key.

The model only proposes matches. A person reviews <key>.matches.json, and the numbers
come from that file.
"""

import json
import re
from pathlib import Path

LABELS = ("false", "missed")  # for findings that match nothing in the key
TIMEOUT = 90


class ScoreError(Exception):
    pass


def redact_secrets(text):
    # No known secrets here, so only explicit "password: x" forms. A looser rule
    # would mangle descriptions such as "password rules are hidden".
    return re.sub(r"(?i)\b(password|passcode|pwd)(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|\S+)",
                  r"\1\2[REDACTED]", text)


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise ScoreError(f"Cannot read {path}: {exc}") from None


def load_key(path):
    data = read_json(path)
    try:
        problems = {}
        for p in data["problems"]:
            pid, text, people = p["id"], p["description"], p["people"]
            if not (isinstance(pid, str) and pid and isinstance(text, str) and text.strip()
                    and type(people) is int and people >= 0):
                raise ValueError(f"bad problem {p!r}")
            if pid in problems:
                raise ValueError(f"id {pid} is used twice")
            problems[pid] = {"description": redact_secrets(text), "people": people}
        if not problems:
            raise ValueError("no problems listed")
    except (KeyError, TypeError, ValueError) as exc:
        raise ScoreError(f"Bad answer key {path}: {exc}") from None
    return problems


def load_findings(run):
    """A run's findings, refusing runs where an empty list would be a guess."""
    run = Path(run)
    try:
        report = (run / "report.md").read_text()
        steps = [json.loads(line) for line in (run / "steps.jsonl").read_text().splitlines()]
    except (OSError, ValueError) as exc:
        raise ScoreError(f"{run} is not a finished run: {exc}") from None
    noted = any(s.get("confusion", "").strip() for s in steps)
    if noted and "## Where it struggled" in report.splitlines():
        raise ScoreError(f"{run}: its confusion notes were never grouped into findings "
                         "(grouping failed or the run was interrupted). Leave it out.")
    if not (run / "findings.json").exists():
        if noted:
            raise ScoreError(f"{run}: has confusion notes but no findings.json.")
        return []
    try:
        return [{"id": f"f{i}", "title": redact_secrets(f["title"]), "steps": f["steps"],
                 "severity": f["severity"]}
                for i, f in enumerate(read_json(run / "findings.json"), 1)]
    except (KeyError, TypeError) as exc:
        raise ScoreError(f"{run}/findings.json is not in the expected shape: {exc}") from None


def propose(model, problems, findings):
    """One model call. Anything unclear is left unmatched, for a person to label."""
    matched = {}
    if findings:
        try:
            answer = model.match(
                [{"id": k, "description": v["description"]} for k, v in problems.items()],
                [{"id": f["id"], "title": f["title"]} for f in findings], TIMEOUT)
            for item in answer:
                matched.setdefault(item["finding"], set()).update(
                    p for p in item["problems"] if p in problems)
        except Exception as exc:
            raise ScoreError(f"Matching failed: {type(exc).__name__}: {exc}") from None
    return [{**f, "matches": sorted(matched.get(f["id"], ())), "label": None} for f in findings]


def check(entries, findings, problems, name):
    """The reviewed entries for one run must still describe that run and this key."""
    def identity(rows):
        return sorted((r["id"], r["title"], r["steps"], r["severity"]) for r in rows)

    try:
        if identity(entries) != identity(findings):
            raise ScoreError(f"matches for {name} no longer agree with its findings.json. "
                             "Delete that run from the matches file to propose them again.")
        for e in entries:
            where = f"{name} {e['id']}"
            unknown = [p for p in e["matches"] if p not in problems]
            if not isinstance(e["matches"], list) or unknown:
                raise ScoreError(f"{where}: matches must be a list of ids from the key, got {e['matches']}")
            if e["label"] is not None and (e["matches"] or e["label"] not in LABELS):
                raise ScoreError(f"{where}: label must be null when matched, "
                                 f"else one of {LABELS}; got {e['label']!r}")
    except (KeyError, TypeError) as exc:
        raise ScoreError(f"matches for {name} are malformed: {exc!r}") from None


def compute(problems, runs):
    """runs: {name: reviewed entries}. Every unmatched entry must be labelled."""
    rows, found_in = [], {pid: 0 for pid in problems}
    for name, entries in runs.items():
        correct = sum(bool(e["matches"]) or e["label"] == "missed" for e in entries)
        found = {p for e in entries for p in e["matches"]}
        for pid in found:
            found_in[pid] += 1
        rows.append({"run": name, "findings": len(entries), "correct": correct,
                     "precision": correct / len(entries) if entries else None,
                     "found": len(found), "recall": len(found) / len(problems)})
    return rows, found_in


def percent(value):
    return "n/a" if value is None else f"{value:.0%}"


def render(problems, rows, found_in):
    lines = ["Per run:"]
    for r in rows:
        lines.append(f"  {r['run']}: precision {percent(r['precision'])} ({r['correct']}/{r['findings']}), "
                     f"recall {percent(r['recall'])} ({r['found']}/{len(problems)})")
    lines.append(f"\nAcross {len(rows)} run(s):")
    for metric in ("precision", "recall"):
        values = [r[metric] for r in rows if r[metric] is not None]
        if not values:
            lines.append(f"  {metric}: n/a")
            continue
        left_out = len(rows) - len(values)
        note = f" ({left_out} run(s) with no findings left out)" if left_out else ""
        lines.append(f"  {metric}: average {percent(sum(values) / len(values))}, "
                     f"range {percent(min(values))} to {percent(max(values))}{note}")
    lines.append("\nHow often each key problem was found:")
    for pid, p in problems.items():
        lines.append(f"  {pid}: {found_in[pid]}/{len(rows)} runs, hit by {p['people']} people - "
                     f"{p['description']}")
    return "\n".join(lines)


def score(key_path, run_dirs, make_model, matches_path=None):
    """Returns (exit code, text). make_model is only called if proposals are needed."""
    problems = load_key(key_path)
    key_path = Path(key_path)
    # One file per key: problem ids such as P1 repeat across keys.
    matches_path = Path(matches_path or key_path.with_name(f"{key_path.stem}.matches.json"))
    names = [Path(r).resolve().name for r in run_dirs]
    if len(set(names)) != len(names):
        raise ScoreError("Each run folder needs a different name, and can be listed once.")
    findings = {name: load_findings(run) for name, run in zip(names, run_dirs)}

    saved = read_json(matches_path) if matches_path.exists() else {"problems": {}, "runs": {}}
    if not (isinstance(saved, dict) and isinstance(saved.get("runs"), dict)
            and isinstance(saved.get("problems"), dict)):
        raise ScoreError(f"{matches_path} is not a matches file.")

    new = [name for name in names if name not in saved["runs"]]
    if new:
        model = make_model() if any(findings[n] for n in new) else None
        for name in new:
            saved["runs"][name] = propose(model, problems, findings[name])
        for pid, p in problems.items():
            saved["problems"].setdefault(pid, p["description"])
        matches_path.write_text(json.dumps(saved, indent=2, ensure_ascii=False) + "\n")
        used = f" Tokens: {model.tokens_in} input, {model.tokens_out} output." if model else ""
        return 1, (f"Proposed matches for {len(new)} run(s) in {matches_path}.{used}\n"
                   'Review them, set "label" to "false" or "missed" where "matches" is empty, '
                   "then run the same command again.")

    for name in names:
        check(saved["runs"][name], findings[name], problems, name)
    unlabelled = [f"  {name} {e['id']}: {e['title']}" for name in names
                  for e in saved["runs"][name] if not e["matches"] and e["label"] is None]
    if unlabelled:
        return 1, (f"No score: {len(unlabelled)} finding(s) match nothing and have no label "
                   f'("false" or "missed") in {matches_path}:\n' + "\n".join(unlabelled))

    text = render(problems, *compute(problems, {n: saved["runs"][n] for n in names}))
    if saved["problems"] != {k: v["description"] for k, v in problems.items()}:
        text = (f"Warning: the key changed since matches were proposed. Check {matches_path} "
                "against the new problems.\n\n" + text)
    return 0, text
