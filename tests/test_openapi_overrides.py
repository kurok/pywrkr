"""Operation parameters override shared parameters with the same name and location."""

import pytest
import yaml

from pywrkr.openapi_import import openapi_to_scenario, openapi_to_url_file

SPEC = """
openapi: 3.0.3
info: {title: Widgets, version: "1"}
servers: [{url: "http://127.0.0.1:8080"}]
components:
  parameters:
    SharedLimit: {name: limit, in: query, schema: {type: integer}, example: 20}
    OperationId: {name: id, in: path, required: true, schema: {type: integer}, example: 2}
paths:
  /widgets/{id}:
    parameters:
      - {name: id, in: path, required: true, schema: {type: integer}, example: 1}
      - {$ref: "#/components/parameters/SharedLimit"}
      - {name: limit, in: header, schema: {type: integer}, example: 30}
    get:
      parameters:
        - {$ref: "#/components/parameters/OperationId"}
        - {name: limit, in: query, schema: {type: integer}, example: 5}
      responses: {"200": {description: OK}}
"""


@pytest.mark.parametrize("format", ["scenario", "url-file"])
def test_operation_parameters_override_resolved_shared_parameters(format):
    spec = yaml.safe_load(SPEC)

    if format == "scenario":
        step = openapi_to_scenario(spec).scenario["steps"][0]
        assert step["path"] == "/widgets/2?limit=5"
        assert step["headers"] == {"limit": "30"}
    else:
        report = openapi_to_url_file(spec)
        assert report.scenario["_url_file"] == "http://127.0.0.1:8080/widgets/2?limit=5\n"
