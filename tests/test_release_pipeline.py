"""Structural checks on the release pipeline's Python build inputs (#307).

The build job's output is published, unmodified, by a job holding PyPI's
trusted-publishing identity, so whatever resolves the build tool and backend
controls what gets published. These checks keep every such input pinned by
version and hash rather than resolved from the index at release time.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_WORKFLOWS = ["publish.yml", "release.yml"]
# Commands that build the package; each resolves an isolated backend from the
# index unless told otherwise.
BUILD_COMMAND = re.compile(
    r"(-m\s+build|\bpyproject-build|\buv\s+build|\bpipx\s+run\s+build)(\s|$)"
)
REQUIREMENTS = REPO_ROOT / "requirements-build.txt"


def _run_lines(workflow: str) -> list[str]:
    data = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / workflow).read_text())
    lines = []
    for job in data["jobs"].values():
        for step in job.get("steps", []):
            # Join shell continuations, so a flag on the next line counts.
            script = str(step.get("run", "")).replace("\\\n", " ")
            for line in script.splitlines():
                if line.strip():
                    lines.append(line.strip())
    return lines


def _pinned_requirements() -> dict[str, str]:
    """name -> exact version, asserting every requirement is hash-pinned."""
    text = REQUIREMENTS.read_text()
    pinned = {}
    for block in re.split(r"\n(?=[A-Za-z])", text):
        first = block.strip().splitlines()[0] if block.strip() else ""
        if not first or first.startswith("#"):
            continue
        match = re.match(r"([A-Za-z0-9_.-]+)==([^\s\;]+)", first)
        assert match, f"requirement not pinned with ==: {first!r}"
        assert "--hash=sha256:" in block, f"requirement has no hash: {first!r}"
        pinned[match.group(1).lower().replace("_", "-")] = match.group(2)
    return pinned


@pytest.mark.parametrize("workflow", RELEASE_WORKFLOWS)
def test_every_pip_install_in_the_release_path_is_pinned(workflow):
    installs = [line for line in _run_lines(workflow) if re.search(r"\bpip3?\s+install\b", line)]
    assert installs, f"{workflow}: expected a pip install step"
    for line in installs:
        hashed = "--require-hashes" in line and "-r requirements-build.txt" in line
        # Only the checkout itself may be installed this way.
        local_only = (
            "--no-build-isolation" in line and "--no-deps" in line and line.split()[-1] == "."
        )
        assert hashed or local_only, f"{workflow}: unpinned install: {line!r}"
        if hashed:
            assert "--no-deps" in line, f"{workflow}: hashed install must not resolve: {line!r}"


@pytest.mark.parametrize("workflow", RELEASE_WORKFLOWS)
def test_no_build_runs_in_an_isolated_environment(workflow):
    """An isolated build resolves the build backend from the index."""
    for line in _run_lines(workflow):
        if BUILD_COMMAND.search(line):
            assert "--no-isolation" in line, f"{workflow}: isolated build: {line!r}"


def test_build_requirements_are_exact_and_hashed():
    pinned = _pinned_requirements()
    assert {"build", "setuptools", "wheel"} <= set(pinned)


def test_build_requirements_cover_the_build_backend():
    """Every build-system requirement must be among the pinned inputs, or a
    --no-isolation build would fail (or worse, use whatever is installed)."""
    from packaging.requirements import Requirement
    from packaging.version import Version

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    pinned = _pinned_requirements()
    for raw in pyproject["build-system"]["requires"]:
        requirement = Requirement(raw)
        name = requirement.name.lower().replace("_", "-")
        assert name in pinned, f"build requirement {raw!r} is not pinned"
        assert requirement.specifier.contains(Version(pinned[name])), (
            f"pinned {name}=={pinned[name]} does not satisfy {raw!r}"
        )


@pytest.mark.parametrize("workflow", RELEASE_WORKFLOWS)
def test_a_local_install_follows_the_pinned_build_inputs(workflow):
    """--no-build-isolation uses whatever backend is installed, so the hashed
    install must come first."""
    lines = _run_lines(workflow)
    for i, line in enumerate(lines):
        if "--no-build-isolation" in line or "--no-isolation" in line:
            assert any("-r requirements-build.txt" in prior for prior in lines[:i]), (
                f"{workflow}: {line!r} runs before the pinned build inputs are installed"
            )


@pytest.mark.parametrize("workflow", [*RELEASE_WORKFLOWS, "python-package.yml"])
def test_release_python_matches_the_lockfile(workflow):
    """requirements-build.txt is compiled for one Python; --no-deps would hide
    a dependency another version needs until the tag is pushed."""
    header = re.search(r"--python-version (\S+)", REQUIREMENTS.read_text())
    assert header, "requirements-build.txt does not record its Python version"
    data = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / workflow).read_text())
    versions = {
        str(step.get("with", {}).get("python-version"))
        for job in data["jobs"].values()
        for step in job.get("steps", [])
        if str(step.get("uses", "")).startswith("actions/setup-python@")
    }
    assert versions == {header.group(1)}, (workflow, versions)


def _workflow(name: str) -> dict:
    return yaml.safe_load((REPO_ROOT / ".github" / "workflows" / name).read_text())


def _needs(job: dict) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else needs


def test_nothing_is_built_or_published_before_the_macos_tests_pass():
    """macOS is tested only here, so publishing must depend on it. The tests come
    before the build, so their dependencies never run next to the artifacts."""
    jobs = _workflow("publish.yml")["jobs"]
    assert jobs["macos-tests"]["uses"] == "./.github/workflows/macos-tests.yml"
    assert _needs(jobs["release-build"]) == ["macos-tests"]
    assert _needs(jobs["pypi-publish"]) == ["release-build"]
    for name, job in jobs.items():
        # always() or failure() would run the job although the tests did not pass.
        assert "if" not in job, f"{name} must not bypass its dependencies"


def test_macos_tests_run_the_full_suite_only_when_called():
    workflow = _workflow("macos-tests.yml")
    # YAML 1.1 reads the key "on" as True.
    assert set(workflow[True]) == {"workflow_call", "workflow_dispatch"}
    (job,) = workflow["jobs"].values()
    assert job["runs-on"] == "macos-latest"
    assert "continue-on-error" not in job
    assert job["steps"][-1]["run"] == "uv run pytest"


def test_pull_requests_do_not_wait_for_a_macos_runner():
    assert "macos" not in str(_workflow("python-package.yml")["jobs"])


# --- the tag must name the version of the package (#684) --------------------------------------

CHECK = "check_release_tag.py"
TAG_WORKFLOWS = ["release.yml", "publish.yml", "docker-publish.yml"]


def _check_step(workflow: str) -> tuple[str, int, dict]:
    """The job, position and step that check the tag in *workflow*."""
    ((job, position, step),) = [
        (name, i, step)
        for name, job in _workflow(workflow)["jobs"].items()
        for i, step in enumerate(job.get("steps", []))
        if CHECK in str(step.get("run", ""))
    ]
    return job, position, step


@pytest.mark.parametrize("workflow", TAG_WORKFLOWS)
@pytest.mark.parametrize(
    ("tag", "passes"),
    [
        ("v6.0.0", True),
        ("v6.0.1", False),
        ("v6.0", False),
        ("v6", False),  # an alias, although it points to this version
        ("6.0.0", False),
        ("v6.0.0-hotfix", False),
        ("", False),
    ],
)
def test_the_check_step_accepts_only_the_tag_of_the_version(workflow, tag, passes, tmp_path):
    scripts = tmp_path / ".github" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(REPO_ROOT / ".github" / "scripts" / CHECK, scripts)
    # Another version field first: only the one of the project counts.
    (tmp_path / "pyproject.toml").write_text(
        '[tool.other]\nversion = "6.0.1"\n[project]\nname = "pywrkr"\nversion = "6.0.0"\n'
    )
    _, _, step = _check_step(workflow)
    assert step["env"] == {"TAG_NAME": "${{ github.ref_name }}"}
    path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    done = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=tmp_path,
        env={"PATH": path, "TAG_NAME": tag},
        capture_output=True,
        text=True,
    )
    assert (done.returncode == 0) is passes, done.stdout + done.stderr
    assert ("::error::" in done.stdout) is not passes


def test_the_tag_check_reads_this_repository():
    version = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]["version"]
    command = [sys.executable, f".github/scripts/{CHECK}", f"v{version}"]
    done = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr


def test_nothing_is_published_before_the_tag_is_checked():
    # The GitHub release: the check and the release are steps of one job.
    job, position, step = _check_step("release.yml")
    uses = [str(s.get("uses", "")) for s in _workflow("release.yml")["jobs"][job]["steps"]]
    release = next(i for i, name in enumerate(uses) if name.startswith("softprops/action-gh-rel"))
    assert position < release and "if" not in step

    # PyPI: every other job waits for the job with the check, directly or not.
    job, _, step = _check_step("publish.yml")
    jobs = _workflow("publish.yml")["jobs"]
    assert "if" not in step
    for name in set(jobs) - {job}:
        waits_for, todo = set(), [name]
        while todo:
            new = set(_needs(jobs[todo.pop()])) - waits_for
            waits_for |= new
            todo += new
        assert job in waits_for, f"{name} does not wait for the tag check"

    # The images: before the first login, so also before any push.
    job, position, step = _check_step("docker-publish.yml")
    assert job == "build-and-push"
    uses = [str(s.get("uses", "")) for s in _workflow("docker-publish.yml")["jobs"][job]["steps"]]
    assert position < min(i for i, name in enumerate(uses) if name.startswith("docker/"))


def test_a_failed_tag_check_cannot_be_ignored():
    for workflow in TAG_WORKFLOWS:
        job, _, step = _check_step(workflow)
        assert "continue-on-error" not in step
        for later in _workflow(workflow)["jobs"][job]["steps"]:
            assert not re.search(r"always\(\)|failure\(\)|cancelled\(\)", str(later.get("if", "")))


def test_an_alias_starts_no_release_workflow():
    for workflow in TAG_WORKFLOWS:
        # YAML 1.1 reads the key "on" as True.
        assert _workflow(workflow)[True]["push"]["tags"] == ["v*.*.*"], workflow


def test_main_and_manual_images_keep_their_policy():
    """Only a version tag has a version to check. main and `-f tag=nightly` do not."""
    triggers = _workflow("docker-publish.yml")[True]
    assert triggers["push"]["branches"] == ["main"]
    assert "tag" in triggers["workflow_dispatch"]["inputs"]
    _, _, step = _check_step("docker-publish.yml")
    assert step["if"] == "github.ref_type == 'tag' && contains(github.ref_name, '.')"
