#!/usr/bin/env python3
"""Validate structural and cross-file benchmark archive integrity."""

import csv
import json
import math
import re
import sys
from pathlib import Path, PureWindowsPath

ROOT = Path(__file__).resolve().parents[1]
CAMPAIGNS = ROOT / "campaigns"
CSV_FIELDS = ["eval", "passed", "passed_runs", "total_runs", "mean_duration_ms"]
errors = []


def fail(path, message):
    errors.append(f"{path.relative_to(ROOT)}: {message}")


def load(path):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        fail(path, f"invalid JSON ({error})")


def close(actual, expected):
    return isinstance(actual, (int, float)) and math.isclose(actual, expected, rel_tol=1e-12)


def check_paths(value, path, location="root"):
    if isinstance(value, dict):
        for key, child in value.items():
            check_paths(child, path, f"{location}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            check_paths(child, path, f"{location}[{index}]")
    elif isinstance(value, str):
        windows = PureWindowsPath(value)
        if value.startswith("/") or (windows.drive and windows.is_absolute()):
            fail(path, f"absolute filesystem path at {location}: {value!r}")


def check_campaign(directory):
    required = {"benchmark-manifest.json", "score.json", "score.csv"}
    missing = required - {path.name for path in directory.iterdir() if path.is_file()}
    if missing:
        fail(directory, f"missing campaign files: {', '.join(sorted(missing))}")
        return
    manifest_path, score_path = directory / "benchmark-manifest.json", directory / "score.json"
    manifest, document = load(manifest_path), load(score_path)
    if manifest is None or document is None:
        return

    parts = directory.relative_to(CAMPAIGNS).parts
    if len(parts) != 3:
        fail(directory, "campaign path must be <profile>/<model>/<UTC-timestamp>")
        return
    profile_directory, model, timestamp = parts
    profile = profile_directory.removeprefix("pss-")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}\.\d{3}Z", timestamp):
        fail(directory, "campaign directory is not a UTC timestamp")
    if manifest.get("profile") != profile or manifest.get("model") != model:
        fail(manifest_path, "profile/model does not match campaign path")
    expected_directory = directory.relative_to(ROOT).as_posix()
    if document.get("campaignDirectory") != expected_directory:
        fail(score_path, f"campaignDirectory must be {expected_directory!r}")
    if document.get("manifest") != manifest:
        fail(score_path, "embedded manifest differs from benchmark-manifest.json")

    fixtures = sorted(path for path in directory.glob("agent-*") if path.is_dir())
    per_eval = document.get("score", {}).get("perEval", [])
    if manifest.get("fixtureCount") != len(fixtures) or len(per_eval) != len(fixtures):
        fail(score_path, "fixture counts disagree between manifest, directories, and score")

    rows, attempts, passed_attempts, passed_evals, means = [], 0, 0, 0, []
    for fixture in fixtures:
        summary_path = fixture / "summary.json"
        summary = load(summary_path)
        result_paths = sorted(fixture.glob("run-*/result.json"))
        results = [load(path) for path in result_paths]
        if summary is None or not results or any(result is None for result in results):
            fail(fixture, "missing or invalid summary/results")
            continue
        for path, result in zip(result_paths, results):
            if result.get("model") != model:
                fail(path, "model differs from manifest")
            for field in ("transcriptPath", "transcriptRawPath"):
                target = result.get(field)
                if target and not target.startswith("./"):
                    fail(path, f"{field} must be run-relative")

        passed = sum(result.get("status") == "passed" for result in results)
        mean = sum(result["duration"] for result in results) / len(results)
        if summary.get("totalRuns") != len(results) or summary.get("passedRuns") != passed:
            fail(summary_path, "run totals disagree with result.json files")
        if summary.get("passRate") != f"{passed / len(results):.0%}" or not close(summary.get("meanDuration"), mean):
            fail(summary_path, "pass rate or mean duration disagrees with result.json files")
        entry = next((item for item in per_eval if item.get("eval") == fixture.name), None)
        expected = {"passed": passed > 0, "passedRuns": passed, "totalRuns": len(results)}
        if entry is None:
            fail(score_path, f"missing perEval entry for {fixture.name}")
        elif (any(entry.get(key) != value for key, value in expected.items())
              or not (close(entry.get("meanDurationMs"), mean)
                      or abs(entry.get("meanDurationMs", 0) - mean * 1000) <= 0.5)):
            fail(score_path, f"perEval entry disagrees with {fixture.name} results")
        score_duration = entry.get("meanDurationMs", mean) if entry else mean
        rows.append({"eval": fixture.name, "passed": str(passed > 0).lower(),
                     "passed_runs": str(passed), "total_runs": str(len(results)),
                     "mean_duration_ms": str(round(score_duration))})
        attempts += len(results)
        passed_attempts += passed
        passed_evals += passed > 0
        means.append(score_duration)

    score = document.get("score", {})
    counts = {"totalAttempts": attempts, "passedAttempts": passed_attempts,
              "totalEvals": len(fixtures), "passedEvals": passed_evals}
    if any(score.get(key) != value for key, value in counts.items()):
        fail(score_path, "aggregate counts disagree with results")
    rates = {"attemptPassRate": passed_attempts / attempts,
             "officialScore": passed_evals / len(fixtures),
             "meanEvalDurationMs": sum(means) / len(means)}
    if any(not close(score.get(key), value) for key, value in rates.items()):
        fail(score_path, "aggregate rates or duration disagree with results")

    csv_path = directory / "score.csv"
    try:
        with csv_path.open(newline="") as handle:
            reader = csv.DictReader(handle)
            actual = list(reader)
            if reader.fieldnames != CSV_FIELDS or actual != rows:
                fail(csv_path, "rows disagree with score/result data")
    except (OSError, csv.Error) as error:
        fail(csv_path, f"invalid CSV ({error})")


def check_links(path):
    for target in re.findall(r"(?<!!)\[[^]]*\]\(([^)]+)\)", path.read_text()):
        target = target.split("#", 1)[0]
        if target and not re.match(r"^[a-z][a-z0-9+.-]*:", target) and not (path.parent / target).exists():
            fail(path, f"broken local link: {target}")


def main():
    json_paths = sorted(CAMPAIGNS.rglob("*.json"))
    for path in json_paths:
        value = load(path)
        if value is not None:
            check_paths(value, path)
    campaign_dirs = sorted(path.parent for path in CAMPAIGNS.rglob("benchmark-manifest.json"))
    for directory in campaign_dirs:
        check_campaign(directory)
    for path in (ROOT / "README.md", ROOT / "METHODOLOGY.md"):
        check_links(path)
    if errors:
        print("Archive validation failed:", file=sys.stderr)
        print("\n".join(f"- {error}" for error in errors), file=sys.stderr)
        return 1
    print(f"Archive validation passed: {len(campaign_dirs)} campaigns, {len(json_paths)} JSON files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
