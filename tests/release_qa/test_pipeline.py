"""Release QA must test the published bits and fail closed before publication."""

import json
from pathlib import Path

import pipeline as qa
import pytest
import yaml

DIGEST = "sha256:" + "a" * 64
ROOT = Path(__file__).resolve().parents[2]


def manifest():
    return {
        "digest": DIGEST,
        "manifests": [
            {
                "platform": {"os": "linux", "architecture": arch},
                "digest": "sha256:" + char * 64,
            }
            for arch, char in [("amd64", "b"), ("arm64", "c")]
        ],
    }


@pytest.mark.parametrize("tag", ["v1", "v1.2", "foo", "1.2.3", "v1.2.3/../", "v1.2.3\nx"])
def test_tag_validation(tag):
    with pytest.raises(ValueError):
        qa.version_for(tag)


def test_published_indexes_match():
    assert qa.version_for("v10.20.33") == "10.20.33"
    assert qa.platforms(manifest(), DIGEST)["arm64"] == "sha256:" + "c" * 64
    with pytest.raises(ValueError, match="digest"):
        qa.platforms(manifest(), "sha256:" + "d" * 64)
    partial = manifest()
    partial["manifests"].pop()
    with pytest.raises(ValueError, match="arm64"):
        qa.platforms(partial, DIGEST)


def test_wrong_or_incomplete_evidence_is_not_reported(tmp_path):
    records = [{"expected": 0, "actual": 0}, {"expected": 2, "actual": 2}]
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(records))
    assert qa.check_cases(path, 2) == 2
    with pytest.raises(ValueError):
        qa.check_cases(path, 3)
    records[-1]["actual"] = 0
    path.write_text(json.dumps(records))
    with pytest.raises(ValueError):
        qa.check_cases(path, 2)


def test_only_a_successful_version_push_calls_qa():
    workflows = ROOT / ".github/workflows"
    docker = yaml.safe_load((workflows / "docker-publish.yml").read_text())["jobs"]
    call = docker["release-qa"]
    assert call["needs"] == "build-and-push"
    assert call["if"] == (
        "github.event_name == 'push' && github.ref_type == 'tag' && "
        "github.repository == 'kurok/pywrkr'"
    )
    assert call["with"]["digest"] == "${{ needs.build-and-push.outputs.digest }}"
    assert call["uses"] == "./.github/workflows/release-qa.yml"
    assert "secrets" not in call
    config = yaml.safe_load((workflows / "release-qa.yml").read_text())
    assert set(config[True]) == {"workflow_call", "workflow_dispatch"}
    assert config[True]["workflow_dispatch"]["inputs"]["publish"]["default"] is False
    assert config["permissions"] == {"contents": "read"}
    jobs = config["jobs"]
    for name, job in jobs.items():
        if name != "publish":
            assert "write" not in job.get("permissions", {}).values()
    assert jobs["publish"]["permissions"] == {"contents": "write"}
    assert "inputs.publish" in jobs["publish"]["if"]
    assert "refs/heads/main" in jobs["publish"]["if"]
    assert "chrome" in jobs["publish"]["needs"]
    assert "always()" not in jobs["publish"]["if"]
    matrix = jobs["images"]["strategy"]["matrix"]
    assert set(matrix["registry"]) == set(qa.REGISTRIES)
    assert {r["arch"] for r in matrix["platform"]} == {"arm64", "amd64"}


def test_publication_needs_protocol_and_api_evidence(tmp_path):
    (tmp_path / "manual").mkdir()
    (tmp_path / "advanced").mkdir()
    (tmp_path / "manual/evidence.json").write_text(
        json.dumps({"package_version": "1.2.3", "checks": [{"exit": n} for n in (2, 2, 0, 0)]})
    )
    protocols = tmp_path / "advanced/evidence.jsonl"
    rows = [{"case": name, "exit": 0} for name in ("distributed", "websocket", "http2-h2c")]
    protocols.write_text("\n".join(map(json.dumps, rows)))
    qa.check_supplemental(tmp_path, "1.2.3")
    with pytest.raises(ValueError, match="manual"):
        qa.check_supplemental(tmp_path, "1.2.4")
    protocols.write_text("\n".join(map(json.dumps, rows[:2])))
    with pytest.raises(ValueError, match="protocol"):
        qa.check_supplemental(tmp_path, "1.2.3")


@pytest.mark.parametrize("success_at", [1, 5, None])
def test_registry_retry_limit(monkeypatch, success_at):
    calls = []
    waits = []

    def fetch(cmd, timeout):
        calls.append(cmd)
        if len(calls) == success_at:
            return json.dumps(manifest()).encode()
        raise qa.subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(qa.subprocess, "check_output", fetch)
    monkeypatch.setattr(qa.time, "sleep", waits.append)
    if success_at is None:
        with pytest.raises(qa.subprocess.CalledProcessError):
            qa.inspect("example.invalid/image:1.0.0")
    else:
        assert qa.inspect("example.invalid/image:1.0.0") == manifest()
    assert len(calls) == (success_at or 5)
    assert waits == [15] * (len(calls) - 1)
