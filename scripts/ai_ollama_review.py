#!/usr/bin/env python3
"""
ai_ollama_review.py — pull a SARIF report, read the source code at each
reported line, build an Ollama prompt (incl. code context), and post the
Ollama review as a PR comment.

Two ways this runs:
  Local (dev)  : export OLLAMA_URL=http://127.0.0.1:11434/api/generate
  GitHub Action: workflow sets OLLAMA_URL, GITHUB_TOKEN, GITHUB_REPOSITORY,
                 PR_NUMBER, and SARIF_FILE.

Usage:
    python3 ai_ollama_review.py <sarif-file>
"""

import json
import os
import sys
import urllib.request

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434/api/generate")
MODEL = os.environ.get("OLLAMA_MODEL", "qwen3.8:latest")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
REPO = os.environ.get("GITHUB_REPOSITORY", "KOL2SG/playground")
PR_NUMBER = os.environ.get("PR_NUMBER", "1")
# Number of lines of source context to include around each reported line
CONTEXT_LINES = int(os.environ.get("CONTEXT_LINES", "10"))

if not GITHUB_TOKEN and os.environ.get("GITHUB_ACTIONS"):
    print("Skipping Advanced Security review: GITHUB_TOKEN, GITHUB_REPOSITORY and "
          "PR_NUMBER must be set in GitHub Actions.", file=sys.stderr)
    sys.exit(0)


# ---------------------------------------------------------------------------
# SARIF parsing
# ---------------------------------------------------------------------------
def parse_sarif(file_path):
    """Parse a SARIF file and yield each finding as a dict."""
    with open(file_path, "r", encoding="utf-8") as f:
        sarif = json.load(f)

    results = sarif.get("runs", [{}])[0].get("results", [])
    for result in results:
        location = (result.get("locations") or [{}])[0].get("physicalLocation") or {}
        artifact = location.get("artifactLocation") or {}
        region = location.get("region") or {}

        finding = {
            "file": artifact.get("uri", "unknown"),
            "line": region.get("startLine", 0),
            "column": region.get("startColumn", 0),
            "level": result.get("level", "unknown"),
            "rule_id": result.get("ruleId", "unknown"),
            "error": (result.get("message") or {}).get("text", "unknown"),
        }
        yield finding


# ---------------------------------------------------------------------------
# Source code context
# ---------------------------------------------------------------------------
def find_code_context(file_path, line_number, context=10):
    """
    Return a dict describing the code context around `line_number`, or None if
    the file cannot be read.
    """
    if not os.path.exists(file_path):
        return None

    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return None

    total = len(lines)
    start = max(1, line_number - context)
    end = min(total, line_number + context)

    code = [(i + 1, lines[i].rstrip("\n")) for i in range(start - 1, end)]
    if not code:
        return None

    return {
        "file": file_path,
        "line": line_number,
        "code": code,
    }


# ---------------------------------------------------------------------------
# Prompt building
# ---------------------------------------------------------------------------
REVIEW_PROMPT = """You are an elite secure-code reviewer. You are given the findings
from a GitHub code-scanning SARIF report (ClusterFuzzLite / libFuzzer) plus the
actual source code at each reported location. For each finding, produce a
concrete, minimal fix that a C++/Go author can apply, and explain why the
finding matters. Do NOT suggest fixing the input or the fuzzer harness -- fix
the code under test.

## Findings

| # | Rule | Level | File:Line | Finding | Suggested fix |
|---|------|-------|-----------|---------|-------------|
| 1 | rule-id | error | src/foo/bar.c:123 | heap-buffer-overflow | concrete fix ... |

## Code context

The following is the source code at the reported location (with surrounding
context).  Lines are numbered; the reported line is marked with `>>`.

```
 120 | int main(int argc, char** argv) {
 121 |     int* buf = malloc(10 * sizeof(int));
 122 |     if (!buf) return 1;
 >>123 |     buf[10] = 42;          // heap-buffer-overflow: overflow
 124 |     free(buf);
 125 |     return 0;
 126 | }
```

**Instructions for each finding**

1. Identify the exact bug type (e.g., buffer overflow, use-after-free, race, leak).
2. Explain why the current code is wrong (what is unsafe, and why).
3. Provide a minimal, correct fix (show the changed lines).
4. If multiple fixes are possible, list them in order of preference.
5. Call out any high-risk items (crash, memory corruption, UB, data race, leak).

### Recommended fixes (apply in order)

1. ...
2. ...
3. ...

Keep the report short and actionable. Do NOT repeat the raw SARIF JSON."""


def build_prompt(findings, code_contexts):
    """Turn findings + code context into a prompt for the LLM."""
    if not findings:
        return "No code-scanning findings were found for the requested run."

    rows = []
    for i, (f, ctx) in enumerate(zip(findings, code_contexts), 1):
        if ctx is None:
            rows.append(
                f"| {i} | {f.get('rule_id') or 'unknown'} | {f.get('level') or 'unknown'} "
                f"| {f.get('file') or 'unknown'}:{f.get('line', 0)} | "
                f"{f.get('error') or 'unknown'} | (source not available)"
            )
            continue

        code_lines = []
        for lineno, code in ctx["code"]:
            marker = ">>" if lineno == ctx["line"] else "  "
            code_lines.append(f"{marker} {lineno:>4} | {code}")

        rows.append(
            f"| {i} | {f.get('rule_id') or 'unknown'} | {f.get('level') or 'unknown'} "
            f"| {f.get('file') or 'unknown'}:{f.get('line', 0)} | "
            f"{f.get('error') or 'unknown'} | code context below"
        )
        rows.append("```")
        rows.extend(code_lines)
        rows.append("```")

    body = "\n".join(rows)
    return REVIEW_PROMPT + "\n\n" + body


# ---------------------------------------------------------------------------
# Ollama call
# ---------------------------------------------------------------------------
def call_ollama(prompt):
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


# ---------------------------------------------------------------------------
# GitHub comment
# ---------------------------------------------------------------------------
def post_comment(review_text):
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
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    sarif_file = os.environ.get("SARIF_FILE", "cifuzz-sarif/results.sarif")
    findings = list(parse_sarif(sarif_file))

    # Read code context for each finding
    code_contexts = []
    for f in findings:
        f_path = f.get("file", "")
        if not f_path:
            code_contexts.append(None)
            continue
        ws_path = os.path.join(os.environ.get("GITHUB_WORKSPACE", ""), f_path)
        ctx = find_code_context(ws_path, f["line"])
        if ctx is None:
            ctx = find_code_context(f_path, f["line"])
        code_contexts.append(ctx)

    prompt = build_prompt(findings, code_contexts)
    review = call_ollama(prompt)

    # Post to GitHub if in GitHub Actions mode (GITHUB_TOKEN set)
    if GITHUB_TOKEN and REPO and PR_NUMBER:
        try:
            post_comment(review)
            print("[ai_ollama_review] Review posted to PR #" + PR_NUMBER)
        except Exception as e:
            print(f"[ai_ollama_review] WARNING: posting to GitHub failed: {e}", file=sys.stderr)
    else:
        # Local dev mode: just print the review
        print("[ai_ollama_review] Running in local mode (no PR comment posted)")

    print("=" * 60)
    print("Ollama review (self-hosted qwen3.8:latest)")
    print("=" * 60)
    print(review)
    print("=" * 60)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
