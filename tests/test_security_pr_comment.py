"""PR comment hardening (#502): who may be edited, and inert export errors."""

from __future__ import annotations

import io
import re
import runpy
import urllib.error
from pathlib import Path

import pytest
import yaml

from pywrkr import ci

REPO_ROOT = Path(__file__).resolve().parent.parent
BOT = "github-actions[bot]"
MARKER = ci.COMMENT_MARKER


class Api:
    """Records calls; answers GETs from a list and ``/user`` from *user*."""

    def __init__(self, comments=None, user=None, patch_error=None):
        self.comments = comments if comments is not None else []
        self.user = user
        self.patch_error = patch_error
        self.calls: list[tuple[str, str, object]] = []

    def __call__(self, method, url, token, payload=None):
        self.calls.append((method, url, payload))
        if method == "GET" and url.endswith("/user"):
            if isinstance(self.user, Exception):
                raise self.user
            return self.user
        if method == "GET":
            return self.comments if "page=1" in url else []
        if method == "PATCH" and self.patch_error is not None:
            raise self.patch_error
        return {"id": 42}

    def methods(self):
        return [c[0] for c in self.calls]

    def user_gets(self):
        return [c for c in self.calls if c[0] == "GET" and c[1].endswith("/user")]


def _comment(cid, login, body=None):
    return {
        "id": cid,
        "user": {"login": login},
        "body": MARKER + "\n## x" if body is None else body,
    }


class _ResponseWithCloseError(io.BytesIO):
    def close(self):
        if not self.closed:
            super().close()
            raise RuntimeError("response close failed")


@pytest.fixture(params=[io.BytesIO, _ResponseWithCloseError], ids=["close-ok", "close-error"])
def response_body(request):
    return request.param()


# -- F24: the author check ------------------------------------------------


def test_marker_in_another_users_comment_is_ignored():
    comments = [_comment(1, BOT, MARKER + "\n## Passed"), _comment(2, "mallory", "lol " + MARKER)]
    assert ci.find_marker_comment(comments, author=BOT) == 1


def test_newest_own_comment_wins():
    comments = [_comment(1, BOT), _comment(2, BOT)]
    assert ci.find_marker_comment(comments, author=BOT) == 2


def test_author_compare_is_case_insensitive():
    assert ci.find_marker_comment([_comment(3, "Perf-Bot")], author=" perf-bot ") == 3


@pytest.mark.parametrize(
    "user", [None, "github-actions[bot]", 5, [], {}, {"login": None}, {"login": 7}]
)
def test_comment_without_user_is_ignored(user):
    comments = [{"id": 1, "body": MARKER}, {"id": 2, "user": user, "body": MARKER}]
    if user is not None:
        comments = comments[1:]
    assert ci.find_marker_comment(comments, author=BOT) is None


def test_marker_must_start_the_body():
    quoted = _comment(1, BOT, "see the report below\n" + MARKER)
    assert ci.find_marker_comment([quoted], author=BOT) is None
    assert ci.find_marker_comment([_comment(2, BOT, "\n  " + MARKER + "\nx")], author=BOT) == 2


def test_only_foreign_marker_creates_a_comment():
    api = Api([_comment(2, "mallory", "lol " + MARKER)])
    result = ci.upsert_pr_comment("o/r", 5, "## r", token="t", author=BOT, request=api)
    assert result == "created"
    assert api.methods().count("POST") == 1
    assert "PATCH" not in api.methods()


def test_author_comes_from_the_token_owner():
    api = Api([_comment(1, "perf-bot"), _comment(2, BOT)], user={"login": "perf-bot"})
    assert ci.upsert_pr_comment("o/r", 5, "## r", token="t", request=api) == "updated"
    patch = [c for c in api.calls if c[0] == "PATCH"][0]
    assert patch[1].endswith("/issues/comments/1")


def test_author_falls_back_to_the_actions_bot(response_body):
    error = urllib.error.HTTPError("https://x/user", 403, "Forbidden", {}, response_body)
    with error:
        api = Api([_comment(1, BOT), _comment(2, "mallory")], user=error)
        assert ci.upsert_pr_comment("o/r", 5, "## r", token="t", request=api) == "updated"
        assert error.fp.closed
    patch = [c for c in api.calls if c[0] == "PATCH"][0]
    assert patch[1].endswith("/issues/comments/1")


def test_explicit_author_skips_the_lookup():
    api = Api([_comment(9, "my-app[bot]")])
    assert (
        ci.upsert_pr_comment("o/r", 5, "## r", token="t", author="my-app[bot]", request=api)
        == "updated"
    )
    assert api.user_gets() == []


@pytest.mark.parametrize("answer", [{"login": ""}, {"login": 5}, [], None, "perf-bot"])
def test_resolve_author_rejects_non_string_login(answer):
    api = Api(user=answer)
    assert ci.resolve_comment_author("https://api.github.com", "t", request=api) == BOT


def test_resolve_author_returns_the_login():
    api = Api(user={"login": "perf-bot"})
    assert ci.resolve_comment_author("https://api.github.com/", "t", request=api) == "perf-bot"
    assert api.calls[0][1] == "https://api.github.com/user"


@pytest.mark.parametrize("status", [403, 404, 410])
def test_refused_patch_falls_back_to_post(status, capsys, response_body):
    error = urllib.error.HTTPError(
        "https://api.github.com/repos/o/r/issues/comments/1", status, "refused", {}, response_body
    )
    with error:
        api = Api([_comment(1, BOT)], patch_error=error)
        result = ci.upsert_pr_comment("o/r", 5, "## r", token="t", author=BOT, request=api)
        assert error.fp.closed
    assert result == "created"
    assert api.methods()[-2:] == ["PATCH", "POST"]
    assert f"edit refused ({status})" in capsys.readouterr().err


def test_server_error_on_patch_is_not_swallowed():
    error = urllib.error.HTTPError(
        "https://api.github.com/repos/o/r/issues/comments/1",
        500,
        "refused",
        {},
        io.BytesIO(b"patch response"),
    )
    api = Api([_comment(1, BOT)], patch_error=error)
    with error:
        with pytest.raises(urllib.error.HTTPError) as caught:
            ci.upsert_pr_comment("o/r", 5, "## r", token="t", author=BOT, request=api)
        assert caught.value is error
        assert error.code == 500
        assert error.read() == b"patch response"
    assert "POST" not in api.methods()


def test_marker_is_moved_to_the_start():
    api = Api()
    ci.upsert_pr_comment("o/r", 5, "x\n" + MARKER, token="t", author=BOT, request=api)
    posted = [c for c in api.calls if c[0] == "POST"][0][2]["body"]
    assert posted.startswith(MARKER)


@pytest.mark.parametrize("value", [None, ""])
def test_inline_code_of_nothing_is_n_a(value):
    assert ci._inline_code(value) == "`n/a`"


# -- the action shim --------------------------------------------------------


def _run_shim(monkeypatch, tmp_path, env, data=b"line1\rline2\n", *, error=None):
    summary = tmp_path / "s.md"
    summary.write_bytes(data)
    seen: dict = {}

    def fake(repo, number, body, **kwargs):
        seen.update(body=body, kwargs=kwargs)
        if error is not None:
            raise error
        return "created"

    monkeypatch.setattr(ci, "upsert_pr_comment", fake)
    for key, value in {
        "GITHUB_TOKEN": "t",
        "GITHUB_REPOSITORY": "o/r",
        "PR_NUMBER": "5",
        "SUMMARY_FILE": str(summary),
        **env,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("COMMENT_AUTHOR", raising=False)
    if "COMMENT_AUTHOR" in env:
        monkeypatch.setenv("COMMENT_AUTHOR", env["COMMENT_AUTHOR"])
    module = runpy.run_path(str(REPO_ROOT / "action" / "pr_comment.py"))
    assert module["main"]() == 0
    return seen


def test_pr_comment_closes_the_http_error_it_reports(monkeypatch, tmp_path, capsys, response_body):
    error = urllib.error.HTTPError("https://x/user", 403, "Forbidden", {}, response_body)
    with error:
        _run_shim(monkeypatch, tmp_path, {}, error=error)
        assert error.fp.closed
    assert "could not post the report: HTTP Error 403: Forbidden" in capsys.readouterr().err


def test_pr_comment_drops_a_trailing_newline_from_the_token(monkeypatch, tmp_path):
    """A secret set from a file ends in a newline, which is not part of the token."""
    seen = _run_shim(monkeypatch, tmp_path, {"GITHUB_TOKEN": "t0ken\n"})
    assert seen["kwargs"]["token"] == "t0ken"


def test_pr_comment_passes_comment_author(monkeypatch, tmp_path):
    seen = _run_shim(monkeypatch, tmp_path, {"COMMENT_AUTHOR": " my-app[bot] "})
    assert seen["kwargs"]["author"] == "my-app[bot]"
    seen = _run_shim(monkeypatch, tmp_path, {})
    assert seen["kwargs"]["author"] is None

    action = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
    assert action["inputs"]["comment-author"]["default"] == ""
    step = next(s for s in action["runs"]["steps"] if s["name"] == "Comment on the pull request")
    assert step["env"]["COMMENT_AUTHOR"] == "${{ inputs.comment-author }}"
    assert "inputs." not in step["run"]


def test_pr_comment_keeps_bare_cr(monkeypatch, tmp_path):
    seen = _run_shim(monkeypatch, tmp_path, {}, data=b"a\rb\r\nc\n")
    assert seen["body"] == "a\rb\r\nc\n"


# -- F30: export errors are inert ------------------------------------------


def _export_lines(error, exporter="prometheus", endpoint="http://127.0.0.1:9"):
    results = {"export_errors": [{"exporter": exporter, "endpoint": endpoint, "error": error}]}
    return "\n".join(ci._export_error_lines(results))


def test_export_error_is_inert_markdown():
    text = _export_lines("<b>x</b> [l](https://attacker.invalid/) @org/team")
    assert "`<b>x</b> [l](https://attacker.invalid/) @org/team`" in text
    assert text.count("`") == 6  # exporter, endpoint and error: one span each


@pytest.mark.parametrize("sep", ["\r", "\n", "\r\n"])
def test_export_error_cannot_start_a_new_block(sep):
    text = _export_lines(f"x{sep}{sep}# Injected{sep}{sep}tail")
    assert "\r" not in text
    assert not any(line.startswith("# Injected") for line in text.splitlines())
    assert len(text.splitlines()) == 2  # the leading blank line and the warning


def test_export_error_backticks_and_length():
    text = _export_lines("a`b``c" + "z" * 5000)
    spans = re.findall(r"`([^`]*)`", text)
    assert len(spans) == 3
    error_span = spans[2]
    assert len(error_span) <= 303
    assert error_span.endswith("...")
    assert error_span.startswith("a'b''c")
