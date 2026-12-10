"""Tests for scripts/review_pr.py"""

import io
import json
import os
import time
import unittest
from email.message import Message
from unittest.mock import MagicMock, mock_open, patch
from urllib.error import HTTPError, URLError

import scripts.review_pr as review_pr
from scripts.review_pr import (
    ApiError,
    ReviewError,
    _check_rate_limit,
    _update_rate_limit,
    api_request,
    build_summary,
    cmd_post,
    cmd_search,
    diff_from_files,
    fenced,
    fetch_diff,
    find_nearest_valid_line,
    get_token,
    parse_diff_lines,
    parse_pr_url,
)

SAMPLE_DIFF = """\
diff --git a/app/src/main/java/com/example/Foo.kt b/app/src/main/java/com/example/Foo.kt
--- a/app/src/main/java/com/example/Foo.kt
+++ b/app/src/main/java/com/example/Foo.kt
@@ -10,4 +10,5 @@ class Foo {
     val x = 1
+    val y = 2
+    val z = 3
     val w = 4
-    val old = 5
     val end = 6
"""

SAMPLE_MULTI_FILE_DIFF = """\
diff --git a/A.kt b/A.kt
--- a/A.kt
+++ b/A.kt
@@ -1,2 +1,3 @@
 line1
+added
 line3
diff --git a/B.kt b/B.kt
--- a/B.kt
+++ b/B.kt
@@ -5,2 +5,3 @@
 old
+new
 end
"""


class TestParseUrl(unittest.TestCase):
    def test_valid_url(self):
        owner, repo, num = parse_pr_url("https://github.com/user/repo/pull/42")
        self.assertEqual(owner, "user")
        self.assertEqual(repo, "repo")
        self.assertEqual(num, 42)

    def test_invalid_url(self):
        with self.assertRaises(ReviewError):
            parse_pr_url("https://gitlab.com/user/repo/pull/1")

    def test_not_a_url(self):
        with self.assertRaises(ReviewError):
            parse_pr_url("not-a-url")

    def test_missing_pr_number(self):
        with self.assertRaises(ReviewError):
            parse_pr_url("https://github.com/user/repo/pull/")


class TestGetToken(unittest.TestCase):
    def setUp(self):
        review_pr._token_cache = None

    def tearDown(self):
        review_pr._token_cache = None

    @patch.dict(os.environ, {"GITHUB_TOKEN": "test-token"})
    def test_from_env(self):
        self.assertEqual(get_token(), "test-token")

    @patch.dict(os.environ, {}, clear=True)
    @patch("subprocess.run", side_effect=FileNotFoundError)
    def test_no_token_raises(self, _mock_run):
        # Also clear GITHUB_TOKEN if present
        os.environ.pop("GITHUB_TOKEN", None)
        with self.assertRaises(ReviewError) as ctx:
            get_token()
        self.assertIn("No GITHUB_TOKEN", str(ctx.exception))

    @patch.dict(os.environ, {"GITHUB_TOKEN": "cached"})
    def test_caches_token(self):
        get_token()
        self.assertEqual(review_pr._token_cache, "cached")
        # Second call uses cache
        self.assertEqual(get_token(), "cached")


class TestParseDiffLines(unittest.TestCase):
    def test_single_file(self):
        result = parse_diff_lines(SAMPLE_DIFF)
        self.assertIn("app/src/main/java/com/example/Foo.kt", result)
        entry = result["app/src/main/java/com/example/Foo.kt"]
        self.assertEqual(entry["LEFT"], {10, 11, 12, 13})
        self.assertEqual(entry["RIGHT"], {10, 11, 12, 13, 14})

    def test_multi_file(self):
        result = parse_diff_lines(SAMPLE_MULTI_FILE_DIFF)
        self.assertEqual(result["A.kt"]["RIGHT"], {1, 2, 3})
        self.assertEqual(result["B.kt"]["RIGHT"], {5, 6, 7})

    def test_empty_diff(self):
        self.assertEqual(parse_diff_lines(""), {})

    def test_metadata_and_marker_like_code(self):
        diff = (
            "diff --git a/A.kt b/A.kt\n"
            "index abc..def 100644\n"
            "--- a/A.kt\n+++ b/A.kt\n"
            "@@ -10 +10 @@\n----old\n+++new\n"
        )
        self.assertEqual(parse_diff_lines(diff), {"A.kt": {"LEFT": {10}, "RIGHT": {10}}})

    def test_removed_file(self):
        diff = "--- a/A.kt\n+++ /dev/null\n@@ -3 +0,0 @@\n-old\n"
        self.assertEqual(parse_diff_lines(diff), {"A.kt": {"LEFT": {3}, "RIGHT": set()}})


class TestFindNearestValidLine(unittest.TestCase):
    def test_exact_match(self):
        self.assertEqual(find_nearest_valid_line([10, 11, 12], 11), 11)

    def test_snap_to_nearest(self):
        self.assertEqual(find_nearest_valid_line([10, 11, 20], 13), 11)

    def test_tie_prefers_lower_line(self):
        self.assertEqual(find_nearest_valid_line([10, 14], 12), 10)

    def test_within_max_distance(self):
        self.assertEqual(find_nearest_valid_line([100], 120), 100)

    def test_beyond_max_distance(self):
        self.assertIsNone(find_nearest_valid_line([100], 121))

    def test_empty(self):
        self.assertIsNone(find_nearest_valid_line([], 10))


class TestFenced(unittest.TestCase):
    def test_plain_code_uses_three_backticks(self):
        self.assertEqual(fenced("val x = 1"), "```kotlin\nval x = 1\n```")

    def test_fence_outgrows_backticks_in_code(self):
        block = fenced("```\nx\n```")
        self.assertTrue(block.startswith("````kotlin\n"))
        self.assertTrue(block.endswith("\n````"))


class TestLargeDiffFallback(unittest.TestCase):
    FILES = [
        {"filename": "A.kt", "status": "modified", "additions": 1, "deletions": 0,
         "patch": "@@ -1,2 +1,3 @@\n line1\n+added\n line3"},
        {"filename": "New.kt", "status": "added", "additions": 1, "deletions": 0,
         "patch": "@@ -0,0 +1 @@\n+fresh"},
        {"filename": "Gone.kt", "status": "removed", "additions": 0, "deletions": 1,
         "patch": "@@ -1 +0,0 @@\n-old"},
        {"filename": "dir/Renamed B.kt", "previous_filename": "dir/Old B.kt",
         "status": "renamed", "additions": 1, "deletions": 1,
         "patch": "@@ -4 +4 @@\n-a\n+b"},
        {"filename": "Huge.kt", "status": "modified", "additions": 9000, "deletions": 0},
        {"filename": "logo.png", "status": "added", "additions": 0, "deletions": 0},
    ]

    def test_rebuilt_diff_parses_like_a_real_diff(self):
        diff, missing = diff_from_files(self.FILES)
        counts = {}
        valid = parse_diff_lines(diff, counts)
        self.assertEqual(valid["A.kt"]["RIGHT"], {1, 2, 3})
        self.assertEqual(valid["New.kt"], {"LEFT": set(), "RIGHT": {1}})
        self.assertEqual(valid["Gone.kt"], {"LEFT": {1}, "RIGHT": set()})
        self.assertEqual(valid["dir/Renamed B.kt"], {"LEFT": {4}, "RIGHT": {4}})
        self.assertEqual(counts, {"additions": 3, "deletions": 2})
        self.assertEqual(missing, ["Huge.kt"])

    @patch("scripts.review_pr.api_request")
    def test_fetch_diff_falls_back_on_406(self, api):
        api.side_effect = ApiError(406, '{"code":"too_large"}')
        with patch("sys.stderr", new_callable=io.StringIO):
            diff, source, missing = fetch_diff("/repos/o/r/pulls/1", lambda: self.FILES)
        self.assertEqual(source, "file_patches")
        self.assertIn("+++ b/A.kt", diff)
        self.assertEqual(missing, ["Huge.kt"])

    @patch("scripts.review_pr.api_request", side_effect=ApiError(404, "missing"))
    def test_fetch_diff_raises_other_errors(self, _api):
        with self.assertRaisesRegex(ReviewError, "API error 404"):
            fetch_diff("/repos/o/r/pulls/1", lambda: self.FILES)


class TestRateLimit(unittest.TestCase):
    def setUp(self):
        review_pr._rate_limit_remaining = None
        review_pr._rate_limit_reset = None

    def tearDown(self):
        review_pr._rate_limit_remaining = None
        review_pr._rate_limit_reset = None

    def test_update_from_headers(self):
        headers = {"X-RateLimit-Remaining": "42", "X-RateLimit-Reset": "1700000000"}
        _update_rate_limit(headers)
        self.assertEqual(review_pr._rate_limit_remaining, 42)
        self.assertEqual(review_pr._rate_limit_reset, 1700000000)

    def test_update_ignores_missing_headers(self):
        _update_rate_limit({})
        self.assertIsNone(review_pr._rate_limit_remaining)

    @patch("time.sleep")
    def test_check_sleeps_when_exhausted(self, mock_sleep):
        review_pr._rate_limit_remaining = 1
        review_pr._rate_limit_reset = time.time() + 5
        _check_rate_limit()
        mock_sleep.assert_called_once()
        delay = mock_sleep.call_args[0][0]
        self.assertGreater(delay, 4)

    @patch("time.sleep")
    def test_check_no_sleep_when_remaining(self, mock_sleep):
        review_pr._rate_limit_remaining = 100
        review_pr._rate_limit_reset = time.time() + 60
        _check_rate_limit()
        mock_sleep.assert_not_called()


class TestApiRequest(unittest.TestCase):
    def setUp(self):
        review_pr._token_cache = "fake-token"
        review_pr._rate_limit_remaining = None
        review_pr._rate_limit_reset = None

    def tearDown(self):
        review_pr._token_cache = None

    @staticmethod
    def _headers(**kwargs):
        """Build an email.message.Message with the given key-value pairs."""
        m = Message()
        for k, v in kwargs.items():
            m[k] = v
        return m

    @patch("urllib.request.urlopen")
    def test_success_json(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"ok": true}'
        mock_resp.headers = {}
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_resp

        result = api_request("/test")
        self.assertEqual(result, {"ok": True})

    @patch("urllib.request.urlopen")
    def test_success_diff(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"diff --git a/f b/f"
        mock_resp.headers = {}
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_resp

        result = api_request("/test", accept="application/vnd.github.v3.diff")
        self.assertEqual(result, "diff --git a/f b/f")

    @patch("time.sleep")
    @patch("urllib.request.urlopen")
    def test_retries_on_502(self, mock_urlopen, mock_sleep):
        error = HTTPError("url", 502, "Bad Gateway", self._headers(), io.BytesIO(b""))
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"ok": true}'
        mock_resp.headers = {}
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.side_effect = [error, mock_resp]

        result = api_request("/test")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(mock_urlopen.call_count, 2)

    @patch("time.sleep")
    @patch("urllib.request.urlopen")
    def test_retries_on_429_with_retry_after(self, mock_urlopen, mock_sleep):
        hdrs = self._headers(**{"Retry-After": "3"})
        error = HTTPError("url", 429, "Rate Limited", hdrs, io.BytesIO(b""))
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"{}"
        mock_resp.headers = {}
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.side_effect = [error, mock_resp]

        api_request("/test")
        mock_sleep.assert_called_with(3)

    @patch("time.sleep")
    @patch("urllib.request.urlopen")
    def test_retries_on_403_secondary_rate_limit(self, mock_urlopen, mock_sleep):
        hdrs = self._headers(**{"Retry-After": "5"})
        error = HTTPError(
            "url", 403, "Forbidden", hdrs, io.BytesIO(b"secondary rate limit")
        )
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"{}"
        mock_resp.headers = {}
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.side_effect = [error, mock_resp]

        api_request("/test")
        mock_sleep.assert_called_with(5)

    @patch("urllib.request.urlopen")
    def test_403_without_retry_after_raises(self, mock_urlopen):
        error = HTTPError(
            "url", 403, "Forbidden", self._headers(), io.BytesIO(b"forbidden")
        )
        mock_urlopen.side_effect = error

        with self.assertRaises(ReviewError) as ctx:
            api_request("/test", max_retries=1)
        self.assertIn("403", str(ctx.exception))

    @patch("time.sleep")
    @patch("urllib.request.urlopen")
    def test_retries_on_network_error(self, mock_urlopen, mock_sleep):
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"{}"
        mock_resp.headers = {}
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.side_effect = [URLError("DNS failed"), mock_resp]

        result = api_request("/test")
        self.assertEqual(result, {})

    @patch("time.sleep")
    @patch("urllib.request.urlopen")
    def test_network_error_exhausts_retries(self, mock_urlopen, mock_sleep):
        mock_urlopen.side_effect = URLError("timeout")

        with self.assertRaises(ReviewError) as ctx:
            api_request("/test", max_retries=2)
        self.assertIn("Network error", str(ctx.exception))
        self.assertEqual(mock_urlopen.call_count, 2)

    @patch("urllib.request.urlopen")
    def test_404_raises_immediately(self, mock_urlopen):
        error = HTTPError(
            "url", 404, "Not Found", self._headers(), io.BytesIO(b"not found")
        )
        mock_urlopen.side_effect = error

        with self.assertRaises(ReviewError) as ctx:
            api_request("/test")
        self.assertIn("404", str(ctx.exception))
        self.assertEqual(mock_urlopen.call_count, 1)


class TestBuildSummary(unittest.TestCase):
    def _pr(self):
        return {
            "title": "Fix login",
            "number": 99,
            "user": {"login": "dev"},
            "changed_files": 3,
            "additions": 20,
            "deletions": 5,
        }

    def test_approve_no_findings(self):
        findings = {"findings": [], "looks_good": ["Clean code"]}
        summary = build_summary(findings, self._pr(), "APPROVE")
        self.assertIn("✅ Approve", summary)
        self.assertIn("Clean code", summary)
        self.assertNotIn("Blockers", summary)

    def test_request_changes_with_blocker(self):
        findings = {
            "findings": [
                {"file": "A.kt", "line": 10, "severity": "blocker", "title": "ANR risk"}
            ],
            "looks_good": ["Good naming"],
        }
        summary = build_summary(findings, self._pr(), "REQUEST_CHANGES")
        self.assertIn("🔄 Request Changes", summary)
        self.assertIn("🔴 Blockers (1)", summary)
        self.assertIn("ANR risk", summary)

    def test_groups_by_severity(self):
        findings = {
            "findings": [
                {"file": "A.kt", "line": 1, "severity": "blocker", "title": "b1"},
                {"file": "A.kt", "line": 2, "severity": "warning", "title": "w1"},
                {"file": "A.kt", "line": 3, "severity": "suggestion", "title": "s1"},
                {"file": "A.kt", "line": 4, "severity": "nit", "title": "n1"},
            ],
            "looks_good": ["ok"],
        }
        summary = build_summary(findings, self._pr(), "REQUEST_CHANGES")
        self.assertIn("🔴 Blockers (1)", summary)
        self.assertIn("🟡 Warnings (1)", summary)
        self.assertIn("💡 Suggestions (1)", summary)
        self.assertIn("🟢 Nits (1)", summary)

    def test_omits_empty_sections(self):
        findings = {
            "findings": [
                {"file": "A.kt", "line": 1, "severity": "nit", "title": "style"}
            ],
            "looks_good": ["ok"],
        }
        summary = build_summary(findings, self._pr(), "COMMENT")
        self.assertNotIn("Blockers", summary)
        self.assertNotIn("Warnings", summary)
        self.assertIn("🟢 Nits (1)", summary)

    def test_looks_good_has_default_when_missing(self):
        summary = build_summary({"findings": []}, self._pr(), "APPROVE")
        self.assertIn("### ✅ Looks Good\n\n- No major issues outside the findings above", summary)

    def test_body_stays_within_github_limit(self):
        findings = {"findings": [
            {"file": "A.kt", "line": 0, "severity": "warning", "title": "t",
             "why": "w" * 600, "fix": "val x = 1\n" * 40}
            for _ in range(200)
        ]}
        summary = build_summary(findings, self._pr(), "REQUEST_CHANGES")
        self.assertLessEqual(len(summary), review_pr.MAX_BODY_CHARS - review_pr.BODY_HEADROOM)
        self.assertIn("truncated", summary)

    def test_version_in_footer(self):
        findings = {"findings": [], "looks_good": ["ok"]}
        summary = build_summary(findings, self._pr(), "APPROVE")
        self.assertIn(f"v{review_pr.VERSION}", summary)


class TestVerdictLogic(unittest.TestCase):
    """Test the verdict determination logic from cmd_post (extracted)."""

    def _verdict(self, severities):
        if any(s in ("blocker", "warning") for s in severities):
            return "REQUEST_CHANGES"
        elif severities:
            return "COMMENT"
        return "APPROVE"

    def test_approve_empty(self):
        self.assertEqual(self._verdict([]), "APPROVE")

    def test_request_changes_blocker(self):
        self.assertEqual(self._verdict(["blocker"]), "REQUEST_CHANGES")

    def test_request_changes_warning(self):
        self.assertEqual(self._verdict(["warning"]), "REQUEST_CHANGES")

    def test_comment_suggestions_only(self):
        self.assertEqual(self._verdict(["suggestion", "nit"]), "COMMENT")

    def test_request_changes_mixed(self):
        self.assertEqual(
            self._verdict(["nit", "warning", "suggestion"]), "REQUEST_CHANGES"
        )


class TestVerdictOverride(unittest.TestCase):
    """REVIEW_EVENT lets a run report findings without entering a blocking state."""

    def _cmd_post_event(self, severities, override=None):
        """Run cmd_post far enough to capture the review event it would send."""
        findings = {
            "head_sha": "a" * 40,
            "base_sha": "b" * 40,
            "review_complete": True,
            "findings": [
                {"file": "A.kt", "line": 2, "severity": s, "title": "t", "why": "impact"}
                for s in severities
            ],
            "looks_good": ["ok"],
        }
        sent = []
        diff = SAMPLE_MULTI_FILE_DIFF

        def fake_api(path, method="GET", body=None, accept=None, max_retries=3):
            if accept and "diff" in accept:
                return diff
            if method == "POST" and path.endswith("/reviews"):
                sent.append(body["event"])
                return {}
            if "/reviews?" in path:
                return []
            if path == "/user":
                return {"id": 1}
            return {
                "title": "T", "number": 1, "user": {"login": "dev", "id": 2},
                "head": {"sha": "a" * 40}, "base": {"sha": "b" * 40},
                "changed_files": 1, "additions": 1, "deletions": 0,
            }

        env = {"REVIEW_EVENT": override} if override is not None else {}
        with patch("scripts.review_pr.api_request", side_effect=fake_api), \
             patch.dict(os.environ, env, clear=False), \
             patch("builtins.open", mock_open(read_data=json.dumps(findings))), \
             patch("sys.stdout", new_callable=io.StringIO):
            if override is None:
                os.environ.pop("REVIEW_EVENT", None)
            cmd_post("https://github.com/u/r/pull/1", "findings.json")
        return sent[0]

    def test_default_warning_still_blocks(self):
        self.assertEqual(self._cmd_post_event(["warning"]), "REQUEST_CHANGES")

    def test_override_demotes_warning_to_comment(self):
        self.assertEqual(
            self._cmd_post_event(["warning"], override="COMMENT"), "COMMENT"
        )

    def test_override_is_case_insensitive(self):
        self.assertEqual(
            self._cmd_post_event(["warning"], override="comment"), "COMMENT"
        )

    def test_override_can_force_approve(self):
        self.assertEqual(self._cmd_post_event([], override="APPROVE"), "APPROVE")

    def test_invalid_override_raises(self):
        with self.assertRaises(ReviewError):
            self._cmd_post_event(["warning"], override="LGTM")


class TestPublication(unittest.TestCase):
    def setUp(self):
        self.head = "a" * 40
        self.base = "b" * 40
        self.url = "https://github.com/u/r/pull/1"
        self.pr = {
            "head": {"sha": self.head}, "base": {"sha": self.base},
            "title": "T", "number": 1, "user": {"login": "dev", "id": 2},
            "changed_files": 1, "additions": 1, "deletions": 0,
        }
        self.findings = {
            "head_sha": self.head, "base_sha": self.base, "review_complete": True,
            "findings": [],
        }

    def post(self, api):
        with patch("scripts.review_pr.api_request", side_effect=api), \
             patch.dict(os.environ, {"REVIEW_EVENT": ""}), \
             patch("builtins.open", mock_open(read_data=json.dumps(self.findings))), \
             patch("sys.stdout", new_callable=io.StringIO):
            cmd_post(self.url, "findings.json")

    def test_invalid_findings_stop_before_api_calls(self):
        self.findings = {}
        api = MagicMock()
        with self.assertRaises(ReviewError):
            self.post(api)
        api.assert_not_called()

    def test_rejects_stale_revision_before_post(self):
        self.pr["head"] = {"sha": "c" * 40}
        api = MagicMock(return_value=self.pr)
        with self.assertRaisesRegex(ReviewError, "older PR revision"):
            self.post(api)
        self.assertEqual(api.call_count, 1)

    def test_rejects_revision_changed_while_preparing_review(self):
        updated = {**self.pr, "base": {"sha": "c" * 40}}
        api = MagicMock(side_effect=[self.pr, SAMPLE_MULTI_FILE_DIFF, {"id": 1}, [], updated])
        with self.assertRaisesRegex(ReviewError, "revision changed"):
            self.post(api)
        self.assertFalse(any(call.kwargs.get("method") == "POST" for call in api.call_args_list))

    def test_partial_review_and_outside_line_go_in_single_post(self):
        self.findings.update(review_complete=False, findings=[
            {"file": "A.kt", "line": 2, "side": "RIGHT", "severity": "warning",
             "title": "Inline issue", "why": "Inline impact"},
            {"file": "A.kt", "line": 99, "side": "LEFT", "severity": "warning",
             "title": "Outside diff", "why": "Summary impact"},
        ])
        api = MagicMock(side_effect=[self.pr, SAMPLE_MULTI_FILE_DIFF, {"id": 1}, [], self.pr, {}])
        self.post(api)
        writes = [call.kwargs["body"] for call in api.call_args_list if call.kwargs.get("method") == "POST"]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["event"], "COMMENT")
        self.assertEqual(writes[0]["commit_id"], self.head)
        self.assertEqual(len(writes[0]["comments"]), 1)
        self.assertIn("Summary impact", writes[0]["body"])
        # Inline findings are indexed in the body, not repeated in full.
        self.assertIn("Inline issue", writes[0]["body"])
        self.assertNotIn("Inline impact", writes[0]["body"])

    def fake_api(self, viewer={"id": 1}, reviews=None, posted=None):
        def api(path, method="GET", body=None, accept=None):
            if method == "POST":
                posted.append(body)
                return {}
            if path == "/user":
                if isinstance(viewer, Exception):
                    raise viewer
                return viewer
            if "/reviews?" in path:
                return reviews or []
            if accept:
                return SAMPLE_DIFF
            return self.pr
        return api

    def test_near_miss_line_snaps_on_same_side(self):
        self.findings["findings"] = [
            {"file": "app/src/main/java/com/example/Foo.kt", "line": 16, "severity": "nit",
             "title": "Snap me", "why": "w"},
            {"file": "app/src/main/java/com/example/Foo.kt", "line": 40, "side": "LEFT",
             "severity": "nit", "title": "Too far", "why": "far away"},
        ]
        posted = []
        with patch("sys.stderr", new_callable=io.StringIO):
            self.post(self.fake_api(posted=posted))
        comments = posted[0]["comments"]
        self.assertEqual([(c["line"], c["side"]) for c in comments], [(14, "RIGHT")])
        self.assertIn("Reported at line 16", comments[0]["body"])
        self.assertIn("far away", posted[0]["body"])

    def test_own_pr_is_posted_as_comment(self):
        self.findings["findings"] = [
            {"file": "A.kt", "line": 0, "severity": "blocker", "title": "t", "why": "w"},
        ]
        posted = []
        with patch("sys.stderr", new_callable=io.StringIO):
            self.post(self.fake_api(viewer={"id": 2}, posted=posted))
        self.assertEqual(posted[0]["event"], "COMMENT")
        self.assertIn("would be 🔄 Request Changes", posted[0]["body"])

    def test_unknown_viewer_still_posts_and_detects_duplicates(self):
        posted = []
        app_token = ApiError(403, "Resource not accessible by integration")
        with patch("sys.stderr", new_callable=io.StringIO):
            self.post(self.fake_api(viewer=app_token, posted=posted))
            self.post(self.fake_api(viewer=app_token, posted=posted,
                                    reviews=[{"body": posted[0]["body"], "user": {"id": 9}}]))
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["event"], "APPROVE")

    def test_lost_response_and_rerun_detect_existing_review(self):
        posted = []

        def api(path, method="GET", body=None, accept=None):
            if method == "POST":
                posted.append({"body": body["body"], "user": {"id": 7}})
                raise ReviewError("Network error")
            if path == "/user":
                return {"id": 7}
            if "/reviews?" in path:
                return posted
            if accept:
                return SAMPLE_MULTI_FILE_DIFF
            return self.pr

        self.post(api)
        self.post(api)
        self.assertEqual(len(posted), 1)

    @patch("urllib.request.urlopen", side_effect=URLError("response lost"))
    @patch("scripts.review_pr.get_token", return_value="fake-token")
    def test_post_is_never_retried_by_transport(self, _token, urlopen):
        with self.assertRaises(ReviewError):
            api_request("/test", method="POST", body={"body": "review"})
        urlopen.assert_called_once()

    @patch("scripts.review_pr.api_request")
    def test_fetch_file_uses_fork_and_exact_sha(self, api):
        api.side_effect = [
            {"head": {"sha": self.head, "repo": {"full_name": "fork/r"}}},
            {"type": "file", "encoding": "base64", "content": "aGVsbG8="},
        ]
        with patch("sys.stdout", new_callable=io.StringIO) as stdout:
            review_pr.cmd_fetch_file(self.url, "dir/A #.kt", self.head)
        self.assertEqual(stdout.getvalue(), "hello\n")
        api.assert_called_with(f"/repos/fork/r/contents/dir/A%20%23.kt?ref={self.head}")


class TestCmdSearch(unittest.TestCase):
    def setUp(self):
        review_pr._token_cache = "fake-token"
        review_pr._rate_limit_remaining = None
        review_pr._rate_limit_reset = None

    def tearDown(self):
        review_pr._token_cache = None

    @patch("scripts.review_pr.api_request")
    def test_search_returns_results(self, mock_api):
        mock_api.return_value = {
            "total_count": 2,
            "items": [
                {
                    "path": "app/src/main/java/com/example/Caller.kt",
                    "html_url": "https://github.com/user/repo/blob/main/Caller.kt",
                    "text_matches": [{"fragment": "repository.login(creds)"}],
                },
                {
                    "path": "app/src/test/java/com/example/CallerTest.kt",
                    "html_url": "https://github.com/user/repo/blob/main/CallerTest.kt",
                    "text_matches": [],
                },
            ],
        }
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            cmd_search("https://github.com/user/repo/pull/1", "login")

        import json
        output = json.loads(buf.getvalue())
        self.assertEqual(output["scope"], "default_branch")
        self.assertEqual(output["total"], 2)
        self.assertEqual(len(output["results"]), 2)
        self.assertEqual(output["results"][0]["path"], "app/src/main/java/com/example/Caller.kt")
        self.assertEqual(output["results"][0]["fragments"], ["repository.login(creds)"])
        self.assertNotIn("fragments", output["results"][1])

    @patch("scripts.review_pr.api_request")
    def test_search_empty_results(self, mock_api):
        mock_api.return_value = {"total_count": 0, "items": []}
        import io
        from contextlib import redirect_stdout
        import json

        buf = io.StringIO()
        with redirect_stdout(buf):
            cmd_search("https://github.com/user/repo/pull/1", "nonExistentSymbol")

        output = json.loads(buf.getvalue())
        self.assertEqual(output["total"], 0)
        self.assertEqual(output["results"], [])


if __name__ == "__main__":
    unittest.main()
