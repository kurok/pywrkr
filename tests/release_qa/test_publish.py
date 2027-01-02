"""Exercise the write boundary without GitHub credentials or live wiki mutations."""

import hashlib
import subprocess
from pathlib import Path

import publish
import pytest

VERSION = "10.2.3"
ASSETS = Path(f"assets/qa-{VERSION}")
PAGE = f"QA-{VERSION}.md"


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args], text=True)


@pytest.fixture
def staging(tmp_path):
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    git(wiki, "init", "-q", "-b", "master")
    git(wiki, "config", "user.name", "Test")
    git(wiki, "config", "user.email", "qa@example.invalid")
    for path in ["Home.md", "_Sidebar.md"]:
        (wiki / path).write_text("Existing documentation\n")
    git(wiki, "add", ".")
    git(wiki, "commit", "-qm", "initial")
    report = tmp_path / "publication"
    (report / ASSETS).mkdir(parents=True)
    for name in [
        "percentiles-390.png",
        "percentiles-1372.png",
        "orders.png",
        "steps-left.png",
        "steps-right.png",
        "audit.json",
    ]:
        (report / ASSETS / name).write_bytes(b"asset")
    archive = f"pywrkr-{VERSION}-qa.zip"
    (report / archive).write_bytes(b"evidence")
    digest = hashlib.sha256(b"evidence").hexdigest()
    (report / PAGE).write_text(f"# pywrkr {VERSION} QA report\n{archive}\n{digest}\n")
    return wiki, report


def test_idempotent_wiki_commit_and_release_link(staging):
    wiki, report = staging
    (report / "private.log").write_text("not for publication")
    (wiki / "notes.txt").write_text("unrelated")
    for _ in range(2):
        publish.prepare_wiki(wiki, report, VERSION)
        publish.commit_wiki(wiki, VERSION)
    assert git(wiki, "rev-list", "--count", "HEAD").strip() == "2"
    assert "notes.txt" not in git(wiki, "ls-files")
    assert not (wiki / "private.log").exists()
    assert publish.MARKER in (wiki / PAGE).read_text()
    for path in ["Home.md", "_Sidebar.md"]:
        text = (wiki / path).read_text()
        assert text.startswith("Existing documentation\n") and text.count("(Release-QA)") == 1
    assert (wiki / "Release-QA.md").read_text().count(f"(QA-{VERSION})") == 1
    notes = publish.release_notes("Handwritten notes.\n", VERSION)
    assert notes.startswith("Handwritten notes.\n")
    assert notes.count(f"/wiki/QA-{VERSION}") == 1
    assert publish.release_notes(notes, VERSION) == notes


def test_no_overwrite_of_curated_page_or_missing_evidence(staging):
    wiki, report = staging
    (wiki / PAGE).write_text("# Edited by a maintainer")
    with pytest.raises(ValueError, match="curated"):
        publish.prepare_wiki(wiki, report, VERSION)
    (wiki / PAGE).unlink()
    (report / ASSETS / "orders.png").unlink()
    with pytest.raises(ValueError, match="assets"):
        publish.prepare_wiki(wiki, report, VERSION)


def test_wiki_symlink_cannot_redirect_writes(staging):
    wiki, report = staging
    outside = wiki.parent / "outside"
    outside.mkdir()
    (wiki / "assets").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        publish.prepare_wiki(wiki, report, VERSION)
    assert not list(outside.iterdir())


def test_full_publish_retries_after_push_without_duplicate_assets(staging, monkeypatch):
    """Use a real local bare remote. Only the release API and HTTP reads are simulated."""
    wiki, report = staging
    base = wiki.parent
    remote = base / "remote.git"
    git(base, "clone", "-q", "--bare", str(wiki), str(remote))
    monkeypatch.setattr(publish, "REPO", "example/project")
    original_git = publish.git
    real_run = publish.subprocess.run
    state = {"body": "Release body", "assets": []}
    attempts = []

    def intercept_git(root, *args):
        if args[0] == "clone":
            args = (*args[:-2], str(remote), args[-1])
        original_git(root, *args)

    def mock_cli(args, **kwargs):
        if args[0] != "gh":
            return real_run(args, **kwargs)
        if args[1:3] == ["release", "upload"]:
            archive = Path(args[4])
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            state["assets"].append({"name": archive.name, "digest": "sha256:" + digest})
        elif args[1:3] == ["release", "edit"]:
            assert attempts and attempts[-1] == "verified"
            state["body"] = kwargs["input"]
        else:
            pytest.fail(f"Unexpected GitHub command {args}")
        return subprocess.CompletedProcess(args, 0)

    def verify(root, version):
        assert state["assets"][0]["name"] in (root / PAGE).read_text()
        assert "QA report" in git(remote, "show", f"master:{PAGE}")
        if not attempts:
            attempts.append("failed")
            raise RuntimeError("simulated outage")
        attempts.append("verified")

    monkeypatch.setattr(publish, "git", intercept_git)
    monkeypatch.setattr(publish, "release", lambda tag: state)
    monkeypatch.setattr(publish.subprocess, "run", mock_cli)
    monkeypatch.setattr(publish, "check_public", verify)
    for i in range(3):
        work = base / f"work-{i}"
        work.mkdir()
        if i == 0:
            with pytest.raises(RuntimeError, match="outage"):
                publish.publish(f"v{VERSION}", report, work)
            assert state["body"] == "Release body"
        else:
            publish.publish(f"v{VERSION}", report, work)
    assert len(state["assets"]) == 1
    assert state["body"].count(f"/wiki/QA-{VERSION}") == 1
    assert git(remote, "rev-list", "--count", "master").strip() == "2"
