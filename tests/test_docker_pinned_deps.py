"""The image's Python dependencies are pinned by version and hash (#342).

The runtime stage used to ``pip install`` the wheel and let pip resolve
``aiohttp~=3.14`` and everything under it from the index on the day of the
build, so the same commit could produce a different image and the provenance
attestation covered none of it. These checks keep the pinned install in place
and the committed requirements file consistent with ``pyproject.toml``.
"""

from __future__ import annotations

import re
import subprocess
from importlib.metadata import PackageNotFoundError, requires
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from tests.test_release_pipeline import BUILD_COMMAND

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = ROOT / "Dockerfile"
REQUIREMENTS = ROOT / "requirements-image.txt"
BUILD_REQUIREMENTS = "requirements-build.txt"
SOURCE = ROOT / "requirements-image.in"
WORKFLOW = ROOT / ".github" / "workflows" / "docker-publish.yml"

_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    ".tox",
    ".terraform",
    ".claude",
    "build",
    "dist",
}


def _is_dockerfile(name: str) -> bool:
    base = name.rsplit("/", 1)[-1]
    return (base == "Dockerfile" or base.startswith("Dockerfile.")) and not base.endswith(
        ".dockerignore"
    )


def _find_dockerfiles() -> list[Path]:
    """Every tracked Dockerfile (Dockerfile, */Dockerfile, Dockerfile.*), from git.

    Without git (a source archive), a glob of the tree stands in for it.
    """
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=ROOT,
            capture_output=True,
            check=True,
        ).stdout.decode()
    except (OSError, subprocess.CalledProcessError):
        return sorted(
            path
            for path in ROOT.rglob("Dockerfile*")
            if path.is_file()
            and _is_dockerfile(path.name)
            and not _SKIP_DIRS & set(path.relative_to(ROOT).parts)
        )
    names = [n for n in out.split("\0") if n and _is_dockerfile(n)]
    return sorted(ROOT / n for n in names if (ROOT / n).is_file())


DOCKERFILES = _find_dockerfiles()
EVERY_DOCKERFILE = pytest.mark.parametrize(
    "dockerfile", DOCKERFILES, ids=lambda p: str(p.relative_to(ROOT))
)


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _logical_lines(text: str) -> list[str]:
    """Join continuation lines, as Docker and pip do.

    Comment lines are dropped first: Docker ignores them completely, so a
    comment that ends in a backslash does not swallow the next instruction.
    """
    kept = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    joined = re.sub(r"\\[ \t]*\n", " ", kept)
    return [chunk.strip() for chunk in joined.splitlines() if chunk.strip()]


def test_logical_lines_does_not_let_a_comment_hide_an_instruction():
    """Docker drops a comment line even when it ends in a backslash."""
    text = "FROM x\n# note \\\nUSER root\nRUN a \\  \n    b\n"
    assert _logical_lines(text) == ["FROM x", "USER root", "RUN a      b"]


def _requirements() -> dict[str, str]:
    """name -> the requirement's whole logical line, comments dropped."""
    entries: dict[str, str] = {}
    for line in _logical_lines(REQUIREMENTS.read_text()):
        if line.startswith("#"):
            continue
        name = re.split(r"[=<>!~ \[;]", line, maxsplit=1)[0]
        entries[_normalize(name)] = line
    return entries


def _stage_run_lines(dockerfile: Path = DOCKERFILE) -> list[list[str]]:
    """The RUN lines of each stage, in order; the last stage is the runtime."""
    stages: list[list[str]] = []
    for line in _logical_lines(dockerfile.read_text()):
        keyword = line.split(None, 1)[0].upper()
        if keyword == "FROM":
            stages.append([])
        elif keyword == "RUN" and stages:
            stages[-1].append(line)
    return stages


def _runtime_run_lines(dockerfile: Path = DOCKERFILE) -> list[str]:
    return _stage_run_lines(dockerfile)[-1]


def _commands(run_lines: list[str]) -> list[str]:
    """Each command of the RUN lines (split on `&&`, `||` and `;`), RUN flags dropped."""
    commands: list[str] = []
    for run in run_lines:
        body = re.sub(r"^RUN\s+(--\S+\s+)*", "", run, flags=re.I)
        commands += [part.strip() for part in re.split(r"&&|\|\||;", body) if part.strip()]
    return commands


PIP_INSTALL = re.compile(r"\bpip3?\s+(install|wheel)\b")


def _pip_installs(dockerfile: Path = DOCKERFILE) -> list[str]:
    return [c for c in _commands(_runtime_run_lines(dockerfile)) if PIP_INSTALL.search(c)]


def _builder_commands(dockerfile: Path = DOCKERFILE) -> list[str]:
    stages = _stage_run_lines(dockerfile)
    assert len(stages) >= 2, "the Dockerfile has no builder stage"
    return _commands([run for stage in stages[:-1] for run in stage])


def test_the_requirements_file_is_committed():
    assert REQUIREMENTS.is_file()
    assert _requirements(), "requirements-image.txt pins nothing"


def test_every_requirement_is_pinned_by_version_and_hash():
    for name, line in _requirements().items():
        assert re.search(r"==\S+", line), f"{name} is not pinned to a version"
        assert "--hash=sha256:" in line, f"{name} has no hash"


def test_the_runtime_stage_installs_with_require_hashes():
    from_file = [i for i in _pip_installs() if "-r /tmp/requirements-image.txt" in i]
    assert len(from_file) == 1, _pip_installs()
    for flag in ("--require-hashes", "--no-deps", "--only-binary :all:"):
        assert flag in from_file[0], flag


def test_nothing_is_resolved_from_the_index_outside_the_pinned_file():
    for install in _pip_installs():
        if "-r /tmp/requirements-image.txt" in install:
            continue
        # The locally built pywrkr wheel: installed without resolving anything.
        assert "/tmp/*.whl" in install and "--no-deps" in install, install
    assert any("pip check" in run for run in _runtime_run_lines())


def test_every_pip_install_in_every_stage_is_hashed():
    """The builder's installs are hashed too, not only the runtime stage's (#503)."""
    stages = _stage_run_lines()
    hashed_in_builder = 0
    for index, stage in enumerate(stages):
        for command in _commands(stage):
            if not PIP_INSTALL.search(command):
                continue
            if index == len(stages) - 1 and "/tmp/*.whl" in command:
                assert "pip wheel" not in command, command
                # The locally built pywrkr wheel: no index, so no hash.
                assert "--no-deps" in command, command
                continue
            assert "--require-hashes" in command, command
            assert "--no-deps" in command, command
            if index < len(stages) - 1:
                assert "--only-binary :all:" in command, command
                hashed_in_builder += 1
    assert hashed_in_builder, "the builder stage has no hashed install"


def _build_index(commands: list[str]) -> list[int]:
    return [i for i, c in enumerate(commands) if BUILD_COMMAND.search(c)]


def test_the_builder_does_not_use_an_isolated_build():
    """An isolated build resolves its backend from the index (#503)."""
    commands = _builder_commands()
    builds = _build_index(commands)
    assert builds, "no build command found in the builder stage"
    for i in builds:
        assert "--no-isolation" in commands[i] or "--no-build-isolation" in commands[i], commands[i]
    # The build step runs with no network, so nothing can be resolved from the index.
    build_runs = [
        run
        for stage in _stage_run_lines()[:-1]
        for run in stage
        if any(BUILD_COMMAND.search(c) for c in _commands([run]))
    ]
    assert build_runs
    for run in build_runs:
        assert re.match(r"RUN\s+--network=none\s", run, re.I), run


def test_the_pinned_build_inputs_are_installed_before_the_build():
    commands = _builder_commands()
    installs = [
        i
        for i, c in enumerate(commands)
        if PIP_INSTALL.search(c) and f"-r {BUILD_REQUIREMENTS}" in c and "--require-hashes" in c
    ]
    builds = _build_index(commands)
    assert installs, f"the builder does not install {BUILD_REQUIREMENTS} with --require-hashes"
    assert builds, "no build command found in the builder stage"
    assert min(installs) < min(builds)
    assert re.search(rf"^COPY {re.escape(BUILD_REQUIREMENTS)} ", DOCKERFILE.read_text(), re.M)


def test_the_build_requirements_hold_on_the_image_interpreter():
    """requirements-build.txt is compiled for 3.12 but installed on the image's 3.13.

    That is only sound while no pin depends on the interpreter version at or above
    3.12 (a marker such as python_version >= "3.12" would resolve differently).
    """
    for line in _logical_lines((ROOT / BUILD_REQUIREMENTS).read_text()):
        if line.startswith("#"):
            continue
        marker = line.partition(";")[2]
        for minor in re.findall(r"python_(?:full_)?version\s*[<>=!~]+\s*['\"]3\.(\d+)", marker):
            assert int(minor) < 12, line


def test_the_requirements_file_is_copied_into_the_image():
    assert re.search(r"^COPY requirements-image\.txt /tmp/$", DOCKERFILE.read_text(), re.M)


def test_the_file_is_compiled_for_the_image_interpreter():
    header = REQUIREMENTS.read_text().split("\n", 3)[1]
    # The last FROM is the runtime stage, the one the file is installed into;
    # the builder stage's interpreter does not matter here.
    runtime = [ln for ln in DOCKERFILE.read_text().splitlines() if ln.startswith("FROM ")][-1]
    base = re.match(r"FROM python:(\d+\.\d+)-alpine@sha256:", runtime)
    assert base, f"runtime base is not python:<x.y>-alpine pinned by digest: {runtime}"
    assert header.split("uv pip compile ", 1)[1].startswith("requirements-image.in ")
    assert f"--python-version {base.group(1)}" in header
    assert "--generate-hashes" in header
    assert "-unknown-linux-musl" in header


def test_every_direct_dependency_of_the_image_is_pinned():
    """pywrkr's own requirements, base and the image extras, all appear pinned.

    A dependency added to pyproject.toml without regenerating the file would
    otherwise fail only at image build time, in `pip check`.
    """
    extras = _source_extras()
    pinned = set(_requirements())
    missing = []
    for req in requires("pywrkr") or []:
        name, _, marker = req.partition(";")
        extra = re.search(r"extra\s*==\s*['\"]([^'\"]+)['\"]", marker)
        if extra and extra.group(1) not in extras:
            continue
        bare = _normalize(re.split(r"[=<>!~ \[(]", name.strip(), maxsplit=1)[0])
        if bare not in pinned:
            missing.append(bare)
        # And the extras of that dependency, e.g. httpx[http2] -> h2.
        for dep_extra in re.findall(r"\[([^\]]+)\]", name):
            for sub in _extra_requirements(bare, {e.strip() for e in dep_extra.split(",")}):
                if sub not in pinned:
                    missing.append(sub)
    assert not missing, f"not in requirements-image.txt (regenerate it): {sorted(set(missing))}"


def _source_extras() -> set[str]:
    line = re.search(r"^# extras: (.+)$", SOURCE.read_text(), re.M)
    assert line, "requirements-image.in does not name its extras"
    return {e.strip() for e in line.group(1).split(",")}


def _requirement_key(text: str) -> tuple[str, frozenset[str], str, str]:
    """A requirement as comparable parts, so spelling and ordering do not matter.

    Name canonicalised, extras as a set, specifiers sorted, and the marker with
    any ``extra == ...`` clause dropped (it says which extra, not where).
    """
    req = Requirement(text)
    marker = "" if req.marker is None or "extra" in str(req.marker) else str(req.marker)
    specs = ",".join(sorted(str(s) for s in req.specifier))
    return canonicalize_name(req.name), frozenset(req.extras), specs, marker


def _source_requirements() -> set[tuple[str, frozenset[str], str, str]]:
    return {
        _requirement_key(line.strip())
        for line in SOURCE.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def test_the_source_lists_exactly_pywrkrs_requirements_for_the_image():
    """requirements-image.in is pywrkr's base plus the named extras, as declared.

    It restates pyproject.toml so Dependabot can re-compile it; this keeps the
    two from drifting -- a range changed in one and not the other fails here.
    """
    extras = _source_extras()
    expected = set()
    for req in requires("pywrkr") or []:
        name, _, marker = req.partition(";")
        extra = re.search(r"extra\s*==\s*['\"]([^'\"]+)['\"]", marker)
        if extra and extra.group(1) not in extras:
            continue
        expected.add(_requirement_key(req))
    assert _source_requirements() == expected


def _extra_requirements(dist: str, extras: set[str]) -> set[str]:
    """Names a dependency adds for *extras*, read from its installed metadata."""
    try:
        reqs = requires(dist) or []
    except PackageNotFoundError:
        pytest.skip(f"{dist} is not installed here, so its extras cannot be read")
    names = set()
    for req in reqs:
        name, _, marker = req.partition(";")
        found = re.search(r"extra\s*==\s*['\"]([^'\"]+)['\"]", marker)
        if found and found.group(1) in extras:
            names.add(_normalize(re.split(r"[=<>!~ \[(]", name.strip(), maxsplit=1)[0]))
    return names


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def test_a_change_to_the_file_rebuilds_the_image(workflow):
    on = workflow.get("on", workflow.get(True))
    for event in ("push", "pull_request"):
        assert "requirements-image.txt" in on[event]["paths"], event


def test_a_change_to_the_build_inputs_rebuilds_the_image(workflow):
    on = workflow.get("on", workflow.get(True))
    for event in ("push", "pull_request"):
        assert BUILD_REQUIREMENTS in on[event]["paths"], event


def test_the_published_image_carries_an_sbom(workflow):
    push = next(s for s in workflow["jobs"]["build-and-push"]["steps"] if s.get("id") == "push")
    assert push["with"].get("sbom") is True


# --- Every Dockerfile in the repository (#532) ------------------------------
#
# The checks above read the root Dockerfile. The multi-region image
# (infra/multi-region/Dockerfile) is built by its own pipeline and pushed to
# ECR, and it had the weakness #503 fixed in the root one: a floating base
# tag, an unpinned `pip install build` and an isolated build. These run the
# same checks on every Dockerfile that a glob finds.

DIGEST_BASE = re.compile(
    r"^FROM\s+(?:--platform=\S+\s+)?\S+@sha256:[0-9a-f]{64}(\s+AS\s+\S+)?$", re.I
)


def test_the_glob_finds_both_dockerfiles():
    found = {str(p.relative_to(ROOT)) for p in DOCKERFILES}
    assert {"Dockerfile", "infra/multi-region/Dockerfile"} <= found, found


def _from_lines(dockerfile: Path) -> list[str]:
    return [
        line
        for line in _logical_lines(dockerfile.read_text())
        if line.split(None, 1)[0].upper() == "FROM"
    ]


@EVERY_DOCKERFILE
def test_every_base_image_is_pinned_by_digest(dockerfile):
    froms = _from_lines(dockerfile)
    assert froms, "no FROM line"
    stage_names = set()
    for line in froms:
        match = re.match(r"FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?$", line, re.I)
        assert match, line
        if match.group(1) in stage_names:  # FROM an earlier stage
            continue
        assert DIGEST_BASE.match(line), f"{dockerfile.name}: base is not pinned by digest: {line}"
        if match.group(2):
            stage_names.add(match.group(2))


@EVERY_DOCKERFILE
def test_every_dockerfile_uses_the_same_base_image(dockerfile):
    """A stable interpreter, the one the root image uses; no release candidate."""
    root_bases = {re.search(r"FROM\s+(\S+)", line).group(1) for line in _from_lines(DOCKERFILE)}
    assert len(root_bases) == 1
    for line in _from_lines(dockerfile):
        assert re.search(r"FROM\s+(\S+)", line).group(1) in root_bases, line
        assert "-rc" not in line, line


@EVERY_DOCKERFILE
def test_nothing_is_installed_from_the_index_without_a_hash(dockerfile):
    stages = _stage_run_lines(dockerfile)
    for index, stage in enumerate(stages):
        for command in _commands(stage):
            assert not re.search(r"\bapk\s+add\b", command), f"unhashed index install: {command}"
            if not PIP_INSTALL.search(command):
                continue
            if "/tmp/*.whl" in command or "dist/*.whl" in command:
                # The wheel built from this checkout: no index involved.
                assert "--no-deps" in command, command
                assert "pip wheel" not in command, command
                continue
            assert "--require-hashes" in command, f"stage {index}: {command}"
            assert "--only-binary :all:" in command, f"stage {index}: {command}"
            assert "--no-deps" in command, f"stage {index}: {command}"
            assert re.search(r"\s-r\s+\S+", command), f"stage {index}: {command}"


@EVERY_DOCKERFILE
def test_every_builder_installs_pinned_build_inputs_and_builds_offline(dockerfile):
    stages = _stage_run_lines(dockerfile)
    assert len(stages) >= 2, f"{dockerfile.name} has no builder stage"
    commands = _builder_commands(dockerfile)
    builds = _build_index(commands)
    assert builds, "no build command found in the builder stage"
    installs = [
        i
        for i, c in enumerate(commands)
        if PIP_INSTALL.search(c) and f"-r {BUILD_REQUIREMENTS}" in c and "--require-hashes" in c
    ]
    assert installs, f"the builder does not install {BUILD_REQUIREMENTS} with --require-hashes"
    assert min(installs) < min(builds)
    for i in builds:
        assert "--no-isolation" in commands[i] or "--no-build-isolation" in commands[i], commands[i]
    build_runs = [
        run
        for stage in stages[:-1]
        for run in stage
        if any(BUILD_COMMAND.search(c) for c in _commands([run]))
    ]
    assert build_runs
    for run in build_runs:
        assert re.match(r"RUN\s+--network=none\s", run, re.I), run
    assert re.search(rf"^COPY {re.escape(BUILD_REQUIREMENTS)} ", dockerfile.read_text(), re.M)


@EVERY_DOCKERFILE
def test_every_runtime_stage_installs_the_hashed_image_requirements(dockerfile):
    """The runtime dependencies, including the otel extra, come from the hashed lock."""
    from_file = [i for i in _pip_installs(dockerfile) if "-r /tmp/requirements-image.txt" in i]
    assert len(from_file) == 1, _pip_installs(dockerfile)
    for flag in ("--require-hashes", "--no-deps", "--only-binary :all:"):
        assert flag in from_file[0], flag
    assert any("pip check" in run for run in _runtime_run_lines(dockerfile))
    assert re.search(r"^COPY requirements-image\.txt /tmp/$", dockerfile.read_text(), re.M)


def test_the_lock_the_images_install_covers_the_otel_extra():
    names = set(_requirements())
    for needed in (
        "opentelemetry-api",
        "opentelemetry-sdk",
        "opentelemetry-exporter-otlp-proto-http",
    ):
        assert needed in names, needed


MULTI_REGION_WORKFLOW = ROOT / ".github" / "workflows" / "multi-region-image.yml"
MULTI_REGION_DOCKERFILE = "infra/multi-region/Dockerfile"


def test_a_pull_request_builds_the_multi_region_image_read_only():
    workflow = yaml.safe_load(MULTI_REGION_WORKFLOW.read_text())
    on = workflow.get("on", workflow.get(True))
    assert set(on) == {"pull_request"}, "only a pull request builds this image"
    for path in (
        MULTI_REGION_DOCKERFILE,
        BUILD_REQUIREMENTS,
        "requirements-image.txt",
        "src/**",
        "pyproject.toml",
    ):
        assert path in on["pull_request"]["paths"], path
    assert workflow["permissions"] == {"contents": "read"}
    jobs = workflow["jobs"]
    assert len(jobs) == 1
    (job,) = jobs.values()
    assert job["permissions"] == {"contents": "read"}
    text = MULTI_REGION_WORKFLOW.read_text()
    assert "login-action" not in text and "secrets." not in text
    build = next(
        s for s in job["steps"] if s.get("uses", "").startswith("docker/build-push-action@")
    )
    assert build["with"]["file"] == MULTI_REGION_DOCKERFILE
    assert build["with"]["context"] == "."
    assert build["with"]["push"] is False
    for step in job["steps"]:
        if "uses" in step:
            assert re.search(r"@[0-9a-f]{40}$", step["uses"]), step["uses"]


def test_dependabot_watches_every_dockerfile_directory():
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text())
    watched: set[str] = set()
    for update in config["updates"]:
        if update["package-ecosystem"] == "docker":
            watched.update(update.get("directories", []))
            if "directory" in update:
                watched.add(update["directory"])
    for dockerfile in DOCKERFILES:
        rel = dockerfile.parent.relative_to(ROOT).as_posix()
        directory = "/" if rel == "." else "/" + rel
        assert directory in watched, f"dependabot does not watch {dockerfile.relative_to(ROOT)}"


def test_the_jenkins_pipeline_builds_the_multi_region_image_with_buildkit():
    """RUN --network=none needs BuildKit, which a plain `docker build` may not use."""
    jenkinsfile = (ROOT / "infra" / "multi-region" / "jenkins" / "Jenkinsfile").read_text()
    builds = [ln for ln in jenkinsfile.splitlines() if "docker build" in ln]
    assert builds
    for line in builds:
        assert "DOCKER_BUILDKIT=1 docker build" in line, line


# --- Non-root runtime and HEALTHCHECK (#537) --------------------------------

RUNTIME_UID = "10001"


def _final_stage(dockerfile: Path) -> list[str]:
    """The instructions of the last stage: what the image that ships is made of."""
    lines = _logical_lines(dockerfile.read_text())
    starts = [i for i, line in enumerate(lines) if line.split(None, 1)[0].upper() == "FROM"]
    return lines[starts[-1] :]


def _instructions(lines: list[str], keyword: str) -> list[str]:
    """The arguments of every *keyword* instruction in *lines*, in order."""
    found = []
    for line in lines:
        parts = line.split(None, 1)
        if parts[0].upper() == keyword and len(parts) == 2:
            found.append(parts[1].strip())
    return found


@EVERY_DOCKERFILE
def test_every_dockerfile_ends_as_a_non_root_user(dockerfile):
    users = _instructions(_final_stage(dockerfile), "USER")
    assert users, "the final stage has no USER, so the container runs as root"
    user = users[-1].split(":", 1)[0]
    assert user != "root" and not re.fullmatch(r"0+", user), f"the container runs as {users[-1]}"


@EVERY_DOCKERFILE
def test_every_dockerfile_has_a_healthcheck(dockerfile):
    checks = _instructions(_final_stage(dockerfile), "HEALTHCHECK")
    assert checks, "the final stage has no HEALTHCHECK"
    assert checks[-1].upper() != "NONE", "the HEALTHCHECK is disabled"


@EVERY_DOCKERFILE
def test_every_dockerfile_uses_the_same_user_and_healthcheck(dockerfile):
    """A fixed uid, and a healthcheck with no network target, as in the root image.

    The coupling is on purpose: both images run pywrkr the same way. An image
    of another shape added later needs its own test rather than an exemption.
    """
    stage, root_stage = _final_stage(dockerfile), _final_stage(DOCKERFILE)
    created = [c for c in _commands(_runtime_run_lines(dockerfile)) if c.startswith("adduser ")]
    assert created == [f"adduser -D -u {RUNTIME_UID} pywrkr"]
    for keyword in ("USER", "WORKDIR", "HEALTHCHECK"):
        assert _instructions(stage, keyword) == _instructions(root_stage, keyword), keyword


def test_the_multi_region_scenarios_are_readable_by_the_runtime_user():
    """The mode is set in the image, not taken from the build agent's umask."""
    copies = [
        c
        for c in _instructions(_final_stage(ROOT / MULTI_REGION_DOCKERFILE), "COPY")
        if c.endswith(" /scenarios/")
    ]
    assert copies == ["--chmod=0755 infra/multi-region/scenarios/ /scenarios/"]


def test_the_multi_region_smoke_test_checks_the_user_and_the_healthcheck():
    workflow = yaml.safe_load(MULTI_REGION_WORKFLOW.read_text())
    (job,) = workflow["jobs"].values()
    script = next(s for s in job["steps"] if s.get("name") == "Check the image")["run"]
    assert 'uid=$(docker run --rm --entrypoint id "$image" -u)' in script
    assert 'test "$uid" -ne 0' in script
    assert ".Config.Healthcheck.Test" in script
    assert 'docker run --rm --entrypoint sh "$image" -c "$healthcheck"' in script
