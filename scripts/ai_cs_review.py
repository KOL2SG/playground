"""AI review of a clusterfuzzlite SARIF that was uploaded to GitHub code scanning.

Pulls the SARIF for one pull request (whose Advanced Security SARIF was uploaded
by github-advanced-security[bot]) from the GitHub code-scanning API, extracts
every finding, prompts a self-hosted Ollama model for a fix, and posts the
review as a PR comment.

Dry-run mode: when `--dry-run` is in sys.argv (e.g.
`python scripts/ai_cs_review.py --dry-run`), the full pipeline still runs
(SARIF retrieval, finding extraction, Ollama review) but the review is printed
to stdout instead and `post_comment()` is skipped; nothing is posted to GitHub.

The SARIF ID is NOT hard-coded. Instead the script lists the code-scanning SARIFs
for the repo and matches the one whose `ref` equals `refs/pull/{PR_NUMBER}/head`
(or `refs/pull/{PR_NUMBER}/merge`), so it works for any PR number.

Environment (set by .github/workflows/cflite_pr.yml, un-comment the review step):
  OLLAMA_URL         -> e.g. http://127.0.0.1:11434/api/generate
  OLLAMA_MODEL       -> e.g. qwen3.8:latest
  GITHUB_TOKEN       -> secrets.GITHUB_TOKEN (needs security-events: read)
  GITHUB_REPOSITORY  -> e.g. KOL2SG/playground
  PR_NUMBER          -> e.g. 42 (from github.event.pull_request.number)
"""
from typing import Any, Tuple, List

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434/api/generate")
MODEL = os.environ.get("OLLAMA_MODEL", "qwen3.8:latest")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
REPO = os.environ.get("GITHUB_REPOSITORY", "KOL2SG/playground")
PR_NUMBER = os.environ.get("PR_NUMBER") or os.environ.get("GITHUB_PR_NUMBER") or "1"

if not (GITHUB_TOKEN and REPO and PR_NUMBER):
    print("Skipping Advanced Security (code-scanning) review: GITHUB_TOKEN, "
          "GITHUB_REPOSITORY and PR_NUMBER must be set.", file=sys.stderr)
    sys.exit(0)

API_HEADERS = {
    "Authorization": f"Bearer {GITHUB_TOKEN}",
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}

# Endpoint that returns the raw SARIF JSON for a given code-scanning run ID.
SARIF_API = "https://api.github.com/repos/{repo}/code-scanning/sarifs/{sarif_id}"


def find_sarif_for_pr(repo: str, pr_number: str) -> Tuple[dict, int]:
    """Return the SARIF JSON and its run ID for PR #pr_number.

    GitHub code scanning uploads a SARIF per ref; the PR's head/merge ref is
    ``refs/pull/{pr_number}/head`` (or ``/merge``). We list all SARIFs and pick
    the one whose ``ref`` matches, so the script works without a hard-coded ID.
    """
    url = f"https://api.github.com/repos/{urllib.parse.quote(repo, safe='')}/code-scanning/sarifs"
    req = urllib.request.Request(url, headers=API_HEADERS)
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode("utf-8")
    try:
        sarifs = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"[ai_cs_review] ERROR: GitHub did not return JSON for {url}: {e}", file=sys.stderr)
        print(f"[ai_cs_review] body head: {raw[:300]!r}", file=sys.stderr)
        sys.exit(1)

    if not isinstance(sarifs, list):
        print(f"[ai_cs_review] ERROR: expected a list of SARIFs, got {type(sarifs)}", file=sys.stderr)
        print(f"[ai_cs_review] response head: {raw[:300]!r}", file=sys.stderr)
        sys.exit(1)

    head_ref = f"refs/pull/{pr_number}/head"
    merge_ref = f"refs/pull/{pr_number}/merge"
    matches = [s for s in sarifs if (s.get("ref") or "") in (head_ref, merge_ref)]

    if not matches:
        print(f"[ai_cs_review] No code-scanning SARIF found for PR #{pr_number} "
              f"(refs: {head_ref}, {merge_ref}).", file=sys.stderr)
        print(f"[ai_cs_review] Available refs in this repo:", file=sys.stderr)
        for s in sarifs:
            print(f"[ai_cs_review]   {s.get('ref')} (id {s.get('id')})", file=sys.stderr)
        sys.exit(1)

    # Prefer the head ref; otherwise pick the most recently started SARIF.
    matches.sort(key=lambda s: s.get("started_at") or "", reverse=True)
    return matches[0], matches[0].get("id")


def fetch_sarif(repo: str, sarif_id: int) -> List[dict]:
    """Download the SARIF for one code-scanning run and return its findings
    (one dict per result, across every `runs[].results[]`)."""
    url = f"https://api.github.com/repos/{urllib.parse.quote(repo, safe='')}/code-scanning/sarifs/{sarif_id}"
    req = urllib.request.Request(url, headers=API_HEADERS)
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode("utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"[ai_cs_review] ERROR: GitHub did not return JSON for {url}: {e}", file=sys.stderr)
        print(f"[ai_cs_review] body head: {raw[:300]!r}", file=sys.stderr)
        sys.exit(1)

    if "runs" not in data:
        print(f"[ai_cs_review] ERROR: no 'runs' in SARIF response for {repo}", file=sys.stderr)
        print(f"[ai_cs_review] response head: {raw[:300]!r}", file=sys.stderr)
        sys.exit(1)

    # Gather findings from every run.
    findings = []
    for run in data.get("runs", []):
        for result in run.get("results", []):
            findings.append(result)
    return findings


def find_location(result: dict):
    """Best-effort extraction of the affected file and line for one SARIF result."""
    locations = result.get("locations", []) or []
    for loc in locations:
        physical = loc.get("physicalLocation") or {}
        artifact = physical.get("artifactLocation") or {}
        region = physical.get("region") or {}
        line = region.get("startLine") or region.get("line")
        uri = artifact.get("uri") or ""
        return uri, line
    return "unknown", "unknown"


def format_findings(findings: list) -> str:
    """Turn SARIF results into a markdown table for the LLM prompt."""
    if not findings:
        return "No code-scanning findings were found for the requested run."
    rows = []
    for i, r in enumerate(findings, 1):
        rule = r.get("ruleId") or r.get("rule") or "unknown-rule"
        level = r.get("level") or "warning"
        message = (r.get("message") or {}).get("text") or str(r)
        path, line = find_location(r)
        auto = (r.get("automaticRemediation") or {}).get("text") or ""
        rows.append(
            f"{i}. **[{level.upper()}] {rule}**\n"
            f"   {message}\n"
            f"   File: {path} (line {line})\n"
            f"   Suggested fix: {auto if auto else '(none provided)'}"
        )
    return "\n\n".join(rows)


REVIEW_PROMPT = """You are an elite secure-code reviewer. You are given the findings
from a GitHub code-scanning SARIF report (ClusterFuzzLite / libFuzzer). For each
finding, produce a concrete, minimal fix that a C++/Go author can apply, and
explain why the finding matters. Do NOT suggest fixing the input or the fuzzer
harness -- fix the code under test.

Respond with a markdown report formatted as:

## Findings

| # | Rule | Level | File:Line | Finding | Fix |
|---|------|-------|-----------|---------|-----|
| 1 | rule-id | warning | src/x.cpp:10 | message | concrete fix ... |

If a finding is a crash / memory-corruption / undefined behaviour / data race /
leak, call it out as a high-risk item and give the safest fix (input validation,
bounds check, proper resource cleanup, etc.).

### Recommended fixes (apply in order)
...

Keep the report short and actionable. Do NOT repeat the raw SARIF JSON."""

def build_ollama_prompt(findings: list) -> str:
    report = format_findings(findings)
    return REVIEW_PROMPT + "\n\n```json\n" + json.dumps(findings, indent=2) + "\n```"


def call_ollama(prompt: str) -> str:
    payload = json.dumps({
        "model": MODEL,
        "prompt": prompt,
        "stream": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_URL, data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=600) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return body.get("response", "")


def post_comment(review_text: str) -> None:
    url = f"https://api.github.com/repos/{REPO}/issues/{PR_NUMBER}/comments"
    payload = json.dumps({
        "body": f"**Automated code-scanning review (self-hosted Ollama)**\n\n{review_text}",
    }).encode("utf-8")
    req = urllib.request.Request(
        url, data=payload, method="POST",
        headers={
            "Authorization": f"Bearer {GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        },
    )
    urllib.request.urlopen(req, timeout=30)


def main() -> None:
    dry_run = "--dry-run" in sys.argv
    sarif_data, sarif_id = find_sarif_for_pr(REPO, PR_NUMBER)
    findings = fetch_sarif(REPO, sarif_id)
    prompt = build_ollama_prompt(findings)
    review = call_ollama(prompt)
    if dry_run:
        print(review)
        print(f"[ai_cs_review] Dry run: printed review for PR #{PR_NUMBER} "
              f"(SARIF id {sarif_id}); skipping post_comment.", file=sys.stderr)
        return
    post_comment(review)
    print(f"Posted code-scanning review for PR #{PR_NUMBER} (SARIF id {sarif_id})")


if __name__ == "__main__":
    main()
