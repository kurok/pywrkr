"""`servers` of an operation or a path item replace the top-level list."""

import pytest

from pywrkr.openapi_import import (
    OpenApiImportConfig,
    SpecError,
    openapi_to_scenario,
    openapi_to_url_file,
)

HOST = "http://h.test"


def _spec(path_servers=None, op_servers=None):
    get = {"operationId": "f", "responses": {}}
    item = {"get": get}
    if path_servers:
        item["servers"] = [{"url": HOST + path_servers}]
    if op_servers:
        get["servers"] = [{"url": HOST + op_servers}]
    return {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": HOST + "/v1"}],
        "paths": {"/files": item},
    }


@pytest.mark.parametrize(
    ("path_servers", "op_servers", "prefix"),
    [("/upload", None, "/upload"), (None, "/v2", "/v2"), ("/upload", "/v2", "/v2")],
)
def test_the_closest_servers_list_gives_the_prefix(path_servers, op_servers, prefix):
    """Or, at least, the report must say that the step uses another server."""
    spec = _spec(path_servers, op_servers)
    report = openapi_to_scenario(spec)
    told = any("server" in line.lower() for line in report.summary_lines())
    assert report.scenario["steps"][0]["path"] == f"{prefix}/files" or told
    report = openapi_to_url_file(spec)
    told = any("server" in line.lower() for line in report.summary_lines())
    assert report.scenario["_url_file"] == f"{HOST}{prefix}/files\n" or told


def test_control_top_level_servers():
    assert openapi_to_scenario(_spec()).scenario["steps"][0]["path"] == "/v1/files"


def _many(op_servers, base_url=None, spec_url=None, top="http://h.test/v1", render=None):
    """Import one operation for each of *op_servers*, named op0, op1 and so on."""
    paths = {}
    for number, url in enumerate(op_servers):
        get = {"operationId": f"op{number}"}
        if url is not None:
            get["servers"] = [{"url": url}]
        paths[f"/p{number}"] = {"get": get}
    spec = {"openapi": "3.1.0", "paths": paths}
    if top is not None:
        spec["servers"] = [{"url": top}]
    config = OpenApiImportConfig(base_url=base_url, spec_url=spec_url)
    return (render or openapi_to_scenario)(spec, config)


def _paths(report):
    return [step["path"] for step in report.scenario["steps"]]


def test_the_steps_have_the_path_of_the_closest_server():
    report = _many(["http://h.test/v2", None, "/v3"], spec_url="http://h.test/spec.json")
    assert report.scenario["base_url"] == HOST
    assert _paths(report) == ["/v2/p0", "/v1/p1", "/v3/p2"]


def test_a_server_on_another_host():
    servers = ["http://files.test/up", None]
    report = _many(servers)
    assert (report.scenario["base_url"], _paths(report)) == (HOST, ["/up/p0", "/v1/p1"])
    (line,) = report.skipped
    assert line.startswith("op0: ") and "http://files.test/up" in line and "one host" in line

    report = _many(servers, render=openapi_to_url_file)
    assert report.scenario["_url_file"] == "http://files.test/up/p0\nhttp://h.test/v1/p1\n"
    (line,) = report.skipped
    assert "2 hosts" in line and "-H" in line


def test_the_advice_to_import_them_alone_works():
    spec = _spec()
    spec["paths"]["/up"] = {"get": {"servers": [{"url": "http://files.test/up"}]}}
    report = openapi_to_scenario(spec, OpenApiImportConfig(include_patterns=["^/up$"]))
    assert (report.scenario["base_url"], _paths(report)) == ("http://files.test", ["/up/up"])
    assert report.skipped == []


@pytest.mark.parametrize("render", [openapi_to_scenario, openapi_to_url_file])
def test_a_relative_server_of_an_operation_keeps_the_host_of_the_document(render):
    report = _many(["/up", None], render=render)
    if render is openapi_to_url_file:
        assert report.scenario["_url_file"] == "http://h.test/up/p0\nhttp://h.test/v1/p1\n"
    else:
        assert (report.scenario["base_url"], _paths(report)) == (HOST, ["/up/p0", "/v1/p1"])


def test_an_operation_id_that_is_a_number():
    spec = _spec(op_servers="/v2")
    spec["paths"]["/files"]["get"] |= {"operationId": 123, "servers": [{"url": "http://a.test"}]}
    spec["paths"]["/other"] = {"get": {}}
    assert openapi_to_url_file(spec).scenario["_url_file"].startswith("http://a.test/files\n")
    assert any(line.startswith("123: ") for line in openapi_to_scenario(spec).skipped)


def test_an_unusable_list_of_the_operation_uses_the_one_of_the_path_item():
    spec = _spec(path_servers="/upload")
    spec["paths"]["/files"]["get"]["servers"] = [{"url": "ftp://files.test"}]
    report = openapi_to_scenario(spec)
    assert _paths(report) == ["/upload/files"]
    assert report.skipped[0].startswith("f: servers[] entry ignored")


def test_two_spellings_of_one_host_are_one_host():
    report = _many(["https://API.h.test:443/v2", None], top="https://api.h.test/v1")
    assert report.skipped == [] and _paths(report) == ["/v2/p0", "/v1/p1"]


def test_equal_lists_of_many_operations_give_one_line():
    report = _many(["http://files.test/up"] * 50 + [None])
    (line,) = report.skipped
    assert line.startswith("op0, op1, op10 and 47 more: ")


def test_an_operation_that_is_not_written_is_not_mentioned():
    spec = _spec()
    spec["paths"]["/${x}"] = {"get": {"servers": [{"url": "http://files.test"}]}}
    lines = openapi_to_scenario(spec).skipped
    assert not any("files.test" in line for line in lines)


def test_a_base_url_replaces_the_servers_of_the_operations_too():
    servers = ["http://files.test/up", None]
    report = _many(servers, base_url="http://b.test/x")
    assert (report.scenario["base_url"], _paths(report)) == ("http://b.test", ["/x/p0", "/x/p1"])
    assert report.skipped == []
    # Without a path it replaces an absolute server the same way as at the top level.
    report = _many(servers, base_url="http://b.test")
    assert (report.scenario["base_url"], _paths(report)) == ("http://b.test", ["/p0", "/p1"])
    assert "op0" in report.skipped[0] and "`/up`" in report.skipped[0]
    assert "Add the path" not in report.skipped[0]


def test_an_unusable_list_falls_back_to_the_top_level():
    report = _many(["ftp://files.test/up"])
    assert _paths(report) == ["/v1/p0"]
    assert "servers[] entry ignored" in report.skipped[0]


def test_only_the_operations_name_a_host():
    report = _many(["http://a.test/x", "http://a.test/y"], top=None)
    assert (report.scenario["base_url"], _paths(report)) == ("http://a.test", ["/x/p0", "/y/p1"])
    # A step without a server has no host, so none may be guessed for it.
    assert "base_url" not in _many(["http://a.test/x", None], top=None).scenario
    with pytest.raises(SpecError, match="--base-url"):
        _many(["http://a.test/x", None], top=None, render=openapi_to_url_file)


def test_one_line_for_the_operations_that_share_a_list():
    item = {method: {"operationId": method} for method in ("get", "head", "options", "trace")}
    spec = _spec()
    spec["paths"] = {"/x": {**item, "servers": [{"url": "http://files.test"}]}, "/y": {"get": {}}}
    config = OpenApiImportConfig(methods=("GET", "HEAD", "OPTIONS", "TRACE"))
    (line,) = openapi_to_scenario(spec, config).skipped
    assert "and 1 more: " in line


def test_userinfo_is_not_reported():
    report = _many(["http://alice:private@files.test/up", None])
    assert "private" not in str(report.scenario) + "\n".join(report.summary_lines())
