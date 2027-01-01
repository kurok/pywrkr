"""Tests for `pywrkr openapi-import`.

The generator's whole value rests on one property: it must not produce
plausible-looking garbage. A scenario that benchmarks a 404 handler because a
path parameter was invented is worse than no scenario, so most of what follows
is about which values are taken from the spec and which are surfaced as
placeholders instead.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import web

from pywrkr.config import load_scenario
from pywrkr.main import _build_openapi_import_parser, _run_openapi_import
from pywrkr.openapi_import import (
    SAFE_METHODS,
    OpenApiImportConfig,
    SpecError,
    _schema_allows,
    convert_openapi,
    load_spec,
    openapi_to_scenario,
    openapi_to_url_file,
    select_operations,
)

# ---------------------------------------------------------------------------
# Fixture specs
# ---------------------------------------------------------------------------

WIDGET_SPEC: dict = {
    "openapi": "3.0.3",
    "info": {"title": "Widget API", "version": "1.0.0"},
    "servers": [{"url": "https://api.example.com/v1"}],
    "components": {
        "securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer"}},
        "schemas": {
            "Widget": {
                "type": "object",
                "required": ["sku", "qty"],
                "properties": {
                    "sku": {"type": "string", "example": "ABC-123"},
                    "qty": {"type": "integer", "default": 1},
                    "colour": {"type": "string", "enum": ["red", "blue"]},
                },
            }
        },
    },
    "security": [{"bearerAuth": []}],
    "paths": {
        "/widgets": {
            "get": {
                "operationId": "listWidgets",
                "tags": ["public"],
                "parameters": [
                    {"name": "limit", "in": "query", "schema": {"type": "integer", "default": 25}},
                    {
                        "name": "cursor",
                        "in": "query",
                        "required": True,
                        "schema": {"type": "string"},
                    },
                ],
                "responses": {"200": {"description": "ok"}},
            },
            "post": {
                "operationId": "createWidget",
                "tags": ["public"],
                "requestBody": {
                    "content": {
                        "application/json": {"schema": {"$ref": "#/components/schemas/Widget"}}
                    }
                },
                "responses": {"201": {"description": "created"}},
            },
        },
        "/widgets/{widgetId}": {
            "get": {
                "operationId": "getWidget",
                "tags": ["public"],
                "parameters": [
                    {
                        "name": "widgetId",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ],
                "responses": {"200": {"description": "ok"}},
            },
            "delete": {"operationId": "deleteWidget", "responses": {"204": {"description": ""}}},
        },
        "/admin/flush": {
            "get": {
                "operationId": "flush",
                "tags": ["admin"],
                "responses": {"200": {"description": "ok"}},
            }
        },
    },
}


def write_spec(spec, suffix=".json") -> str:
    """Write a spec to a temp file. A str is written verbatim, a dict as JSON."""
    handle = tempfile.NamedTemporaryFile("w", suffix=suffix, delete=False)
    if isinstance(spec, str):
        handle.write(spec)
    else:
        json.dump(spec, handle)
    handle.close()
    return handle.name


def steps_of(spec=None, **config_kwargs) -> list[dict]:
    report = openapi_to_scenario(spec or WIDGET_SPEC, OpenApiImportConfig(**config_kwargs))
    return report.scenario["steps"]


def step_named(steps, name) -> dict:
    return next(s for s in steps if s["name"] == name)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


class TestLoadSpec(unittest.TestCase):
    def load_text(self, text, suffix=".json"):
        path = write_spec(text, suffix)
        self.addCleanup(os.unlink, path)
        return load_spec(path)

    def test_a_json_spec_loads(self):
        path = write_spec(WIDGET_SPEC)
        self.addCleanup(os.unlink, path)
        self.assertEqual(load_spec(path)["info"]["title"], "Widget API")

    def test_a_yaml_spec_loads(self):
        yaml_text = (
            "openapi: 3.0.3\n"
            "info:\n  title: YAML API\n  version: '1'\n"
            "paths:\n  /ping:\n    get:\n      responses:\n        '200':\n"
            "          description: ok\n"
        )
        self.assertEqual(self.load_text(yaml_text, ".yaml")["info"]["title"], "YAML API")

    def test_a_missing_file_names_the_file(self):
        with self.assertRaises(SpecError) as ctx:
            load_spec("/nonexistent/spec.json")
        self.assertIn("/nonexistent/spec.json", str(ctx.exception))

    def test_swagger_2_is_rejected_with_a_route_forward(self):
        """Half-converting it would silently drop every request body."""
        with self.assertRaises(SpecError) as ctx:
            self.load_text({"swagger": "2.0", "paths": {}})
        message = str(ctx.exception)
        self.assertIn("Swagger 2.0", message)
        self.assertIn("swagger2openapi", message)

    def test_a_non_openapi_document_is_rejected(self):
        with self.assertRaises(SpecError) as ctx:
            self.load_text({"hello": "world"})
        self.assertIn("openapi", str(ctx.exception))

    def test_a_future_major_version_is_rejected(self):
        with self.assertRaises(SpecError) as ctx:
            self.load_text({"openapi": "4.0.0", "paths": {}})
        self.assertIn("4.0.0", str(ctx.exception))

    def test_openapi_31_is_accepted(self):
        self.assertEqual(self.load_text({"openapi": "3.1.0", "paths": {}})["openapi"], "3.1.0")

    def test_a_spec_without_paths_is_rejected(self):
        with self.assertRaises(SpecError) as ctx:
            self.load_text({"openapi": "3.0.0"})
        self.assertIn("paths", str(ctx.exception))

    def test_a_root_level_array_is_rejected_by_type(self):
        path = write_spec("[1, 2, 3]", ".json")
        self.addCleanup(os.unlink, path)
        with self.assertRaises(SpecError) as ctx:
            load_spec(path)
        self.assertIn("got list", str(ctx.exception))

    def test_malformed_json_reports_where(self):
        path = write_spec("{not json at all", ".json")
        self.addCleanup(os.unlink, path)
        with self.assertRaises(SpecError) as ctx:
            load_spec(path)
        self.assertIn(path, str(ctx.exception))

    def test_an_unsupported_location_scheme_is_rejected(self):
        with self.assertRaises(SpecError) as ctx:
            load_spec("ftp://example.com/spec.json")
        self.assertIn("ftp", str(ctx.exception))


class TestRemoteFetch(unittest.TestCase):
    def test_an_http_error_is_reported_with_the_status(self):
        import urllib.error

        error = urllib.error.HTTPError("http://x/spec.json", 404, "Not Found", {}, None)
        with patch("pywrkr.openapi_import._open_spec", side_effect=error):
            with self.assertRaises(SpecError) as ctx:
                load_spec("http://x/spec.json")
        self.assertIn("404", str(ctx.exception))

    def test_a_connection_failure_is_reported(self):
        import urllib.error

        with patch(
            "pywrkr.openapi_import._open_spec", side_effect=urllib.error.URLError("refused")
        ):
            with self.assertRaises(SpecError) as ctx:
                load_spec("http://x/spec.json")
        self.assertIn("could not fetch", str(ctx.exception))

    def test_the_timeout_is_passed_through(self):
        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, size=-1):
                return json.dumps(WIDGET_SPEC).encode()

        def fake_urlopen(request, timeout=None, context=None):
            captured["timeout"] = timeout
            captured["context"] = context
            return FakeResponse()

        with patch("pywrkr.openapi_import._open_spec", fake_urlopen):
            load_spec("http://x/spec.json", timeout=7.5)
        self.assertEqual(captured["timeout"], 7.5)
        # Plain http needs no TLS context; https is covered below.
        self.assertIsNone(captured["context"])

    def test_https_honours_the_ssl_config(self):
        from pywrkr.config import SSLConfig

        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, size=-1):
                return json.dumps(WIDGET_SPEC).encode()

        def fake_urlopen(request, timeout=None, context=None):
            captured["context"] = context
            return FakeResponse()

        with patch("pywrkr.openapi_import._open_spec", fake_urlopen):
            load_spec("https://x/spec.json", ssl_config=SSLConfig(verify=True))
        self.assertTrue(captured["context"].check_hostname)

        with patch("pywrkr.openapi_import._open_spec", fake_urlopen):
            load_spec("https://x/spec.json", ssl_config=SSLConfig(verify=False))
        self.assertFalse(captured["context"].check_hostname)


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


class TestSelection(unittest.TestCase):
    def test_only_safe_methods_by_default(self):
        """A scenario that DELETEs its way through an API is not a default."""
        steps = steps_of()
        self.assertEqual({s["method"] for s in steps}, {"GET"})
        self.assertEqual(SAFE_METHODS, ("GET", "HEAD"))

    def test_the_skipped_mutating_operations_are_reported_not_silent(self):
        report = openapi_to_scenario(WIDGET_SPEC)
        joined = " ".join(report.skipped)
        self.assertIn("2 mutating operation(s)", joined)
        self.assertIn("--method POST", joined)

    def test_mutating_methods_are_included_when_named(self):
        steps = steps_of(methods=("GET", "POST"))
        self.assertIn("POST", {s["method"] for s in steps})

    def test_include_and_exclude_filter_by_path(self):
        self.assertEqual(
            [s["path"] for s in steps_of(exclude_patterns=["/admin"])],
            ["/v1/widgets?limit=25&cursor=${cursor}", "/v1/widgets/${widgetId}"],
        )
        self.assertEqual([s["name"] for s in steps_of(include_patterns=["/admin"])], ["flush"])

    def test_exclude_wins_over_include(self):
        self.assertEqual(steps_of(include_patterns=["/widgets"], exclude_patterns=["/widgets"]), [])

    def test_tags_filter_operations(self):
        self.assertEqual([s["name"] for s in steps_of(tags=["admin"])], ["flush"])
        self.assertNotIn("flush", [s["name"] for s in steps_of(tags=["public"])])

    def test_tag_matching_is_case_insensitive(self):
        self.assertEqual([s["name"] for s in steps_of(tags=["ADMIN"])], ["flush"])

    def test_an_invalid_pattern_is_a_spec_error_not_a_traceback(self):
        with self.assertRaises(SpecError) as ctx:
            steps_of(include_patterns=["[unclosed"])
        self.assertIn("Invalid pattern", str(ctx.exception))

    def test_selecting_nothing_says_so(self):
        report = openapi_to_scenario(WIDGET_SPEC, OpenApiImportConfig(tags=["nope"]))
        self.assertEqual(report.scenario["steps"], [])
        self.assertTrue(any("No operations matched" in s for s in report.skipped))

    def test_path_level_parameters_are_inherited_by_each_operation(self):
        spec = {
            "openapi": "3.0.0",
            "paths": {
                "/x/{id}": {
                    "parameters": [
                        {
                            "name": "id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string", "example": "abc"},
                        }
                    ],
                    "get": {"operationId": "getX", "responses": {"200": {"description": ""}}},
                }
            },
        }
        self.assertEqual(steps_of(spec)[0]["path"], "/x/abc")

    def test_operations_are_emitted_in_a_stable_order(self):
        first = [s["name"] for s in steps_of()]
        second = [s["name"] for s in steps_of()]
        self.assertEqual(first, second)
        self.assertEqual(
            first, sorted(first, key=lambda n: [s["name"] for s in steps_of()].index(n))
        )

    def test_select_operations_returns_operation_objects(self):
        operations, _ = select_operations(WIDGET_SPEC, OpenApiImportConfig())
        self.assertTrue(all(op.method in SAFE_METHODS for op in operations))
        self.assertEqual({op.name for op in operations}, {"flush", "listWidgets", "getWidget"})


# ---------------------------------------------------------------------------
# Value generation — the part that must not invent data
# ---------------------------------------------------------------------------


class TestValueGeneration(unittest.TestCase):
    def test_a_defaulted_query_parameter_uses_its_default(self):
        self.assertIn("limit=25", step_named(steps_of(), "listWidgets")["path"])

    def test_a_required_parameter_with_no_example_becomes_a_placeholder(self):
        """Inventing one produces a scenario that benchmarks a 404 handler."""
        self.assertIn("cursor=${cursor}", step_named(steps_of(), "listWidgets")["path"])

    def test_required_query_and_header_with_null_example_not_dropped(self):
        cases = (
            ({"type": "string", "default": "known"}, "/x?q=known", "known", []),
            ({"type": "string"}, "/x?q=${q}", "${X_Req}", [("query", "q"), ("header", "X_Req")]),
            ({"type": "null"}, "/x?q=${q}", "${X_Req}", [("query", "q"), ("header", "X_Req")]),
            (
                {"type": ["string", "null"], "const": None},
                "/x?q=${q}",
                "${X_Req}",
                [("query", "q"), ("header", "X_Req")],
            ),
        )
        for schema, path, header, placeholders in cases:
            with self.subTest(schema=schema):
                query = {
                    "name": "q",
                    "in": "query",
                    "required": True,
                    "example": None,
                    "schema": schema,
                }
                spec = _one_get(query)
                spec["paths"]["/x"]["get"]["parameters"].append(
                    {**query, "name": "X-Req", "in": "header"}
                )

                report = openapi_to_scenario(spec)

                step = report.scenario["steps"][0]
                self.assertEqual(step["path"], path)
                self.assertEqual(step["headers"], {"X-Req": header})
                self.assertEqual([(p.location, p.name) for p in report.placeholders], placeholders)

    def test_a_required_parameter_uses_the_first_non_null_named_example(self):
        spec = _one_get(
            {
                "name": "q",
                "in": "query",
                "required": True,
                "example": None,
                "examples": {
                    "missing": {"$ref": "#/components/examples/Missing"},
                    "null": {"value": None},
                    "usable": {"value": False},
                },
                "schema": {"type": ["boolean", "null"], "default": True},
            }
        )
        spec["openapi"] = "3.1.0"

        report = openapi_to_scenario(spec)

        self.assertEqual(report.scenario["steps"][0]["path"], "/x?q=false")
        self.assertEqual(report.placeholders, [])

    def test_a_required_parameter_falls_back_past_a_null_schema_example(self):
        spec = _one_get(
            {
                "name": "q",
                "in": "query",
                "required": True,
                "examples": {"null": {"value": None}},
                "schema": {"type": "integer", "nullable": True, "example": None, "default": 0},
            }
        )

        report = openapi_to_scenario(spec)

        self.assertEqual(report.scenario["steps"][0]["path"], "/x?q=0")
        self.assertEqual(report.placeholders, [])

    def test_required_query_with_null_example_and_empty_serialized_fallback_uses_placeholder(self):
        cases = (
            ("array", [], "/x?q=${q}"),
            ("array", [None], "/x?q=${q}"),
            ("object", {"key": None}, "/x?q=${q}"),
            ("string", "", "/x?q="),
        )
        for schema_type, default, expected in cases:
            with self.subTest(default=default):
                spec = _one_get(
                    {
                        "name": "q",
                        "in": "query",
                        "required": True,
                        "example": None,
                        "schema": {"type": schema_type, "default": default},
                    }
                )

                report = openapi_to_scenario(spec)

                self.assertEqual(report.scenario["steps"][0]["path"], expected)
                placeholders = [] if schema_type == "string" else [("query", "q")]
                self.assertEqual([(p.location, p.name) for p in report.placeholders], placeholders)

    def test_a_required_parameter_keeps_a_falsey_top_level_example(self):
        for example, value in ((False, "false"), (0, "0"), ("", "")):
            with self.subTest(example=example):
                spec = _one_get(
                    {
                        "name": "q",
                        "in": "query",
                        "required": True,
                        "example": example,
                        "schema": {"default": "ignored"},
                    }
                )
                self.assertEqual(steps_of(spec)[0]["path"], f"/x?q={value}")

    def test_required_deep_object_fallback_keeps_generated_placeholders_live(self):
        cases = (
            ({"type": "object", "default": {}}, "/x?q=${q}", [("query", "q")]),
            ({"type": "string", "default": "${q}"}, "/x?q=%24%7Bq%7D", []),
        )
        for schema, path, placeholders in cases:
            with self.subTest(schema=schema):
                spec = _one_get(
                    {
                        "name": "q",
                        "in": "query",
                        "required": True,
                        "style": "deepObject",
                        "example": None,
                        "schema": schema,
                    }
                )

                report = openapi_to_scenario(spec)

                self.assertEqual(report.scenario["steps"][0]["path"], path)
                self.assertEqual([(p.location, p.name) for p in report.placeholders], placeholders)

    def test_an_optional_parameter_with_an_explicit_null_example_is_omitted(self):
        spec = _one_get(
            {"name": "q", "in": "query", "example": None, "schema": {"default": "ignored"}}
        )
        report = openapi_to_scenario(spec)
        self.assertEqual(report.scenario["steps"][0]["path"], "/x")
        self.assertEqual(report.placeholders, [])

    def test_a_path_parameter_with_no_example_becomes_a_placeholder(self):
        self.assertEqual(step_named(steps_of(), "getWidget")["path"], "/v1/widgets/${widgetId}")

    def test_a_path_parameter_with_an_explicit_null_example_keeps_its_placeholder(self):
        spec = _one_get(
            {"name": "id", "in": "path", "example": None, "schema": {"default": "ignored"}}
        )
        spec["paths"]["/x/{id}"] = spec["paths"].pop("/x")
        self.assertEqual(steps_of(spec)[0]["path"], "/x/${id}")

    def test_a_placeholder_is_written_once_not_nested(self):
        """`${name}` is itself a braced group; rescanning yields `$${name}`."""
        path = step_named(steps_of(), "getWidget")["path"]
        self.assertNotIn("$$", path)

    def test_every_placeholder_is_listed_in_the_report(self):
        report = openapi_to_scenario(WIDGET_SPEC)
        names = [p.name for p in report.placeholders]
        self.assertEqual(sorted(names), ["cursor", "widgetId"])
        self.assertTrue(all(p.hint for p in report.placeholders))

    def test_the_report_names_the_step_and_the_location(self):
        report = openapi_to_scenario(WIDGET_SPEC)
        rendered = [str(p) for p in report.placeholders]
        self.assertTrue(any("listWidgets: query `cursor`" in line for line in rendered))
        self.assertTrue(any("getWidget: path `widgetId`" in line for line in rendered))

    def test_an_example_beats_a_default(self):
        spec = _one_get(
            {
                "name": "q",
                "in": "query",
                "example": "shown",
                "schema": {"type": "string", "default": "hidden"},
            }
        )
        self.assertIn("q=shown", steps_of(spec)[0]["path"])

    def test_a_default_beats_an_enum(self):
        spec = _one_get(
            {
                "name": "q",
                "in": "query",
                "schema": {"type": "string", "default": "d", "enum": ["e1", "e2"]},
            }
        )
        self.assertIn("q=d", steps_of(spec)[0]["path"])

    def test_an_enum_supplies_its_first_value(self):
        spec = _one_get(
            {
                "name": "q",
                "in": "query",
                "required": True,
                "schema": {"type": "string", "enum": ["first", "second"]},
            }
        )
        self.assertIn("q=first", steps_of(spec)[0]["path"])

    def test_an_optional_parameter_with_nothing_to_go_on_is_dropped_not_guessed(self):
        """A stub query value would change what is being benchmarked."""
        spec = _one_get({"name": "q", "in": "query", "schema": {"type": "string"}})
        step = steps_of(spec)[0]
        self.assertNotIn("q=", step["path"])
        self.assertEqual(openapi_to_scenario(spec).placeholders, [])

    def test_a_header_parameter_lands_in_headers(self):
        spec = _one_get({"name": "X-Trace", "in": "header", "example": "abc"})
        self.assertEqual(steps_of(spec)[0]["headers"]["X-Trace"], "abc")

    def test_a_boolean_is_rendered_as_json_not_python(self):
        spec = _one_get(
            {"name": "flag", "in": "query", "schema": {"type": "boolean", "default": True}}
        )
        self.assertIn("flag=true", steps_of(spec)[0]["path"])
        self.assertNotIn("flag=True", steps_of(spec)[0]["path"])

    def test_an_undeclared_path_template_still_becomes_a_placeholder(self):
        """A literal `{id}` in the URL would just 404."""
        spec = {
            "openapi": "3.0.0",
            "paths": {
                "/x/{id}": {"get": {"operationId": "g", "responses": {"200": {"description": ""}}}}
            },
        }
        report = openapi_to_scenario(spec)
        self.assertEqual(report.scenario["steps"][0]["path"], "/x/${id}")
        self.assertEqual([p.name for p in report.placeholders], ["id"])

    def test_a_parameter_name_that_is_not_a_valid_variable_is_sanitised(self):
        spec = {
            "openapi": "3.0.0",
            "paths": {
                "/x/{user-id}": {
                    "get": {"operationId": "g", "responses": {"200": {"description": ""}}}
                }
            },
        }
        self.assertEqual(openapi_to_scenario(spec).scenario["steps"][0]["path"], "/x/${user_id}")


class _CountedSchema(dict):
    type_reads = 0

    def get(self, key, default=None):
        if key == "type":
            self.type_reads += 1
        return super().get(key, default)


class TestSchemaAllows(unittest.TestCase):
    def test_reuses_a_shared_positive_composition_result_within_each_call(self):
        intermediate = _CountedSchema(allOf=[{"type": "null"}])
        spec = {"components": {"schemas": {"Maybe": intermediate}}}
        refs = [
            {"$ref": "#/components/schemas/Maybe"},
            {"$ref": "#/components/schemas/Maybe"},
        ]

        self.assertTrue(_schema_allows({"allOf": refs}, "null", spec))
        self.assertEqual(intermediate.type_reads, 1)

    def test_reuses_a_shared_negative_result_within_each_call(self):
        label = _CountedSchema(type="string")
        spec = {
            "components": {
                "schemas": {
                    "Label": label,
                    "DisplayLabel": {"$ref": "#/components/schemas/Label"},
                }
            }
        }
        schema = {
            "anyOf": [
                {"$ref": "#/components/schemas/Label"},
                {"$ref": "#/components/schemas/DisplayLabel"},
            ]
        }

        self.assertFalse(_schema_allows(schema, "null", spec))
        self.assertEqual(label.type_reads, 1)
        label["nullable"] = True
        self.assertTrue(_schema_allows(schema, "null", spec))

    def test_compositions_stop_when_the_result_is_known(self):
        for key, wanted, first, expected in (
            ("anyOf", "string", {"type": "string"}, True),
            ("oneOf", "string", {"type": ["string", "null"]}, True),
            ("allOf", "string", {"type": "string"}, True),
            ("allOf", "null", {"type": "integer"}, False),
        ):
            with self.subTest(key=key, wanted=wanted):
                unused = _CountedSchema(type="null")
                self.assertIs(_schema_allows({key: [first, unused]}, wanted, {}), expected)
                self.assertEqual(unused.type_reads, 0)

    def test_a_shared_result_depends_on_remaining_composition_depth(self):
        spec = {"components": {"schemas": {"Maybe": {"oneOf": [{"type": "null"}]}}}}
        shallow = {"$ref": "#/components/schemas/Maybe"}
        deep = {"anyOf": [shallow]}

        self.assertTrue(_schema_allows({"anyOf": [deep, shallow]}, "null", spec, depth=6))
        self.assertFalse(_schema_allows({"allOf": [shallow, deep]}, "null", spec, depth=6))

    def test_the_ref_depth_limit_applies_to_each_path_to_a_shared_schema(self):
        direct = {"$ref": "#/components/schemas/Maybe"}
        alias = {"$ref": "#/components/schemas/Alias"}
        spec = {
            "components": {
                "schemas": {
                    "Alias": direct,
                    "Maybe": {"type": "null"},
                }
            }
        }
        with patch("pywrkr.openapi_import._MAX_REF_DEPTH", 8):
            self.assertTrue(_schema_allows({"allOf": [direct, alias]}, "null", spec, depth=5))
            self.assertFalse(_schema_allows({"allOf": [direct, alias]}, "null", spec, depth=6))

    def test_a_composition_cycle_can_still_use_a_matching_alternative(self):
        ref = {"$ref": "#/components/schemas/Node"}
        node = {"anyOf": [ref, {"type": "string"}]}
        spec = {"components": {"schemas": {"Node": node}}}

        self.assertTrue(_schema_allows(ref, "string", spec))
        self.assertFalse(_schema_allows(ref, "null", spec))


class TestBodyGeneration(unittest.TestCase):
    def body(self, spec=None) -> dict:
        return step_named(steps_of(spec, methods=("GET", "POST")), "createWidget")["body"]

    def test_a_ref_is_resolved_and_the_body_generated(self):
        self.assertEqual(self.body(), {"sku": "ABC-123", "qty": 1, "colour": "red"})

    def test_schema_examples_defaults_and_enums_are_all_honoured(self):
        body = self.body()
        self.assertEqual(body["sku"], "ABC-123")  # example
        self.assertEqual(body["qty"], 1)  # default
        self.assertEqual(body["colour"], "red")  # first enum

    def test_a_media_type_example_beats_the_schema(self):
        spec = json.loads(json.dumps(WIDGET_SPEC))
        media = spec["paths"]["/widgets"]["post"]["requestBody"]["content"]["application/json"]
        media["example"] = {"sku": "OVERRIDE"}
        self.assertEqual(self.body(spec), {"sku": "OVERRIDE"})

    def test_a_nullable_json_body_keeps_an_explicit_null_example(self):
        spec = json.loads(json.dumps(WIDGET_SPEC))
        media = spec["paths"]["/widgets"]["post"]["requestBody"]["content"]["application/json"]
        media.update(example=None, schema={"type": "object", "nullable": True, "default": {}})

        self.assertEqual(self.body(spec), "null")

    def test_body_media_type_satisfies_required_null_content_type(self):
        spec = json.loads(json.dumps(WIDGET_SPEC))
        post = spec["paths"]["/widgets"]["post"]
        post["parameters"] = [
            {
                "name": "content-type",
                "in": "header",
                "required": True,
                "example": None,
                "schema": {"type": "string"},
            }
        ]

        report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))

        step = report.scenario["steps"][0]
        self.assertEqual(step["headers"]["Content-Type"], "application/json")
        self.assertEqual(report.placeholders, [])

    def test_a_string_example_in_a_referenced_composition_is_json_encoded(self):
        spec = json.loads(json.dumps(WIDGET_SPEC))
        spec["components"]["schemas"]["Label"] = {"type": "string"}
        media = spec["paths"]["/widgets"]["post"]["requestBody"]["content"]["application/json"]
        media.update(
            schema={"allOf": [{"$ref": "#/components/schemas/Label"}, {"maxLength": 10}]},
            example="42",
        )

        self.assertEqual(self.body(spec), '"42"')

    def test_a_required_field_with_no_example_becomes_a_placeholder_in_the_body(self):
        spec = json.loads(json.dumps(WIDGET_SPEC))
        schema = spec["components"]["schemas"]["Widget"]
        schema["properties"]["owner"] = {}
        schema["required"].append("owner")
        report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))
        body = report.scenario["steps"][0]["body"]
        self.assertEqual(body["owner"], "${owner}")
        self.assertIn("owner", [p.name for p in report.placeholders])
        self.assertIn("body", [p.location for p in report.placeholders])

    def test_a_non_json_body_is_skipped_and_reported(self):
        spec = json.loads(json.dumps(WIDGET_SPEC))
        spec["paths"]["/widgets"]["post"]["requestBody"]["content"] = {
            "application/xml": {"schema": {"type": "string"}}
        }
        report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))
        self.assertNotIn("body", report.scenario["steps"][0])
        self.assertTrue(any("only JSON bodies" in s for s in report.skipped))

    def test_a_uuid_format_uses_the_generator_not_a_fixed_value(self):
        """A fixed uuid in a create body makes every virtual user collide."""
        spec = {
            "openapi": "3.0.0",
            "paths": {
                "/x": {
                    "post": {
                        "operationId": "p",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["id"],
                                        "properties": {"id": {"type": "string", "format": "uuid"}},
                                    }
                                }
                            }
                        },
                        "responses": {"201": {"description": ""}},
                    }
                }
            },
        }
        self.assertEqual(steps_of(spec, methods=("POST",))[0]["body"], {"id": "${uuid()}"})

    def test_a_generator_placeholder_is_not_reported_as_needing_input(self):
        spec = {
            "openapi": "3.0.0",
            "paths": {
                "/x": {
                    "post": {
                        "operationId": "p",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["id"],
                                        "properties": {"id": {"type": "string", "format": "uuid"}},
                                    }
                                }
                            }
                        },
                        "responses": {"201": {"description": ""}},
                    }
                }
            },
        }
        report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))
        # The body really does carry a `${...}`, so there is something to get
        # wrong -- it is just one that resolves itself.
        self.assertEqual(report.scenario["steps"][0]["body"], {"id": "${uuid()}"})
        self.assertEqual(report.placeholders, [])

    def test_a_bare_body_placeholder_is_still_reported(self):
        """The generator-call exemption must not swallow real placeholders."""
        from pywrkr.openapi_import import _find_placeholders

        self.assertEqual(_find_placeholders({"a": "${token}"}), ["token"])
        self.assertEqual(_find_placeholders({"a": "${uuid()}"}), [])
        self.assertEqual(
            sorted(_find_placeholders(["${x}", {"y": "${randint(1,9)}"}, "${z}"])), ["x", "z"]
        )

    def test_a_nested_object_is_built_recursively(self):
        spec = {
            "openapi": "3.0.0",
            "paths": {
                "/x": {
                    "post": {
                        "operationId": "p",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "inner": {
                                                "type": "object",
                                                "properties": {
                                                    "n": {"type": "integer", "default": 7}
                                                },
                                            }
                                        },
                                    }
                                }
                            }
                        },
                        "responses": {"201": {"description": ""}},
                    }
                }
            },
        }
        self.assertEqual(steps_of(spec, methods=("POST",))[0]["body"], {"inner": {"n": 7}})


class TestRefResolution(unittest.TestCase):
    def _spec_with_schema_ref(self, ref: str, property_name: str) -> dict:
        return {
            "openapi": "3.0.0",
            "servers": [{"url": "https://api.example.com"}],
            "components": {
                "schemas": {
                    "Page": {
                        "type": "object",
                        "properties": {property_name: {"type": "integer", "default": 25}},
                    }
                }
            },
            "paths": {
                "/items": {
                    "get": {
                        "parameters": [
                            {
                                "name": "limit",
                                "in": "query",
                                "required": True,
                                "schema": {"$ref": ref},
                            }
                        ],
                        "responses": {"200": {"description": ""}},
                    }
                }
            },
        }

    def test_a_percent_encoded_schema_ref_uses_the_decoded_key(self):
        ref = "#/components/schemas/Page/properties/page%20size"
        spec = self._spec_with_schema_ref(ref, "page size")
        spec["components"]["schemas"]["Page"]["properties"]["page%20size"] = {
            "type": "integer",
            "default": 99,
        }
        report = openapi_to_scenario(spec)
        self.assertEqual(report.scenario["steps"][0]["path"], "/items?limit=25")
        self.assertEqual(report.placeholders, [])
        self.assertEqual(report.skipped, [])

    def test_a_percent_encoded_schema_ref_uses_its_default_in_url_file(self):
        spec = self._spec_with_schema_ref(
            "#/components/schemas/Page/properties/page%20size", "page size"
        )
        report = openapi_to_url_file(spec)
        self.assertEqual(report.scenario["_url_file"], "https://api.example.com/items?limit=25\n")
        self.assertEqual(report.placeholders, [])
        self.assertEqual(report.skipped, [])

    def test_a_local_fragment_is_decoded_once_before_pointer_processing(self):
        for ref, property_name in (
            ("#/components/schemas/Page/properties/caf%C3%A9+size", "café+size"),
            ("#/components/schemas/Page/properties/page%2520size", "page%20size"),
            ("#/components/schemas/Page/properties/a%7E1b%7E01", "a/b~1"),
            ("#%2Fcomponents%2Fschemas%2FPage%2Fproperties%2Fsize", "size"),
        ):
            with self.subTest(ref=ref):
                spec = self._spec_with_schema_ref(ref, property_name)
                report = openapi_to_scenario(spec)
                self.assertEqual(report.scenario["steps"][0]["path"], "/items?limit=25")
                self.assertEqual(report.placeholders, [])
                self.assertEqual(report.skipped, [])

    def _spec_with_parameter_ref(self, ref: str) -> dict:
        return {
            "openapi": "3.0.0",
            "paths": {
                "/source": {
                    "get": {
                        "parameters": [
                            {
                                "name": "limit",
                                "in": "query",
                                "required": True,
                                "schema": {"type": "integer", "default": 25},
                            }
                        ],
                        "responses": {"200": {"description": ""}},
                    }
                },
                "/copy": {
                    "get": {
                        "operationId": "copy",
                        "parameters": [{"$ref": ref}],
                        "responses": {"200": {"description": ""}},
                    }
                },
            },
        }

    def test_a_ref_to_the_first_parameter_in_an_array_uses_its_default(self):
        spec = self._spec_with_parameter_ref("#/paths/~1source/get/parameters/0")
        report = openapi_to_scenario(spec)
        self.assertEqual(step_named(report.scenario["steps"], "copy")["path"], "/copy?limit=25")
        self.assertEqual(report.skipped, [])

    def test_a_ref_to_a_nonzero_array_index_uses_the_selected_parameter(self):
        spec = self._spec_with_parameter_ref("#/paths/~1source/get/parameters/1")
        spec["paths"]["/source"]["get"]["parameters"].append(
            {"name": "offset", "in": "query", "schema": {"type": "integer", "default": 50}}
        )
        report = openapi_to_scenario(spec)
        self.assertEqual(step_named(report.scenario["steps"], "copy")["path"], "/copy?offset=50")
        self.assertEqual(report.skipped, [])

    def test_a_ref_to_a_numeric_object_key_uses_the_key_verbatim(self):
        spec = self._spec_with_parameter_ref("#/components/parameters/01")
        spec["components"] = {
            "parameters": {
                "01": {
                    "name": "offset",
                    "in": "query",
                    "schema": {"type": "integer", "default": 50},
                }
            }
        }
        report = openapi_to_scenario(spec)
        self.assertEqual(step_named(report.scenario["steps"], "copy")["path"], "/copy?offset=50")
        self.assertEqual(report.skipped, [])

    def test_a_ref_to_an_invalid_or_missing_array_element_is_reported(self):
        for token in ("00", "+0", "-1", "٠", "9" * 5000, "10", "-", "", "0/missing"):
            ref = f"#/paths/~1source/get/parameters/{token}"
            with self.subTest(token=token[:16]):
                spec = self._spec_with_parameter_ref(ref)
                # Ten elements let two-character tokens reach the syntax check.
                spec["paths"]["/source"]["get"]["parameters"].extend(
                    {
                        "name": f"offset{index}",
                        "in": "query",
                        "schema": {"type": "integer", "default": index},
                    }
                    for index in range(1, 10)
                )
                report = openapi_to_scenario(spec)
                self.assertEqual(step_named(report.scenario["steps"], "copy")["path"], "/copy")
                self.assertEqual(len(report.skipped), 1)
                self.assertIn("GET /copy: parameter skipped", report.skipped[0])
                self.assertIn(f"$ref {ref!r} does not resolve", report.skipped[0])

    def test_invalid_utf8_in_a_fragment_is_reported_as_unresolved(self):
        ref = "#/x-parameters/%FF"
        spec = self._spec_with_parameter_ref(ref)
        spec["x-parameters"] = {
            key: {"name": "limit", "in": "query", "schema": {"default": 99}}
            for key in ("%FF", "\ufffd")
        }

        report = openapi_to_scenario(spec)
        self.assertEqual(step_named(report.scenario["steps"], "copy")["path"], "/copy")
        self.assertEqual(len(report.skipped), 1)
        self.assertIn("GET /copy: parameter skipped", report.skipped[0])
        self.assertIn(f"$ref {ref!r} does not resolve", report.skipped[0])

    def test_a_percent_encoded_hash_does_not_make_a_ref_local(self):
        for ref in ("%23/paths/~1source/get/parameters/0", "other%2Eyaml%23/paths/~1source"):
            with self.subTest(ref=ref):
                report = openapi_to_scenario(self._spec_with_parameter_ref(ref))
                self.assertEqual(step_named(report.scenario["steps"], "copy")["path"], "/copy")
                self.assertEqual(len(report.skipped), 1)
                self.assertIn("single-document refs only", report.skipped[0])

    def test_a_cross_document_ref_is_refused_with_guidance(self):
        spec = {
            "openapi": "3.0.0",
            "paths": {
                "/x": {
                    "get": {
                        "operationId": "g",
                        "parameters": [{"$ref": "other.yaml#/components/parameters/Id"}],
                        "responses": {"200": {"description": ""}},
                    }
                }
            },
        }
        report = openapi_to_scenario(spec)
        self.assertTrue(any("single-document refs only" in s for s in report.skipped))

    def test_a_dangling_ref_names_what_is_missing(self):
        spec = {
            "openapi": "3.0.0",
            "paths": {
                "/x": {
                    "get": {
                        "operationId": "g",
                        "parameters": [{"$ref": "#/components/parameters/Missing"}],
                        "responses": {"200": {"description": ""}},
                    }
                }
            },
        }
        report = openapi_to_scenario(spec)
        self.assertTrue(any("does not resolve" in s for s in report.skipped))

    def test_a_ref_cycle_is_bounded_rather_than_hanging(self):
        spec = {
            "openapi": "3.0.0",
            "components": {
                "schemas": {
                    "A": {"$ref": "#/components/schemas/B"},
                    "B": {"$ref": "#/components/schemas/A"},
                }
            },
            "paths": {
                "/x": {
                    "post": {
                        "operationId": "p",
                        "requestBody": {
                            "content": {
                                "application/json": {"schema": {"$ref": "#/components/schemas/A"}}
                            }
                        },
                        "responses": {"201": {"description": ""}},
                    }
                }
            },
        }
        # Must terminate; the body is simply not generated.
        report = openapi_to_scenario(spec, OpenApiImportConfig(methods=("POST",)))
        self.assertNotIn("body", report.scenario["steps"][0])


class TestAuth(unittest.TestCase):
    def test_recovered_query_placeholders_do_not_share_credential_variables(self):
        cases = (
            (
                {"type": "http", "scheme": "bearer"},
                "token",
                "token",
                "Authorization",
                "Bearer ${token}",
            ),
            (
                {"type": "apiKey", "in": "header", "name": "X-API-Key"},
                "X-API-Key",
                "X_API_Key",
                "X-API-Key",
                "${X_API_Key}",
            ),
        )
        for scheme, query_name, variable, header, credential in cases:
            for public_query in (False, True):
                with self.subTest(scheme=scheme, public_query=public_query):
                    query = {"name": query_name, "in": "query", "required": True, "example": None}
                    spec = _one_get(query)
                    get = spec["paths"]["/x"]["get"]
                    get["parameters"].append({**query, "name": f"{variable}_1"})
                    spec["components"] = {"securitySchemes": {"auth": scheme}}
                    spec["security"] = [{"auth": []}]
                    if public_query:
                        get["security"] = []
                        spec["paths"]["/auth"] = {"get": {"operationId": "auth", "responses": {}}}

                    report = openapi_to_scenario(spec)

                    steps = report.scenario["steps"]
                    query_step = step_named(steps, "g")
                    auth_step = step_named(steps, "auth") if public_query else query_step
                    self.assertEqual(auth_step["headers"], {header: credential})
                    self.assertEqual(
                        query_step["path"],
                        f"/x?{query_name}=${{{variable}_2}}&{variable}_1=${{{variable}_1}}",
                    )
                    self.assertEqual(
                        [p.name for p in report.placeholders], [f"{variable}_2", f"{variable}_1"]
                    )

    def test_null_required_header_fallback_preserves_active_authentication(self):
        cases = (
            ("X-API-Key", {"type": "apiKey", "in": "header", "name": "X-API-Key"}, "sample"),
            ("x-api-key", {"type": "apiKey", "in": "header", "name": "X-API-Key"}, "sample"),
            ("Authorization", {"type": "http", "scheme": "bearer"}, None),
        )
        for name, scheme, default in cases:
            with self.subTest(name=name):
                spec = _one_get(
                    {
                        "name": name,
                        "in": "header",
                        "required": True,
                        "example": None,
                        "schema": {"type": "string", "default": default},
                    }
                )
                spec["components"] = {"securitySchemes": {"auth": scheme}}
                spec["security"] = [{"auth": []}]

                report = openapi_to_scenario(spec)

                expected = (
                    {"Authorization": "Bearer ${token}"}
                    if name == "Authorization"
                    else {"X-API-Key": "${X_API_Key}"}
                )
                self.assertEqual(report.scenario["steps"][0]["headers"], expected)
                self.assertEqual(report.placeholders, [])

    def test_bearer_auth_is_templated_and_explained(self):
        report = openapi_to_scenario(WIDGET_SPEC)
        self.assertEqual(report.scenario["steps"][0]["headers"]["Authorization"], "Bearer ${token}")
        self.assertTrue(any("${token}" in note for note in report.auth_notes))

    def test_no_credentials_are_invented(self):
        """The one thing a generator must never do."""
        rendered = json.dumps(openapi_to_scenario(WIDGET_SPEC).scenario)
        for leaked in ("password", "secret", "hunter2", "changeme"):
            self.assertNotIn(leaked, rendered.lower())

    def test_an_apikey_header_is_templated(self):
        spec = json.loads(json.dumps(WIDGET_SPEC))
        spec["components"]["securitySchemes"] = {
            "key": {"type": "apiKey", "in": "header", "name": "X-API-Key"}
        }
        spec["security"] = [{"key": []}]
        report = openapi_to_scenario(spec)
        self.assertEqual(report.scenario["steps"][0]["headers"]["X-API-Key"], "${X_API_Key}")

    def test_an_apikey_in_the_query_is_reported_rather_than_silently_dropped(self):
        spec = json.loads(json.dumps(WIDGET_SPEC))
        spec["components"]["securitySchemes"] = {
            "key": {"type": "apiKey", "in": "query", "name": "api_key"}
        }
        spec["security"] = [{"key": []}]
        report = openapi_to_scenario(spec)
        self.assertTrue(any("query" in note for note in report.auth_notes))

    def test_an_unsupported_scheme_says_so(self):
        spec = json.loads(json.dumps(WIDGET_SPEC))
        spec["components"]["securitySchemes"] = {"oauth": {"type": "oauth2", "flows": {}}}
        spec["security"] = [{"oauth": []}]
        report = openapi_to_scenario(spec)
        self.assertTrue(any("by hand" in note for note in report.auth_notes))

    def test_no_security_schemes_means_no_auth_headers(self):
        spec = json.loads(json.dumps(WIDGET_SPEC))
        del spec["components"]["securitySchemes"]
        del spec["security"]
        report = openapi_to_scenario(spec)
        self.assertNotIn("headers", report.scenario["steps"][0])
        self.assertEqual(report.auth_notes, [])


class TestScenarioShape(unittest.TestCase):
    def test_the_base_url_comes_from_the_spec_servers_entry(self):
        self.assertEqual(
            openapi_to_scenario(WIDGET_SPEC).scenario["base_url"], "https://api.example.com"
        )

    def test_an_explicit_base_url_overrides_the_spec(self):
        report = openapi_to_scenario(
            WIDGET_SPEC, OpenApiImportConfig(base_url="https://staging.example.com")
        )
        self.assertEqual(report.scenario["base_url"], "https://staging.example.com")

    def test_a_templated_server_url_is_not_used(self):
        """`https://{region}.api.com` is not a URL anything can connect to."""
        spec = json.loads(json.dumps(WIDGET_SPEC))
        spec["servers"] = [{"url": "https://{region}.api.example.com"}]
        self.assertNotIn("base_url", openapi_to_scenario(spec).scenario)

    def test_the_name_defaults_to_the_spec_title(self):
        self.assertEqual(openapi_to_scenario(WIDGET_SPEC).scenario["name"], "Widget API")

    def test_the_name_can_be_overridden(self):
        self.assertEqual(openapi_to_scenario(WIDGET_SPEC, name="Mine").scenario["name"], "Mine")

    def test_assert_status_uses_the_documented_success_code(self):
        steps = steps_of(methods=("GET", "POST"), assert_status=True)
        self.assertEqual(step_named(steps, "listWidgets")["assert_status"], 200)
        self.assertEqual(step_named(steps, "createWidget")["assert_status"], 201)

    def test_assert_status_is_off_by_default(self):
        self.assertNotIn("assert_status", steps_of()[0])

    def test_think_time_is_applied_when_asked(self):
        self.assertEqual(
            openapi_to_scenario(WIDGET_SPEC, OpenApiImportConfig(think_time=1.5)).scenario[
                "think_time"
            ],
            1.5,
        )

    def test_the_step_name_falls_back_to_method_and_path(self):
        spec = {
            "openapi": "3.0.0",
            "paths": {"/x": {"get": {"responses": {"200": {"description": ""}}}}},
        }
        self.assertEqual(steps_of(spec)[0]["name"], "GET /x")


class TestGeneratedScenarioIsValid(unittest.TestCase):
    """The output has to survive the loader it is written for."""

    def test_the_generated_scenario_loads_via_load_scenario(self):
        report = openapi_to_scenario(WIDGET_SPEC, OpenApiImportConfig(methods=("GET", "POST")))
        path = write_spec(report.scenario)
        self.addCleanup(os.unlink, path)
        scenario = load_scenario(path)
        self.assertEqual(len(scenario.steps), len(report.scenario["steps"]))
        self.assertEqual(scenario.name, "Widget API")

    def test_placeholders_survive_as_template_variables(self):
        report = openapi_to_scenario(WIDGET_SPEC)
        path = write_spec(report.scenario)
        self.addCleanup(os.unlink, path)
        scenario = load_scenario(path)
        widget_step = next(s for s in scenario.steps if s.name == "getWidget")
        self.assertIn("${widgetId}", widget_step.path)

    def test_a_scenario_with_assert_status_loads_too(self):
        report = openapi_to_scenario(
            WIDGET_SPEC, OpenApiImportConfig(methods=("GET", "POST"), assert_status=True)
        )
        path = write_spec(report.scenario)
        self.addCleanup(os.unlink, path)
        self.assertEqual(load_scenario(path).steps[0].assert_status, 200)


class TestUrlFileFormat(unittest.TestCase):
    def test_get_urls_are_bare_and_others_carry_the_method(self):
        report = openapi_to_url_file(WIDGET_SPEC, OpenApiImportConfig(methods=("GET", "POST")))
        lines = report.scenario["_url_file"].strip().splitlines()
        self.assertIn("https://api.example.com/v1/admin/flush", lines)
        self.assertIn("POST https://api.example.com/v1/widgets", lines)

    def test_the_report_still_lists_placeholders(self):
        report = openapi_to_url_file(WIDGET_SPEC)
        self.assertTrue(report.placeholders)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class TestCli(unittest.TestCase):
    def setUp(self):
        self.spec_path = write_spec(WIDGET_SPEC)
        self.addCleanup(os.unlink, self.spec_path)
        self.dir = tempfile.mkdtemp()

    def run_cli(self, *argv):
        args = _build_openapi_import_parser().parse_args([self.spec_path, *argv])
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            _run_openapi_import(args)
        return out.getvalue(), err.getvalue()

    def test_the_scenario_goes_to_stdout_by_default(self):
        out, _ = self.run_cli()
        self.assertEqual(json.loads(out)["name"], "Widget API")

    def test_the_needs_input_report_goes_to_stderr(self):
        """So `openapi-import spec.json > scenario.json` still yields valid JSON."""
        out, err = self.run_cli()
        json.loads(out)  # must not be polluted by the report
        self.assertIn("Needs input", err)
        self.assertIn("widgetId", err)

    def test_output_to_a_file(self):
        path = os.path.join(self.dir, "scenario.json")
        out, _ = self.run_cli("-o", path)
        self.assertIn("Wrote scenario to", out)
        with open(path) as f:
            self.assertEqual(json.load(f)["name"], "Widget API")

    def test_the_url_file_format(self):
        out, _ = self.run_cli("--format", "url-file")
        self.assertIn("https://api.example.com/v1/widgets", out)

    def test_flags_reach_the_config(self):
        out, _ = self.run_cli(
            "--method",
            "GET",
            "--method",
            "POST",
            "--exclude",
            "/admin",
            "--base-url",
            "http://localhost:9",
            "--assert-status",
            "--name",
            "Custom",
            "--think-time",
            "2",
        )
        scenario = json.loads(out)
        self.assertEqual(scenario["name"], "Custom")
        self.assertEqual(scenario["base_url"], "http://localhost:9")
        self.assertEqual(scenario["think_time"], 2)
        self.assertIn("POST", {s["method"] for s in scenario["steps"]})
        self.assertNotIn("flush", {s["name"] for s in scenario["steps"]})
        self.assertTrue(all("assert_status" in s for s in scenario["steps"]))

    def test_a_bad_spec_exits_one_with_an_actionable_message(self):
        args = _build_openapi_import_parser().parse_args(["/nope/spec.json"])
        with patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(SystemExit) as ctx:
                _run_openapi_import(args)
        self.assertEqual(ctx.exception.code, 64)
        self.assertIn("/nope/spec.json", err.getvalue())

    def test_the_subcommand_is_reachable_from_main(self):
        from pywrkr.main import main

        path = os.path.join(self.dir, "out.json")
        argv = ["pywrkr", "openapi-import", self.spec_path, "-o", path]
        with (
            patch("sys.argv", argv),
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            main()
        self.assertTrue(os.path.exists(path))


# ---------------------------------------------------------------------------
# Integration: generate from a live app's own spec, then run it
# ---------------------------------------------------------------------------


class TestAgainstLiveApp(unittest.IsolatedAsyncioTestCase):
    """The end-to-end claim: a spec from a running app produces a scenario that runs."""

    async def asyncSetUp(self):
        self.hits: list[str] = []

        async def openapi(request):
            return web.json_response(
                {
                    "openapi": "3.0.3",
                    "info": {"title": "Live API", "version": "1"},
                    "paths": {
                        "/items": {
                            "get": {
                                "operationId": "listItems",
                                "parameters": [
                                    {
                                        "name": "limit",
                                        "in": "query",
                                        "schema": {"type": "integer", "default": 5},
                                    }
                                ],
                                "responses": {"200": {"description": "ok"}},
                            }
                        },
                        "/items/{itemId}": {
                            "get": {
                                "operationId": "getItem",
                                "parameters": [
                                    {
                                        "name": "itemId",
                                        "in": "path",
                                        "required": True,
                                        "schema": {"type": "string", "example": "abc"},
                                    }
                                ],
                                "responses": {"200": {"description": "ok"}},
                            }
                        },
                    },
                }
            )

        async def anything(request):
            self.hits.append(str(request.rel_url))
            return web.json_response({"ok": True})

        app = web.Application()
        app.router.add_get("/openapi.json", openapi)
        app.router.add_get("/items", anything)
        app.router.add_get("/items/{tail}", anything)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def asyncTearDown(self):
        await self.runner.cleanup()

    async def test_spec_from_the_app_becomes_a_scenario_that_runs_against_it(self):
        # In a thread: load_spec blocks, and the app serving the spec runs in
        # this very loop, so a direct call would deadlock until the timeout.
        content, report = await asyncio.to_thread(
            convert_openapi,
            f"{self.base}/openapi.json",
            config=OpenApiImportConfig(base_url=self.base, assert_status=True),
        )
        self.assertEqual(report.placeholders, [], report.summary_lines())

        path = os.path.join(tempfile.mkdtemp(), "scenario.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)

        from pywrkr.api import arun

        result = await arun(self.base, scenario=load_scenario(path), users=2, duration=1.0)
        self.assertGreater(result.total_requests, 0)
        self.assertEqual(result.total_errors, 0, result.error_types)
        # Both generated steps really were exercised against the live app.
        self.assertTrue(any(hit.startswith("/items?") for hit in self.hits), self.hits)
        self.assertTrue(any(hit.startswith("/items/abc") for hit in self.hits), self.hits)


def _one_get(parameter: dict) -> dict:
    """A minimal spec with a single GET carrying one parameter."""
    return {
        "openapi": "3.0.0",
        "paths": {
            "/x": {
                "get": {
                    "operationId": "g",
                    "parameters": [parameter],
                    "responses": {"200": {"description": ""}},
                }
            }
        },
    }


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# url-file rendering
# ---------------------------------------------------------------------------

_PARAM_SPEC = {
    "openapi": "3.0.0",
    "info": {"title": "t", "version": "1"},
    "paths": {
        "/users/{id}": {
            "get": {
                "operationId": "getUser",
                "parameters": [
                    {"name": "id", "in": "path", "required": True, "example": "a b&c"},
                    {"name": "q", "in": "query", "example": "x&y=z"},
                ],
            }
        }
    },
}


class TestUrlFileRendering(unittest.TestCase):
    def test_url_file_without_servers_requires_base_url(self):
        """A url-file has nowhere to put a base URL.

        Without one the file used to contain bare paths like `/users/1`.
        load_url_file accepts those, and the run then failed with an opaque
        connection error -- long after the import appeared to have worked.
        """
        with self.assertRaises(SpecError) as ctx:
            openapi_to_url_file(_PARAM_SPEC)
        self.assertIn("absolute host", str(ctx.exception))

    def test_parameter_values_are_url_encoded(self):
        """Examples and defaults were interpolated raw.

        load_url_file splits a url-file line on whitespace, so a value
        containing a space silently truncated the URL: `/users/a b&c?q=x&y=z`
        was read back as `/users/a`, benchmarking a different request than the
        spec describes.
        """
        spec = dict(_PARAM_SPEC, servers=[{"url": "http://api.example.com"}])
        line = openapi_to_url_file(spec).scenario["_url_file"].strip()

        self.assertEqual(line, "http://api.example.com/users/a%20b%26c?q=x%26y%3Dz")
        self.assertNotIn(" ", line)

    def test_placeholders_are_not_encoded(self):
        """A ${name} marks something the user must supply; it is not a value.

        Percent-encoding the braces would leave a URL nothing substitutes into.
        """
        spec = {
            "openapi": "3.0.0",
            "info": {"title": "t", "version": "1"},
            "servers": [{"url": "http://api.example.com"}],
            "paths": {
                "/users/{id}": {
                    "get": {
                        "operationId": "getUser",
                        "parameters": [
                            {
                                "name": "id",
                                "in": "path",
                                "required": True,
                                "schema": {"type": "string"},
                            }
                        ],
                    }
                }
            },
        }
        line = openapi_to_url_file(spec).scenario["_url_file"].strip()
        self.assertIn("${id}", line)
        self.assertNotIn("%7B", line)
