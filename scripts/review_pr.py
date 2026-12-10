#!/usr/bin/env python3
"""
Android PR Review — GitHub API helper.

Usage:
  # Fetch PR diff + metadata (agent reads this, then reviews)
  python review_pr.py fetch <pr_url>

  # Fetch one file at the reviewed head (fork-aware)
  python review_pr.py fetch-file <pr_url> <file_path> [head_sha]

  # Search the default branch for callers
  python review_pr.py search <pr_url> <query>

  # Post review from agent's JSON findings
  python review_pr.py post <pr_url> <findings_json_file>

Requires: GITHUB_TOKEN env var or gh CLI authenticated.
"""

import base64
import bisect
import codecs
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import urllib.error
from urllib.parse import quote, urlencode

VERSION = "1.4.0"
API_TIMEOUT = 30
DIFF_MEDIA_TYPE = "application/vnd.github.v3.diff"
SEVERITIES = ("blocker", "warning", "suggestion", "nit")
MAX_LINE_SNAP_DISTANCE = 20
# GitHub rejects comment and review bodies longer than 65,536 characters.
MAX_BODY_CHARS = 65536
BODY_HEADROOM = 1000  # room for the idempotency marker

_token_cache = None


class ReviewError(Exception):
    """Raised on unrecoverable errors (API failures, bad input, etc.)."""
    pass


class ApiError(ReviewError):
    """An HTTP error response from the GitHub API."""

    def __init__(self, status, body):
        super().__init__(f"API error {status}: {body}")
        self.status = status
        self.body = body


def get_token():
    global _token_cache
    if _token_cache:
        return _token_cache
    token = os.environ.get("GITHUB_TOKEN", "")
    if token:
        _token_cache = token
        return token
    # Try gh CLI
    try:
        result = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, check=True
        )
        _token_cache = result.stdout.strip()
        return _token_cache
    except (FileNotFoundError, subprocess.CalledProcessError):
        pass
    raise ReviewError("No GITHUB_TOKEN and gh CLI not authenticated.")


def parse_pr_url(url):
    m = re.match(r"https://github\.com/([^/]+)/([^/]+)/pull/(\d+)", url)
    if not m:
        raise ReviewError(f"Invalid PR URL: {url}")
    return m.group(1), m.group(2), int(m.group(3))


_rate_limit_remaining = None
_rate_limit_reset = None


def _check_rate_limit():
    """Sleep until reset if we know we're out of requests."""
    global _rate_limit_remaining, _rate_limit_reset
    if _rate_limit_remaining is not None and _rate_limit_remaining <= 1 and _rate_limit_reset:
        wait = max(0, _rate_limit_reset - time.time()) + 1
        print(f"Rate limit nearly exhausted, waiting {wait:.0f}s until reset.", file=sys.stderr)
        time.sleep(wait)


def _update_rate_limit(headers):
    """Track rate limit state from response headers."""
    global _rate_limit_remaining, _rate_limit_reset
    remaining = headers.get("X-RateLimit-Remaining")
    reset = headers.get("X-RateLimit-Reset")
    if remaining is not None:
        _rate_limit_remaining = int(remaining)
    if reset is not None:
        _rate_limit_reset = int(reset)


def api_request(path, method="GET", body=None, accept=None, max_retries=3):
    token = get_token()
    headers = {"Authorization": f"token {token}", "User-Agent": "hermes-android-review"}
    if accept:
        headers["Accept"] = accept
    if body is not None:
        headers["Content-Type"] = "application/json"

    url = f"https://api.github.com{path}" if path.startswith("/") else path
    is_text = accept in (DIFF_MEDIA_TYPE, "application/vnd.github.raw+json")
    if method == "POST":
        max_retries = 1

    _check_rate_limit()

    for attempt in range(max_retries):
        try:
            data = json.dumps(body).encode() if body else None
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=API_TIMEOUT) as resp:
                _update_rate_limit(resp.headers)
                raw = resp.read().decode()
                if is_text:
                    return raw
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            err_body = e.read().decode() if e.fp else ""
            retryable = (502, 503, 429)
            # GitHub secondary rate limit: 403 with retry-after
            is_secondary_rate_limit = e.code == 403 and e.headers.get("Retry-After")
            if attempt < max_retries - 1 and (e.code in retryable or is_secondary_rate_limit):
                retry_after = e.headers.get("Retry-After")
                delay = int(retry_after) if retry_after else (attempt + 1) * 2
                print(f"Retryable API error {e.code}, retrying in {delay}s (attempt {attempt + 1}/{max_retries}).", file=sys.stderr)
                time.sleep(delay)
                continue
            raise ApiError(e.code, err_body)
        except (OSError, http.client.HTTPException) as e:
            reason = getattr(e, "reason", str(e))
            if attempt < max_retries - 1:
                delay = (attempt + 1) * 2
                print(f"Network error: {reason}, retrying in {delay}s (attempt {attempt + 1}/{max_retries}).", file=sys.stderr)
                time.sleep(delay)
                continue
            raise ReviewError(f"Network error after {max_retries} attempts: {reason}")

    raise ReviewError(f"API request failed after {max_retries} retries: {url}")


def fetch_pr_files(owner, repo, pr_number):
    """Fetch all changed files with pagination."""
    files = []
    page = 1
    per_page = 100
    while True:
        batch = api_request(f"/repos/{owner}/{repo}/pulls/{pr_number}/files?per_page={per_page}&page={page}")
        if not batch:
            break
        files.extend(batch)
        if len(batch) < per_page:
            break
        page += 1
    return files


def diff_from_files(files):
    """Rebuild a unified diff from per-file patches.

    GitHub refuses the full diff for PRs with more than 300 files, but the
    files endpoint still returns each file's patch (except for binary files
    and very large patches). Returns (diff_text, paths_without_patch).
    """
    chunks, missing = [], []
    for f in files:
        new = f["filename"]
        old = f.get("previous_filename") or new
        patch = f.get("patch")
        if not patch:
            if f.get("additions") or f.get("deletions"):
                missing.append(new)
            continue
        old_header = "/dev/null" if f.get("status") == "added" else f"a/{old}"
        new_header = "/dev/null" if f.get("status") == "removed" else f"b/{new}"
        chunks.append(
            f"diff --git a/{old} b/{new}\n--- {old_header}\n+++ {new_header}\n{patch}\n"
        )
    return "".join(chunks), missing


def fetch_diff(pr_path, files):
    """Return (diff_text, source, paths_without_patch).

    `files` is the PR file list or a callable that fetches it; it is only
    used when GitHub refuses the full diff as too large (HTTP 406).
    """
    try:
        return api_request(pr_path, accept=DIFF_MEDIA_TYPE), "diff", []
    except ApiError as error:
        if error.status != 406:
            raise
    print("GitHub refused the full diff as too large; rebuilding it from per-file patches.",
          file=sys.stderr)
    diff, missing = diff_from_files(files() if callable(files) else files)
    return diff, "file_patches", missing


def parse_diff_lines(diff_text, change_counts=None):
    """Map each path to separate sets of old and new comment coordinates."""
    valid = {}
    old_path = new_path = None
    old_remaining = new_remaining = 0
    additions = deletions = 0

    def header_path(line):
        value = line[4:].split("\t", 1)[0]
        if value == "/dev/null":
            return None
        if value.startswith('"') and value.endswith('"'):
            value = codecs.escape_decode(value[1:-1].encode())[0].decode(
                "utf-8", errors="surrogateescape"
            )
        return value[2:]

    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            old_path = new_path = None
            old_remaining = new_remaining = 0
            continue

        match = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
        if match:
            old_start, old_count, new_start, new_count = match.groups()
            old_line, new_line = int(old_start), int(new_start)
            old_remaining = int(old_count or 1)
            new_remaining = int(new_count or 1)
            continue

        if not (old_remaining or new_remaining):
            if line.startswith("--- "):
                old_path = header_path(line)
            elif line.startswith("+++ "):
                new_path = header_path(line)
            continue

        path = new_path or old_path
        if path is None:
            continue
        coordinates = valid.setdefault(path, {"LEFT": set(), "RIGHT": set()})
        if old_remaining and line.startswith((" ", "-")):
            deletions += line.startswith("-")
            coordinates["LEFT"].add(old_line)
            old_line += 1
            old_remaining -= 1
        if new_remaining and line.startswith((" ", "+")):
            additions += line.startswith("+")
            coordinates["RIGHT"].add(new_line)
            new_line += 1
            new_remaining -= 1

    if change_counts is not None:
        change_counts.update(additions=additions, deletions=deletions)
    return valid


def find_nearest_valid_line(sorted_lines, target):
    """Return the diff line closest to target within MAX_LINE_SNAP_DISTANCE, or None."""
    idx = bisect.bisect_left(sorted_lines, target)
    if idx < len(sorted_lines) and sorted_lines[idx] == target:
        return target
    candidates = sorted_lines[max(0, idx - 1):idx + 1]
    if not candidates:
        return None
    closest = min(candidates, key=lambda line: (abs(line - target), line))
    return closest if abs(closest - target) <= MAX_LINE_SNAP_DISTANCE else None


def fenced(code, lang="kotlin"):
    """Wrap code in a fence longer than any backtick run inside it."""
    longest = max((len(run) for run in re.findall(r"`+", code)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{lang}\n{code}\n{fence}"


def ensure_same_revision(path, pr):
    current = api_request(path)
    if any(current[side]["sha"] != pr[side]["sha"] for side in ("head", "base")):
        raise ReviewError("PR revision changed. Fetch the PR and review it again.")


def cmd_fetch(pr_url):
    owner, repo, pr_number = parse_pr_url(pr_url)

    path = f"/repos/{owner}/{repo}/pulls/{pr_number}"
    pr = api_request(path)
    files = fetch_pr_files(owner, repo, pr_number)
    diff, diff_source, files_without_patch = fetch_diff(path, files)
    ensure_same_revision(path, pr)
    change_counts = {}
    parse_diff_lines(diff, change_counts)

    output = {
        "pr": {
            "number": pr_number,
            "title": pr["title"],
            "author": pr["user"]["login"],
            "body": pr.get("body", ""),
            "head_sha": pr["head"]["sha"],
            "base_sha": pr["base"]["sha"],
            "file_list_complete": len(files) == pr["changed_files"],
            "diff_line_counts_match": all(
                count == pr[key] for key, count in change_counts.items()
            ),
            "diff_source": diff_source,
            "files_without_patch": files_without_patch,
            "head_ref": pr["head"]["ref"],
            "base_ref": pr["base"]["ref"],
            "additions": pr["additions"],
            "deletions": pr["deletions"],
            "changed_files": pr["changed_files"],
        },
        "files": [
            {
                "path": f["filename"],
                "status": f["status"],
                "additions": f["additions"],
                "deletions": f["deletions"],
            }
            for f in files
        ],
        "diff": diff,
    }

    print(json.dumps(output, indent=2))


def load_findings(filename):
    try:
        with open(filename, encoding="utf-8") as file:
            findings = json.load(file)
    except (OSError, ValueError) as error:
        raise ReviewError(f"Could not read findings: {error}") from error

    if not isinstance(findings, dict) or not isinstance(findings.get("findings"), list):
        raise ReviewError("Findings must be an object with a findings array.")
    for field in ("head_sha", "base_sha"):
        value = findings.get(field)
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
            raise ReviewError(f"Findings must include a valid {field} from fetch.")
    if type(findings.get("review_complete")) is not bool:
        raise ReviewError("Findings must include a boolean review_complete.")
    for index, finding in enumerate(findings["findings"], 1):
        if (
            not isinstance(finding, dict)
            or not all(
                isinstance(finding.get(key), str) and finding[key].strip()
                for key in ("file", "title", "why")
            )
            or type(finding.get("line")) is not int
            or finding["line"] < 0
            or finding.get("severity") not in SEVERITIES
            or finding.get("side", "RIGHT") not in ("LEFT", "RIGHT")
            or not isinstance(finding.get("fix", ""), str)
        ):
            raise ReviewError(f"Invalid finding #{index}. Check the findings schema in SKILL.md.")
    for field in ("looks_good", "coverage_notes"):
        notes = findings.get(field, [])
        if not isinstance(notes, list) or any(
            not isinstance(note, str) or not note.strip() for note in notes
        ):
            raise ReviewError(f"{field} must be an array of nonempty strings.")
    return findings


def get_viewer():
    """Return the token owner, or None when the token cannot read it (e.g. GitHub App tokens)."""
    try:
        return api_request("/user")
    except ApiError as error:
        print(f"Could not identify the token owner (API error {error.status}).", file=sys.stderr)
        return None


def find_posted_review(path, marker, viewer):
    page = 1
    while True:
        reviews = api_request(f"{path}?per_page=100&page={page}")
        for review in reviews:
            if marker in (review.get("body") or "") and (
                viewer is None
                or (review.get("user") or {}).get("id") == viewer.get("id")
            ):
                return review
        if len(reviews) < 100:
            return None
        page += 1


def cmd_post(pr_url, findings_file):
    owner, repo, pr_number = parse_pr_url(pr_url)
    findings = load_findings(findings_file)
    pr_path = f"/repos/{owner}/{repo}/pulls/{pr_number}"
    pr = api_request(pr_path)
    if any(findings[f"{side}_sha"] != pr[side]["sha"] for side in ("head", "base")):
        raise ReviewError("Findings are for an older PR revision. Fetch and review it again.")

    diff, _, _ = fetch_diff(pr_path, lambda: fetch_pr_files(owner, repo, pr_number))
    valid_lines = parse_diff_lines(diff)
    sorted_lines = {}

    # Build inline comments, anchoring near-miss lines to the closest diff line
    # on the same side. Findings that cannot be anchored stay in the review body.
    comments = []
    inline = set()
    for index, finding in enumerate(findings["findings"]):
        path = finding["file"]
        line = finding["line"]
        side = finding.get("side", "RIGHT")
        if line == 0:
            continue
        key = (path, side)
        if key not in sorted_lines:
            sorted_lines[key] = sorted(valid_lines.get(path, {}).get(side, ()))
        anchor = find_nearest_valid_line(sorted_lines[key], line)
        if anchor is None:
            print(f"Warning: {path}:{line} ({side}) is outside the diff. Included in the review body.",
                  file=sys.stderr)
            continue

        severity = finding["severity"]
        body = f"{EMOJI[severity]} **{severity.capitalize()}**: {finding['title']}"
        body += f"\n\n**Why**: {finding['why']}"
        if finding.get("fix"):
            body += f"\n\n**Fix**:\n{fenced(finding['fix'])}"
        if anchor != line:
            body += f"\n\n_Reported at line {line}; anchored to the nearest line in the diff._"
        comments.append({"path": path, "line": anchor, "side": side, "body": body})
        inline.add(index)

    # Determine verdict
    severities = [f["severity"] for f in findings["findings"]]
    if any(s in ("blocker", "warning") for s in severities):
        event = "REQUEST_CHANGES"
    elif severities:
        event = "COMMENT"
    else:
        event = "APPROVE"

    # Explicit override, e.g. REVIEW_EVENT=COMMENT to report findings without blocking
    # a merge. Use it when the findings are questions the diff cannot answer rather
    # than demonstrated defects - REQUEST_CHANGES is a merge-blocking state on a
    # protected branch and should mean "must fix", not "please confirm".
    override = (os.environ.get("REVIEW_EVENT") or "").strip().upper()
    if override:
        if override not in ("APPROVE", "COMMENT", "REQUEST_CHANGES"):
            raise ReviewError(
                f"Invalid REVIEW_EVENT={override!r}; expected APPROVE, COMMENT or REQUEST_CHANGES."
            )
        print(f"Verdict override: {event} -> {override} (REVIEW_EVENT)", file=sys.stderr)
        event = override

    if not findings["review_complete"]:
        if override and override != "COMMENT":
            raise ReviewError("An incomplete review can only be posted as COMMENT.")
        event = "COMMENT"

    # GitHub rejects APPROVE and REQUEST_CHANGES from the PR author (HTTP 422).
    viewer = get_viewer()
    intended_event = None
    author_id = (pr.get("user") or {}).get("id")
    if event != "COMMENT" and viewer and author_id is not None and viewer.get("id") == author_id:
        print(f"GitHub does not allow {event} on your own PR; posting as COMMENT.", file=sys.stderr)
        intended_event, event = event, "COMMENT"

    review_path = f"{pr_path}/reviews"
    review = {
        "commit_id": findings["head_sha"],
        "event": event,
        "body": build_summary(findings, pr, event, inline, intended_event),
        "comments": comments,
    }
    # Hash the inputs rather than mutable PR metadata such as the title.
    identity = json.dumps([findings, event], sort_keys=True, ensure_ascii=True)
    marker = f"<!-- android-code-review:{hashlib.sha256(identity.encode()).hexdigest()} -->"
    review["body"] += f"\n\n{marker}"
    if find_posted_review(review_path, marker, viewer):
        print("This review was already posted.")
        return

    ensure_same_revision(pr_path, pr)
    try:
        api_request(review_path, method="POST", body=review)
    except ReviewError:
        if not find_posted_review(review_path, marker, viewer):
            raise
        print("Confirmed the review was posted after a request error.")
        return
    print(f"Posted review: {event} with {len(comments)} inline comment(s).")


EMOJI = {"blocker": "🔴", "warning": "🟡", "suggestion": "💡", "nit": "🟢"}
VERDICTS = {
    "APPROVE": "✅ Approve",
    "REQUEST_CHANGES": "🔄 Request Changes",
    "COMMENT": "💬 Comment Only",
}


def build_summary(findings, pr, event, inline=frozenset(), intended_event=None):
    """Render the review body.

    Findings posted inline get a one-line index entry; findings that could not
    be anchored to the diff carry their full explanation here.
    """
    limit = MAX_BODY_CHARS - BODY_HEADROOM
    text = _render_summary(findings, pr, event, inline, intended_event, include_fixes=True)
    if len(text) > limit:
        text = _render_summary(findings, pr, event, inline, intended_event, include_fixes=False)
    if len(text) > limit:
        note = "\n\n_Summary truncated to fit GitHub's size limit; see inline comments._"
        text = text[:limit - len(note)] + note
    return text


def _render_summary(findings, pr, event, inline, intended_event, include_fixes):
    verdict = VERDICTS[event]
    if intended_event:
        verdict += (f" (would be {VERDICTS[intended_event]}; GitHub does not allow"
                    " authors to approve or request changes on their own PR)")
    lines = [
        "## Android Code Review Summary",
        "",
        f"**PR**: {pr['title']} (#{pr['number']})",
        f"**Author**: @{pr['user']['login']}",
        f"**Verdict**: {verdict}",
        f"**Stats**: {pr['changed_files']} files changed, +{pr['additions']} -{pr['deletions']}",
        "",
    ]

    groups = {severity: [] for severity in SEVERITIES}
    for index, finding in enumerate(findings.get("findings", [])):
        groups[finding["severity"]].append((index, finding))

    for severity in SEVERITIES:
        items = groups[severity]
        if not items:
            continue
        label = {"blocker": "Blockers", "warning": "Warnings",
                 "suggestion": "Suggestions", "nit": "Nits"}[severity]
        lines.append(f"### {EMOJI[severity]} {label} ({len(items)})")
        for index, item in items:
            location = item["file"]
            if item["line"]:
                location += f":{item['line']} ({item.get('side', 'RIGHT')})"
            lines.append(f"- **{location}** — {item['title']}")
            if index in inline:
                continue
            if item.get("why"):
                lines.append(f"  - {item['why']}")
            if include_fixes and item.get("fix"):
                block = "\n".join(f"    {line}" for line in fenced(item["fix"]).split("\n"))
                lines.append(f"  - Suggested fix\n\n{block}")
        lines.append("")

    if not findings.get("review_complete", True) or findings.get("coverage_notes"):
        lines.extend(["### Review coverage", ""])
        if not findings.get("review_complete", True):
            lines.append("- Partial review")
        lines.extend(f"- {note}" for note in findings.get("coverage_notes", []))
        lines.append("")
    lines.extend(["### ✅ Looks Good", ""])
    looks_good = findings.get("looks_good") or ["No major issues outside the findings above"]
    lines.extend(f"- {note}" for note in looks_good)
    lines.append("")
    lines.append("---")
    lines.append(f"*Reviewed by Mas Ryy (android-code-review v{VERSION})*")

    return "\n".join(lines)


def cmd_fetch_file(pr_url, file_path, expected_head=None):
    """Fetch a single file at the PR's immutable head commit."""
    owner, repo, pr_number = parse_pr_url(pr_url)
    pr = api_request(f"/repos/{owner}/{repo}/pulls/{pr_number}")
    head = pr["head"]
    sha = head["sha"]
    if expected_head is not None and sha != expected_head:
        raise ReviewError("PR head changed. Fetch the PR and review it again.")
    source = head.get("repo")
    if not source:
        raise ReviewError("The PR source repository is unavailable.")

    path = f"/repos/{source['full_name']}/contents/{quote(file_path)}?{urlencode({'ref': sha})}"
    content = api_request(path)
    if not isinstance(content, dict) or content.get("type") != "file":
        raise ReviewError(f"Expected a file at {file_path}")
    try:
        if content.get("encoding") == "base64":
            print(base64.b64decode(content["content"]).decode("utf-8"))
        else:
            print(api_request(path, accept="application/vnd.github.raw+json"))
    except UnicodeDecodeError as error:
        raise ReviewError(f"File is not UTF-8 text: {file_path}") from error


def cmd_search(pr_url, query):
    """Search for code usages/callers in the repo via GitHub code search API."""
    owner, repo, _ = parse_pr_url(pr_url)
    search_query = f"{query} repo:{owner}/{repo}"
    result = api_request(f"/search/code?q={quote(search_query)}&per_page=20",
                         accept="application/vnd.github.v3.text-match+json")
    items = result.get("items", [])
    output = []
    for item in items:
        entry = {"path": item["path"], "url": item["html_url"]}
        matches = item.get("text_matches", [])
        if matches:
            entry["fragments"] = [m["fragment"] for m in matches[:3]]
        output.append(entry)
    print(json.dumps({"scope": "default_branch", "incomplete_results": result.get("incomplete_results", False),
                      "total": result.get("total_count", 0), "results": output}, indent=2))


if __name__ == "__main__":
    try:
        if len(sys.argv) < 3:
            print(__doc__)
            sys.exit(1)

        cmd = sys.argv[1]
        if cmd == "fetch":
            cmd_fetch(sys.argv[2])
        elif cmd == "post":
            if len(sys.argv) < 4:
                print("Usage: review_pr.py post <pr_url> <findings.json>", file=sys.stderr)
                sys.exit(1)
            cmd_post(sys.argv[2], sys.argv[3])
        elif cmd == "fetch-file":
            if len(sys.argv) < 4:
                print("Usage: review_pr.py fetch-file <pr_url> <file_path> [head_sha]", file=sys.stderr)
                sys.exit(1)
            cmd_fetch_file(sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else None)
        elif cmd == "search":
            if len(sys.argv) < 4:
                print("Usage: review_pr.py search <pr_url> <query>", file=sys.stderr)
                sys.exit(1)
            cmd_search(sys.argv[2], sys.argv[3])
        else:
            print(f"Unknown command: {cmd}", file=sys.stderr)
            sys.exit(1)
    except ReviewError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
