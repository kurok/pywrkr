"""Every declared setting of the AWS stacks is read somewhere (#741).

A setting that nothing reads can promise a check that does not exist, as
``confirm_production`` did. These tests read the files: Terraform is not needed.
"""

from __future__ import annotations

import pathlib
import re

import pytest

_INFRA = pathlib.Path(__file__).resolve().parent.parent / "infra"
_ROOTS = {"single": _INFRA / "terraform", "multi": _INFRA / "multi-region" / "terraform"}
_PIPELINES = {
    "single": _INFRA / "jenkins" / "Jenkinsfile",
    "multi": _INFRA / "multi-region" / "jenkins" / "Jenkinsfile",
}
_MULTI_MODULES = _ROOTS["multi"] / "modules"


def _text(folder: pathlib.Path) -> str:
    """The Terraform code of one module, without comments."""
    code = "\n".join(path.read_text() for path in sorted(folder.glob("*.tf")))
    return re.sub(r"^\s*#.*$", "", code, flags=re.M)


def _declared(kind: str, folder: pathlib.Path) -> set[str]:
    return set(re.findall(rf'^{kind} "(\w+)"', _text(folder), re.M))


def _module_folders(stack: str) -> list[pathlib.Path]:
    root = _ROOTS[stack]
    return [root, *sorted(path for path in (root / "modules").iterdir() if path.is_dir())]


def _calls(folder: pathlib.Path) -> dict[str, pathlib.Path]:
    """The module calls in *folder*: name -> folder of the called module."""
    blocks = re.findall(r'^module "(\w+)" \{\n(.*?)^\}', _text(folder), re.M | re.S)
    return {
        name: (folder / re.search(r'^\s*source\s*=\s*"(.+?)"', body, re.M).group(1)).resolve()
        for name, body in blocks
    }


def _keys(text: str) -> set[str]:
    """The names assigned at the left margin of a tfvars file, commented out or not."""
    return set(re.findall(r"^(?:# ?)?(\w+)\s*= ", text, re.M))


@pytest.mark.parametrize("stack", _ROOTS)
def test_every_variable_is_read(stack):
    unread = [
        f"{folder.name}: {name}"
        for folder in _module_folders(stack)
        for name in sorted(_declared("variable", folder))
        if not re.search(rf"\bvar\.{name}\b", _text(folder))
    ]
    assert unread == []


@pytest.mark.parametrize("stack", _ROOTS)
def test_every_module_output_is_read(stack):
    folders = _module_folders(stack)
    read: set[tuple[pathlib.Path, str]] = set()
    for folder in folders:
        text = _text(folder)
        for call, target in _calls(folder).items():
            outputs = re.findall(rf"\bmodule\.{call}(?:\[[^\]]+\])?\.(\w+)", text)
            read.update((target, name) for name in outputs)
    assert read
    unread = [
        f"{folder.name}: {name}"
        for folder in folders[1:]  # the outputs of the root are for the user
        for name in sorted(_declared("output", folder))
        if (folder.resolve(), name) not in read
    ]
    assert unread == []


@pytest.mark.parametrize("stack", _PIPELINES)
def test_every_pipeline_variable_is_read(stack):
    text = _PIPELINES[stack].read_text()
    assigned = set(re.findall(r"\benv\.(\w+)\s*=(?!=)", text))
    assert "PYWRKR_RUN_ID" in assigned
    # In Groovy as env.NAME, in a shell step as $NAME or ${NAME}.
    unread = [
        name
        for name in sorted(assigned)
        if not re.search(rf"\benv\.{name}\b(?!\s*=(?!=))|\$\{{?{name}\b", text)
    ]
    assert unread == []


@pytest.mark.parametrize("stack", _ROOTS)
def test_the_example_and_the_pipeline_set_only_declared_variables(stack):
    declared = _declared("variable", _ROOTS[stack])
    example = _keys((_ROOTS[stack] / "terraform.tfvars.example").read_text())
    block = re.search(r"def tfvars = \[\n(.*?)^ {20}\]", _PIPELINES[stack].read_text(), re.M | re.S)
    pipeline = set(re.findall(r"^ {24}(\w+):", block.group(1), re.M))
    assert "target_url" in example & pipeline
    assert example - declared == set()
    assert pipeline - declared == set()


def test_the_coordination_port_is_set_in_one_place():
    values = {
        path.relative_to(_MULTI_MODULES).as_posix(): re.findall(r"= *(9220)\b", path.read_text())
        for path in _MULTI_MODULES.rglob("*.tf")
    }
    assert {name: found for name, found in values.items() if found} == {
        "regional/main.tf": ["9220"]
    }
    regional = _MULTI_MODULES / "regional"
    for name, folder in _calls(regional).items():
        if "coordination_port" in _declared("variable", folder):
            block = re.search(rf'^module "{name}" \{{\n.*?^\}}', _text(regional), re.M | re.S)
            assert re.search(r"coordination_port\s*= local\.coordination_port\n", block.group(0))
