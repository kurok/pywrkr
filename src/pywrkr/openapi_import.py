"""Generate a load-test scenario from an OpenAPI document.

``har-import`` covers "I can click through the app in a browser". For an
API-first service there is often no browser flow to record, but an OpenAPI
document already exists -- FastAPI and most modern frameworks publish one for
free. This is the API-first twin: point pywrkr at a spec and get a runnable
scenario skeleton.

The design principle throughout is **be honest about what cannot be inferred**.
A spec says an endpoint takes a ``user_id``; it rarely says which user ids
exist. Guessing produces a scenario that benchmarks a 404 handler, which is
worse than useless because it looks like it worked. So every value that cannot
be read out of the schema becomes a ``${placeholder}`` and is listed in a
"needs input" report, and credentials are never invented.

Two more choices follow from the same principle:

* **Only safe methods by default.** Generating a scenario that DELETEs its way
  through an API because the spec documented the endpoint is not a helpful
  default. Mutating methods require naming them.
* **A bounded in-house reader**, not ``openapi-core``. What is needed here is
  example extraction and single-document ``$ref`` resolution, and a validating
  spec library would add a heavy dependency to a load-testing tool for the
  parts of the spec this never looks at.
"""

from __future__ import annotations

import contextvars
import json
import logging
import math
import re
from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Sequence
from urllib.parse import quote, unquote, urljoin, urlparse, urlsplit

from pywrkr.config import (
    check_header,
    check_url_chars,
    encode_url_chars,
    loggable_url,
    parse_scenario,
    validate_target_url,
)
from pywrkr.http_open import open_http_only, split_userinfo
from pywrkr.input_files import read_input_text
from pywrkr.multi_types import HTTP_METHODS
from pywrkr.terminal import safe_text

logger = logging.getLogger(__name__)

__all__ = [
    "MUTATING_METHODS",
    "OpenApiImportConfig",
    "Operation",
    "SAFE_METHODS",
    "convert_openapi",
    "load_spec",
    "openapi_to_scenario",
    "openapi_to_url_file",
    "select_operations",
]

#: Methods generated unless the user asks for more. Benchmarking a DELETE
#: endpoint has to be a conscious choice, not something a spec walk decides.
SAFE_METHODS = ("GET", "HEAD")

MUTATING_METHODS = ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE")

_ALL_METHODS = tuple(SAFE_METHODS) + MUTATING_METHODS

#: How deep to follow $ref chains before calling it a cycle.
_MAX_REF_DEPTH = 32

#: Stand-in values by JSON Schema type, used only when the schema offers no
#: example, default or enum of its own.
_TYPE_STUBS: dict[str, Any] = {
    "string": "string",
    "integer": 1,
    "number": 1.0,
    "boolean": True,
    "array": [],
    "object": {},
}


class _Generated(str):
    """A ``${...}`` placeholder the importer itself made.

    Only these may stay live in the output. Any other string from the spec is
    data, and the template grammar has no escape for a literal ``${``. A value
    that loses this marker (a copy, a ``str()`` call) is treated as spec text,
    so a mistake fails closed: the value is quoted or the operation skipped.
    """

    __slots__ = ()


#: Formats worth a better stub than the bare type gives.
_FORMAT_STUBS: dict[str, str] = {
    "date": "2024-01-01",
    "date-time": "2024-01-01T00:00:00Z",
    "uuid": _Generated("${uuid()}"),
    "email": "user@example.com",
    "uri": "https://example.com",
    "hostname": "example.com",
    "ipv4": "192.0.2.1",
}


class SpecError(ValueError):
    """A spec that cannot be read, with a pointer to where it went wrong."""


class SpecFetchError(SpecError):
    """A remote spec could not be fetched: refused, timed out, or a 5xx.

    Transient and about the server, not the command line, so the CLI exits 1
    for it. A 4xx answer, and a spec that is fetched but invalid, stay plain
    :class:`SpecError` (the command names the wrong thing).
    """


@dataclass
class OpenApiImportConfig:
    """What to select from the spec and how to render it."""

    methods: tuple[str, ...] = SAFE_METHODS
    include_patterns: list[str] = field(default_factory=list)
    exclude_patterns: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    base_url: "str | None" = None
    assert_status: bool = False
    think_time: float | None = None
    #: The http(s) URL of the document: a relative ``servers[].url`` is resolved against it.
    spec_url: "str | None" = None


@dataclass
class Operation:
    """One selected spec operation, flattened into what a step needs."""

    method: str
    path: str
    operation_id: "str | None" = None
    summary: "str | None" = None
    tags: tuple[str, ...] = ()
    parameters: list[dict] = field(default_factory=list)
    body: Any = None
    body_content_type: "str | None" = None
    body_required: bool = False
    success_status: "int | None" = None
    #: Names of the security schemes it needs; None: the spec's top-level list applies.
    security: "list[str] | None" = None
    #: The ``servers`` of the operation and of its path item, the closest first.
    #: Empty: the top-level list applies.
    servers: "list[list]" = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.operation_id or f"{self.method} {self.path}"


@dataclass
class Placeholder:
    """A value the spec did not supply, surfaced rather than invented."""

    step: str
    location: str  # "path", "query", "header" or "body"
    name: str
    hint: str = ""

    def __str__(self) -> str:
        suffix = f" -- {self.hint}" if self.hint else ""
        return f"{self.step}: {self.location} `{self.name}`{suffix}"


#: How to give a value to a plain ``${name}``. ``--data`` alone cannot: its sets have columns.
_BIND_ADVICE = (
    "with an earlier `extract` step, or change it to `${set.column}` and add a data set with --data"
)


@dataclass
class ImportReport:
    """Everything the caller needs to know about what was and was not inferred."""

    scenario: dict
    placeholders: list[Placeholder] = field(default_factory=list)
    auth_notes: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    #: How the server URL was read, when that is not obvious.
    server_note: "str | None" = None
    output_format: str = "scenario"
    #: How many steps, or lines of a URL file, were written.
    step_count: int = 0
    #: ``scheme://host`` for each step, for the output that can hold more than one.
    step_hosts: "list[str]" = field(default_factory=list)

    def summary_lines(self) -> list[str]:
        """The end-of-run report: what still needs a human."""
        lines: list[str] = []
        if self.server_note:
            lines += [self.server_note, ""]
        if self.auth_notes:
            lines.append("Authentication (no credentials were invented):")
            lines.extend(f"  - {note}" for note in self.auth_notes)
        if self.placeholders:
            lines.append("")
            advice = (
                f"set it {_BIND_ADVICE}"
                if self.output_format == "scenario"
                else "a URL file sends it as literal text, so replace it in the file"
            )
            lines.append(
                f"Needs input -- {len(self.placeholders)} value(s) the spec did not supply. "
                f"Each is a ${{placeholder}}; {advice}:"
            )
            lines.extend(f"  - {p}" for p in self.placeholders)
        if self.skipped:
            lines.append("")
            lines.append("Skipped:")
            lines.extend(f"  - {reason}" for reason in self.skipped)
        return [safe_text(line) for line in lines]


# ---------------------------------------------------------------------------
# Reading the document
# ---------------------------------------------------------------------------


_YAML_TAG = "tag:yaml.org,2002:"

#: The plain values that are not text: type, pattern and possible first characters.
#: Null and booleans as in YAML 1.2. Of the numbers, not ``+1555``, ``007``, ``0x1F``,
#: ``.inf`` or ``12e5``: they are more often an id, and would be sent changed.
_YAML_SCALARS = (
    ("null", re.compile(r"(?:null|Null|NULL|~|)\Z"), ["n", "N", "~", ""]),
    ("bool", re.compile(r"(?:true|True|TRUE|false|False|FALSE)\Z"), list("tTfF")),
    ("int", re.compile(r"-?(?:0|[1-9][0-9]*)\Z"), list("-0123456789")),
    (
        "float",
        re.compile(r"-?(?:\.[0-9]+|(?:0|[1-9][0-9]*)\.[0-9]*)(?:[eE][-+]?[0-9]+)?\Z"),
        list("-.0123456789"),
    ),
)

#: Boolean fields of OpenAPI. Text there means nothing, and ``required: no`` as
#: text would be true, so these still accept the YAML 1.1 words.
_YAML_FLAGS = frozenset(("required", "explode", "nullable", "allowReserved"))
_YAML_FLAG_WORDS = frozenset(("yes", "no", "on", "off"))


def _json_types_loader(yaml: Any) -> Any:
    """A SafeLoader that gives only what JSON can hold, as an OpenAPI document may use.

    A date, a binary value, every mapping key (``200``, ``on``) and a value that
    only YAML 1.1 reads as a boolean or a number (``NO``, ``12:30``) stay the text
    that was written. A value that does not fit its type is an error with a position.
    """

    class _JsonTypesLoader(yaml.SafeLoader):
        yaml_implicit_resolvers = {
            first: [(tag, pattern) for tag, pattern in entries if tag == f"{_YAML_TAG}merge"]
            for first, entries in yaml.SafeLoader.yaml_implicit_resolvers.items()
        }

        def construct_mapping(self, node: Any, deep: bool = False) -> dict:
            if isinstance(node, yaml.MappingNode):
                self.flatten_mapping(node)  # first, because it looks for the "<<" keys
                node.value = [
                    (yaml.ScalarNode(f"{_YAML_TAG}str", key.value, key.start_mark), value)
                    if isinstance(key, yaml.ScalarNode)
                    else (key, value)
                    for key, value in node.value
                ]
                self._read_flags(node)
            return super().construct_mapping(node, deep)

        def _read_flags(self, node: Any) -> None:
            """Give the boolean type to a plain yes/no/on/off where only a boolean fits."""
            fields = {
                key.value: value
                for key, value in node.value
                if isinstance(key, yaml.ScalarNode) and isinstance(value, yaml.ScalarNode)
            }
            wanted = _YAML_FLAGS
            if "type" in fields and fields["type"].value == "boolean":
                wanted = wanted | {"default", "example"}
            for name in wanted & fields.keys():
                value = fields[name]
                if (
                    value.style is None
                    and value.tag == f"{_YAML_TAG}str"
                    and value.value.lower() in _YAML_FLAG_WORDS
                ):
                    value.tag = f"{_YAML_TAG}bool"

        def construct_yaml_float(self, node: Any) -> Any:
            value = super().construct_yaml_float(node)
            return value if math.isfinite(value) else node.value

        def construct_object(self, node: Any, deep: bool = False) -> Any:
            try:
                return super().construct_object(node, deep)
            except (KeyError, IndexError, ValueError):  # !!bool x, !!int "", !!int x, 0x_
                kind = node.tag.removeprefix(_YAML_TAG)
                raise yaml.constructor.ConstructorError(
                    None, None, f"the value is not a valid {kind}", node.start_mark
                ) from None

    for kind, pattern, first in _YAML_SCALARS:
        _JsonTypesLoader.add_implicit_resolver(f"{_YAML_TAG}{kind}", pattern, first)
    _JsonTypesLoader.add_constructor(f"{_YAML_TAG}float", _JsonTypesLoader.construct_yaml_float)
    _JsonTypesLoader.add_constructor(f"{_YAML_TAG}timestamp", yaml.SafeLoader.construct_yaml_str)
    _JsonTypesLoader.add_constructor(f"{_YAML_TAG}binary", yaml.SafeLoader.construct_yaml_str)
    _JsonTypesLoader.add_constructor(f"{_YAML_TAG}set", yaml.SafeLoader.construct_yaml_map)
    return _JsonTypesLoader


#: How much text YAML aliases may add to a document, in characters. Every value
#: counts one more. Aliases of aliases grow by a factor per level, so a few lines
#: could otherwise fill the memory once the example is written out.
_MAX_ALIAS_EXPANSION = 4 * 1024 * 1024


def _alias_expansion(root: Any) -> int:
    """How many characters the aliases below the YAML node *root* stand for.

    Each node is visited once. A node inside itself adds nothing here: it has no
    finished size, and writing it out fails on its own.
    """
    sizes: dict[int, int] = {}  # by id(); 0 while the node is open
    written = 0
    stack = [(root, False)]
    while stack:
        node, children_done = stack.pop()
        pairs = isinstance(node.value, list) and node.value and isinstance(node.value[0], tuple)
        children = [c for pair in node.value for c in pair] if pairs else node.value
        if isinstance(node.value, str):
            children = []
        if children_done:
            sizes[id(node)] = 1 + sum(sizes[id(c)] for c in children)
        elif id(node) not in sizes:
            own = 1 + (len(node.value) if isinstance(node.value, str) else 0)
            written += own
            sizes[id(node)] = 0 if children else own
            if children:
                stack.append((node, True))
                stack.extend((c, False) for c in children)
    return sizes[id(root)] - written


def _parse_document(text: str, origin: str) -> dict:
    """Parse JSON, falling back to YAML."""
    try:
        data = _parse_json_or_yaml(text, origin)
    except RecursionError:
        raise SpecError(f"{origin}: it is nested too deeply") from None
    if not isinstance(data, dict):
        raise SpecError(
            f"{origin}: expected an OpenAPI object at the document root, got {type(data).__name__}"
        )
    return data


def _parse_json_or_yaml(text: str, origin: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        json_error = e
    except ValueError:  # Python's limit for the digits of an integer
        raise SpecError(f"{origin}: a number has too many digits") from None
    try:
        import yaml
    except ImportError:
        raise SpecError(
            f"{origin}: not valid JSON ({json_error.msg} at line {json_error.lineno}), "
            "and pyyaml is not installed to try YAML. Install with: pip install pyyaml"
        ) from None
    try:
        loader = _json_types_loader(yaml)(text)
        try:
            root = loader.get_single_node()
            if root is None:
                return None
            # Before the values are built: a merge key ("<<") already copies there.
            if _alias_expansion(root) > _MAX_ALIAS_EXPANSION:
                raise SpecError(
                    f"{origin}: its YAML aliases expand to more than "
                    f"{_MAX_ALIAS_EXPANSION // (1024 * 1024)} MiB"
                )
            return loader.construct_document(root)
        finally:
            loader.dispose()
    except yaml.YAMLError as yaml_error:
        # PyYAML's full message quotes lines of the document. `problem` can
        # still name a tag or alias token (same as _parse_scenario_content).
        mark = getattr(yaml_error, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        problem = getattr(yaml_error, "problem", None) or getattr(
            yaml_error, "reason", "invalid input"
        )
        raise SpecError(f"{origin}: not valid JSON or YAML{location}: {problem}") from None


#: A spec larger than this is refused (a hostile or broken host could stream forever).
_MAX_SPEC_BYTES = 32 * 1024 * 1024
_MAX_SPEC_REDIRECTS = 5


def _make_redirect_handler():
    """Build the redirect handler (urllib is imported lazily, as in _fetch_remote)."""
    import urllib.request

    class _SpecRedirectHandler(urllib.request.HTTPRedirectHandler):
        """Follow at most five redirects, and only to http(s), never https to http.

        The Authorization header built from the URL's userinfo is added with
        ``add_unredirected_header``, so urllib drops it on every redirect.
        """

        max_redirections = _MAX_SPEC_REDIRECTS

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            old = urlparse(req.full_url).scheme
            new = urlparse(newurl).scheme.lower()
            if new not in ("http", "https"):
                reason = f"redirect to an unsupported scheme {new!r}"
            elif old == "https" and new == "http":
                reason = "redirect from https to http refused"
            else:
                return super().redirect_request(req, fp, code, msg, headers, newurl)

            # urllib only handles the response after redirect_request returns.
            with suppress(OSError):
                fp.close()
            raise SpecError(f"{loggable_url(req.full_url)}: {reason}")

    return _SpecRedirectHandler


def _open_spec(request, timeout: float, context):
    """Open *request* with the redirect rules for a spec."""
    return open_http_only(request, timeout, _make_redirect_handler()(), context)


def _fetch_remote(
    url: str, ssl_config=None, timeout: float = 30.0, allow_insecure_credentials: bool = False
) -> str:
    """Download a spec, honouring --ssl-verify / --ca-bundle.

    ``user:password@`` in the URL is sent as Basic auth on the first request
    only. It is refused over https without certificate verification unless
    ``allow_insecure_credentials`` (or ``ssl_config.allow_insecure_credentials``)
    is set.
    """
    import http.client
    import ssl as ssl_module
    import urllib.error
    import urllib.request

    shown = safe_text(loggable_url(url))
    try:
        is_https = urlparse(url).scheme == "https"
    except ValueError:
        raise SpecError(f"{shown}: not a valid URL") from None
    context: "ssl_module.SSLContext | None" = None
    verified = True
    if is_https:
        if ssl_config is not None:
            from pywrkr.backends import CABundleError, ssl_context_from

            try:
                context = ssl_context_from(ssl_config)
            except CABundleError as e:
                raise SpecError(str(e)) from None
            verified = ssl_config.verify
            allow_insecure_credentials = (
                allow_insecure_credentials or ssl_config.allow_insecure_credentials
            )
        else:
            context = ssl_module.create_default_context()
    try:
        clean_url, authorization = split_userinfo(url)
    except UnicodeError:
        raise SpecError(
            f"{shown}: the user name or password in the URL is not valid UTF-8"
        ) from None
    if authorization and is_https and not verified and not allow_insecure_credentials:
        raise SpecError(
            f"{shown}: refusing to send the user name and password from the URL over TLS "
            "without certificate verification: anyone on the network path could read "
            "them. Use --ssl-verify (or PYWRKR_SSL_VERIFY=1), optionally with --ca-bundle "
            "FILE for a private CA. For a lab host you trust, opt out with "
            "--allow-insecure-credentials (or PYWRKR_ALLOW_INSECURE_CREDENTIALS=1)."
        )
    request = urllib.request.Request(
        clean_url, headers={"Accept": "application/json, text/yaml, */*"}
    )
    if authorization:
        request.add_unredirected_header("Authorization", authorization)
    try:
        with _open_spec(request, timeout, context) as response:
            data = response.read(_MAX_SPEC_BYTES + 1)
            # With a Content-Length, `length` is what is still owed: a server
            # that closed early must not pass for a complete spec.
            short = bool(getattr(response, "length", None)) and len(data) <= _MAX_SPEC_BYTES
        if len(data) > _MAX_SPEC_BYTES:
            raise SpecError(f"{shown}: spec is larger than {_MAX_SPEC_BYTES // (1024 * 1024)} MiB")
        if short:
            raise SpecFetchError(f"{shown}: the spec download was cut short")
        return data.decode("utf-8")
    except SpecError:
        raise
    except urllib.error.HTTPError as e:
        e.close()
        if 300 <= e.code < 400:
            # urllib's own text here spans several lines.
            raise SpecError(
                f"{shown}: too many redirects (more than {_MAX_SPEC_REDIRECTS}) "
                f"or a redirect that cannot be followed (HTTP {e.code})"
            ) from None
        message = f"{shown}: server returned {e.code} {safe_text(e.reason, max_length=200)}"
        if e.code >= 500:
            raise SpecFetchError(message) from None
        raise SpecError(message) from None
    except urllib.error.URLError as e:
        message = f"{shown}: could not fetch the spec: {safe_text(str(e))}"
        if isinstance(e.reason, ssl_module.SSLCertVerificationError):
            message += ". Use --ca-bundle FILE to trust a private CA."
        raise SpecFetchError(message) from None
    except http.client.HTTPException as e:
        # The exception text can quote the URL (InvalidURL), so name the type only.
        raise SpecFetchError(f"{shown}: could not fetch the spec: {type(e).__name__}") from None
    except OSError as e:
        raise SpecFetchError(f"{shown}: could not fetch the spec: {safe_text(str(e))}") from None
    except ValueError as e:
        raise SpecError(f"{shown}: could not fetch the spec: {safe_text(str(e))}") from None


def load_spec(source: str, ssl_config=None, timeout: float = 30.0) -> dict:
    """Load an OpenAPI 3.x document from a path or an http(s) URL.

    Blocking, including the remote fetch. Call it from a thread if you are
    already inside an event loop -- fetching a spec from an app running in the
    same loop would otherwise deadlock until the timeout.

    Swagger 2.0 is rejected rather than half-converted: the parameter model is
    different enough (``body`` parameters, no ``requestBody``, no
    ``components``) that a partial translation would silently drop request
    bodies. Converting properly is a separate job, and public converters
    already do it well.
    """
    try:
        scheme = urlparse(source).scheme
    except ValueError:
        # e.g. an unclosed `[` in the host: the message would not hide userinfo.
        raise SpecError(f"{loggable_url(source)}: not a valid URL") from None
    if scheme in ("http", "https"):
        text = _fetch_remote(source, ssl_config, timeout)
        origin = loggable_url(source)
    elif scheme and len(scheme) > 1:
        raise SpecError(f"Unsupported spec location scheme {scheme!r}: use a path, http or https")
    else:
        # A mistyped URL lands here too, and it can hold credentials.
        shown = loggable_url(source) if any(c in source for c in "?@#;") else source
        try:
            text = read_input_text(source, "Spec file", shown=shown)
        except (OSError, ValueError) as exc:
            raise SpecError(str(exc)) from None
        origin = source

    spec = _parse_document(text, origin)

    if "swagger" in spec and "openapi" not in spec:
        raise SpecError(
            f"{origin}: this is Swagger {safe_text(spec['swagger'], max_length=40)}, "
            "which pywrkr does not read. "
            "Convert it to OpenAPI 3 first (e.g. with swagger2openapi or the "
            "editor.swagger.io converter) and import the result."
        )
    version = str(spec.get("openapi", ""))
    if not version:
        raise SpecError(
            f"{origin}: no `openapi` version field. This does not look like an OpenAPI document."
        )
    if not version.startswith("3."):
        raise SpecError(
            f"{origin}: OpenAPI {safe_text(version, max_length=40)} is not supported; "
            "pywrkr reads 3.0 and 3.1"
        )
    if not isinstance(spec.get("paths"), dict):
        raise SpecError(f"{origin}: no `paths` object, so there is nothing to generate")
    return spec


def _resolve(node: Any, spec: dict, depth: int = 0, siblings: "list[dict] | None" = None) -> Any:
    """Follow a single-document ``$ref``.

    Cross-document refs are out of scope; they are reported where they are
    found rather than resolved to nothing and silently dropped. The keys next to
    each ``$ref`` are added to *siblings*, the closest first.
    """
    if not isinstance(node, dict) or "$ref" not in node:
        return node
    if depth >= _MAX_REF_DEPTH:
        raise SpecError(f"$ref chain longer than {_MAX_REF_DEPTH} hops; the document has a cycle")
    ref = node["$ref"]
    if siblings is not None and len(node) > 1:
        siblings.append({key: value for key, value in node.items() if key != "$ref"})
    pointer = ""
    if isinstance(ref, str) and ref.startswith("#"):
        # Decode the local URI fragment before interpreting JSON Pointer tokens.
        try:
            pointer = unquote(ref[1:], errors="strict")
        except UnicodeDecodeError:
            raise SpecError(f"$ref {ref!r} does not resolve: fragment is not valid UTF-8") from None
    if not pointer.startswith("/"):
        raise SpecError(
            f"Unsupported $ref {ref!r}: pywrkr resolves single-document refs only "
            "(bundle the spec first, e.g. with redocly bundle)"
        )
    target: Any = spec
    for part in pointer[1:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(target, dict) and part in target:
            target = target[part]
            continue
        if isinstance(target, list):
            # Bound the token before converting it to an integer.
            size = len(target)
            if len(part) <= len(str(size)) and re.fullmatch(r"0|[1-9][0-9]*", part):
                index = int(part)
                if index < size:
                    target = target[index]
                    continue
        raise SpecError(f"$ref {ref!r} does not resolve: no {part!r} at that level")
    return _resolve(target, spec, depth + 1, siblings)


#: The keys next to a ``$ref`` that say something about the shape of the value.
_SHAPE_KEYS = frozenset(("properties", "required", "type", "format", "items"))


def _resolve_schema(node: Any, spec: dict, depth: int = 0) -> "tuple[Any, list[dict]]":
    """The schema that *node* stands for, and where to look for its value, in order.

    In OpenAPI 3.1 the keys next to a ``$ref`` apply too, and in 3.0 they do not.
    A value there is meant for this use of the schema, so it comes before the
    target's. Of the other keys, those that the target lacks are added to it. Its
    ``allOf``, ``anyOf`` and ``oneOf`` are not: they would hide the target.
    """
    siblings: list[dict] = []
    schema = _resolve(node, spec, depth, siblings)
    if not isinstance(schema, dict):
        return schema, []
    if not siblings or str(spec.get("openapi", "")).startswith("3.0"):
        return schema, [schema]
    sources = [*siblings, schema]
    if not any(_SHAPE_KEYS & extra.keys() for extra in siblings):
        return schema, sources
    _count_example_data(_BUILT_VALUE_SIZE * len(schema))
    merged = dict(schema)
    for extra in reversed(siblings):
        for key, value in extra.items():
            if key == "properties" and isinstance(value, dict):
                own = merged.get(key)
                merged[key] = {**own, **value} if isinstance(own, dict) else value
            elif key == "required" and isinstance(value, list):
                own = merged.get(key)
                merged[key] = [*own, *value] if isinstance(own, list) else value
            elif key in _SHAPE_KEYS:
                merged.setdefault(key, value)
    return merged, sources


def _typed(value: Any, kind: type, where: str) -> Any:
    """*value* if it is a *kind* (``list`` or ``dict``), or an empty one for nothing.

    A key without a value is null in YAML, and some exporters write an empty map
    as ``[]``. Any other type is an error.
    """
    if value in (None, "", [], {}):
        return kind()
    if not isinstance(value, kind):
        expected = "a list" if kind is list else "an object"
        raise SpecError(f"{where} must be {expected}, got {type(value).__name__}")
    return value


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def _compile(patterns: "Sequence[str]") -> list[re.Pattern[str]]:
    compiled = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern))
        except re.error as e:
            raise SpecError(f"Invalid pattern {pattern!r}: {e}") from None
    return compiled


def select_operations(spec: dict, config: OpenApiImportConfig) -> tuple[list[Operation], list[str]]:
    """Walk the spec and return the operations to generate, plus what was skipped."""
    include = _compile(config.include_patterns)
    exclude = _compile(config.exclude_patterns)
    wanted = {m.upper() for m in config.methods}
    wanted_tags = {t.lower() for t in config.tags}

    operations: list[Operation] = []
    skipped: list[str] = []
    mutating_seen = 0

    for path, path_item in sorted(spec["paths"].items(), key=lambda kv: str(kv[0])):
        # A key without a leading "/" is joined to scheme://host by plain
        # concatenation later, so "7/x" or ".evil.test/x" would change the host.
        if not isinstance(path, str) or not path.startswith("/"):
            skipped.append(
                f"path {path!r}: does not start with '/', as OpenAPI requires; "
                "it could change the target host"
            )
            continue
        if not isinstance(path_item, dict):
            continue
        path_item = _typed(_resolve(path_item, spec), dict, f"path {path!r}")

        for method in _ALL_METHODS:
            raw = path_item.get(method.lower())
            if not isinstance(raw, dict):
                continue
            if method not in wanted:
                if method in MUTATING_METHODS:
                    mutating_seen += 1
                continue
            if exclude and any(p.search(path) for p in exclude):
                continue
            if include and not any(p.search(path) for p in include):
                continue
            tags = _tags(raw, f"{method} {path}")
            if wanted_tags and not ({t.lower() for t in tags} & wanted_tags):
                continue
            shared = _typed(path_item.get("parameters"), list, f"{path}: `parameters`")
            operation = _build_operation(spec, method, path, raw, tags, shared, skipped)
            lists = [holder.get("servers") for holder in (raw, path_item)]
            operation.servers = [
                entries for entries in lists if isinstance(entries, list) and entries
            ]
            operations.append(operation)

    if mutating_seen and not (wanted - set(SAFE_METHODS)):
        skipped.append(
            f"{mutating_seen} mutating operation(s) (POST/PUT/PATCH/DELETE). "
            "Only safe methods are generated by default; add --method POST to include them."
        )
    return operations, skipped


def _tags(raw: dict, where: str) -> tuple[str, ...]:
    return tuple(t for t in _typed(raw.get("tags"), list, f"{where}: `tags`") if isinstance(t, str))


def _build_operation(
    spec: dict,
    method: str,
    path: str,
    raw: dict,
    tags: tuple[str, ...],
    shared_params: list,
    skipped: list[str],
) -> Operation:
    parameters: dict[tuple[str, str], dict] = {}
    own_params = _typed(raw.get("parameters"), list, f"{method} {path}: `parameters`")
    for param in shared_params + own_params:
        try:
            resolved = _resolve(param, spec)
        except SpecError as e:
            skipped.append(f"{method} {path}: parameter skipped ({e})")
            continue
        if isinstance(resolved, dict) and resolved.get("name"):
            key = (str(resolved["name"]), str(resolved.get("in", "query")).lower())
            parameters[key] = resolved

    body, content_type, body_required = _select_body(spec, raw, f"{method} {path}", skipped)
    return Operation(
        method=method,
        path=path,
        operation_id=raw.get("operationId"),
        summary=raw.get("summary"),
        tags=tags,
        parameters=list(parameters.values()),
        body=body,
        body_content_type=content_type,
        body_required=body_required,
        success_status=_success_status(raw),
        security=_security_schemes(raw.get("security")),
    )


def _select_body(spec: dict, raw: dict, where: str, skipped: list[str]):
    """The JSON request body, its content type, and whether the spec requires it."""
    request_body = raw.get("requestBody")
    if not request_body:
        return None, None, False
    try:
        request_body = _resolve(request_body, spec)
    except SpecError as e:
        skipped.append(f"{where}: request body skipped ({e})")
        return None, None, False
    content = _typed(request_body, dict, f"{where}: `requestBody`").get("content")
    if not isinstance(content, dict):
        if request_body.get("required") is True:
            skipped.append(
                f"{where}: request body is required, but the spec has no `content` for it"
            )
        return None, None, False
    valid_types = []
    for media_type, media in content.items():
        if not isinstance(media_type, str):
            skipped.append(f"{where}: request body Content-Type must be a string")
            continue
        try:
            check_header("Content-Type", media_type, f"{where}: request body Content-Type")
        except ValueError as e:
            skipped.append(str(e))
            continue
        media_kind = media_type.partition(";")[0].strip(" \t")
        kind, _, subtype = media_kind.partition("/")
        if not (_is_http_token(kind) and _is_http_token(subtype)):
            skipped.append(f"{where}: request body Content-Type must have a valid type and subtype")
            continue
        valid_types.append(media_type)
        if "json" not in subtype.lower():  # case-insensitive, RFC 9110 8.3.1
            continue
        if not isinstance(media, dict):
            continue
        # A range such as application/*+json is not a content type to send.
        content_type = "application/json" if "*" in media_kind else media_type
        return media, content_type, request_body.get("required") is True
    if valid_types or not content:
        types = ", ".join(sorted(valid_types)) or "none"
        skipped.append(f"{where}: request body is {types}, and only JSON bodies are generated")
    return None, None, False


def _success_status(raw: dict) -> "int | None":
    """The documented 2xx the operation is expected to return."""
    responses = raw.get("responses")
    if not isinstance(responses, dict):
        return None
    codes = []
    for key in responses:
        try:
            code = int(key)
        except (TypeError, ValueError):
            continue
        if 200 <= code < 300:
            codes.append(code)
    return min(codes) if codes else None


# ---------------------------------------------------------------------------
# Value generation
# ---------------------------------------------------------------------------


#: How much example data one import may write, in characters. Schemas that refer
#: to each other grow by a factor per level, and every operation gets a copy.
_MAX_EXAMPLE_DATA = 32 * 1024 * 1024

#: What one value built from a schema counts while it is built: about its size in
#: the indented JSON.
_BUILT_VALUE_SIZE = 16

#: What is left of the limit for the import that runs, and of ``_MAX_FULL_BODIES``;
#: None outside of an import.
_example_data_left: "contextvars.ContextVar[list[int] | None]" = contextvars.ContextVar(
    "example_data_left", default=None
)


def _count_example_data(size: int) -> None:
    left = _example_data_left.get()
    if left is None:
        return
    left[0] -= size
    if left[0] < 0:
        raise SpecError(
            "the examples for the requests would be larger than "
            f"{_MAX_EXAMPLE_DATA // (1024 * 1024)} MiB. Choose fewer operations, "
            "or give the request bodies an example in the spec"
        )


def _written_size(value: Any) -> int:
    """About how many characters *value* takes as JSON.

    Each container is visited once, however often it occurs. One inside itself
    adds nothing here: writing it out fails on its own.
    """
    sizes: dict[int, int] = {}  # by id(); 0 while the container is open

    def size_of(item: Any) -> int:
        if isinstance(item, (dict, list)):
            return sizes[id(item)]
        return 1 + len(item) if isinstance(item, str) else 8

    stack = [(value, False)]
    while stack:
        item, children_done = stack.pop()
        if not isinstance(item, (dict, list)):
            continue
        children = [*item.keys(), *item.values()] if isinstance(item, dict) else item
        if children_done:
            sizes[id(item)] = 2 + sum(map(size_of, children))
        elif id(item) not in sizes:
            sizes[id(item)] = 0
            stack.append((item, True))
            stack.extend((child, False) for child in children)
    return size_of(value)


#: How large one body may get, in the same unit, when it is filled completely, and
#: all of them in one import. Models that refer to each other grow by a factor per
#: level. Beyond this a body is filled less deep, which is not an error.
_MAX_FULL_BODY = 128 * 1024
_MAX_FULL_BODIES = 16 * 1024 * 1024

#: How many levels of properties and array items a value may have.
_MAX_VALUE_DEPTH = 8


def _example_from_schema(
    schema: Any,
    spec: dict,
    depth: int = 0,
    *,
    allow_null: bool = True,
    parents: "tuple[int, ...] | None" = None,
) -> tuple[Any, bool]:
    """Best value the schema itself offers, and whether one was found.

    Examples take precedence over defaults and enum values. A type stub is a
    guess, so it is returned with a false flag. When the caller cannot use null,
    skip null examples, defaults, enum values and constants. *parents* asks for
    a complete value, see :func:`_full_body`: it has the ``id`` of each schema that
    this one is nested in.
    """
    if depth > _MAX_VALUE_DEPTH or schema is None:
        return None, False
    _count_example_data(_BUILT_VALUE_SIZE)
    try:
        schema, sources = _resolve_schema(schema, spec, depth)
    except SpecError:
        return None, False
    if not isinstance(schema, dict):
        return None, False

    for source in sources:
        for single, multiple in (("example", "examples"), ("default", "enum")):
            if single in source and (allow_null or source[single] is not None):
                return source[single], True
            choices = source.get(multiple)
            if isinstance(choices, list):
                for value in choices:
                    if allow_null or value is not None:
                        return value, True
        if "const" in source:
            value = source["const"]
            if (allow_null and value is None) or isinstance(
                value, (str, int, float, bool, list, dict)
            ):
                return value, True

    if parents is not None:
        parents += (id(sources[-1]),)
    for key in ("allOf", "anyOf", "oneOf"):
        options = schema.get(key)
        if isinstance(options, list) and options:
            value, exact = _example_from_schema(
                options[0],
                spec,
                depth + _option_depth(options[0], spec, parents),
                allow_null=allow_null,
                parents=parents,
            )
            # The object's own properties apply next to those of the option.
            if parents is not None and isinstance(schema.get("properties"), dict):
                if isinstance(value, dict):
                    return _object_stub(schema, spec, depth, parents, value), exact
                if value is None and not exact:
                    return _object_stub(schema, spec, depth, parents), False
            return value, exact

    declared = schema.get("type")
    if isinstance(declared, list):  # OpenAPI 3.1 allows a type array
        declared = next((t for t in declared if t != "null"), None)

    if declared == "object" or "properties" in schema:
        return _object_stub(schema, spec, depth, parents), False
    if schema.get("type") in ("null", ["null"]):
        return None, allow_null  # the only value there is
    if declared == "array":
        item, exact = _schema_value(schema.get("items"), spec, depth + 1, parents)
        return ([item] if item is not None or exact else []), False
    fmt = schema.get("format")
    if isinstance(fmt, str) and fmt in _FORMAT_STUBS:
        return _FORMAT_STUBS[fmt], False
    if isinstance(declared, str) and declared in _TYPE_STUBS:
        return _TYPE_STUBS[declared], False
    return None, False


def _option_depth(option: Any, spec: dict, parents: "tuple[int, ...] | None") -> int:
    """How many levels a step into an ``allOf``, ``anyOf`` or ``oneOf`` counts.

    One in a plain value. None in a complete value, which is no deeper for the step,
    so ``Model | None`` nests as far as ``Model``; but one there too for a schema
    inside itself, where only the limit ends the nesting, and in a long row of steps.
    """
    if parents is None or len(parents) > 2 * _MAX_VALUE_DEPTH:
        return 1
    with suppress(SpecError):
        return int(id(_resolve(option, spec)) in parents)
    return 1


def _schema_value(
    schema: Any, spec: dict, depth: int = 0, parents: "tuple[int, ...] | None" = None
) -> tuple[Any, bool]:
    """Like :func:`_example_from_schema`, but null counts only where the schema allows it.

    ``(None, True)`` means that the spec gives null as the value. An empty
    ``example:`` or a null default that the schema does not allow counts as not
    given, so the next source is used.
    """
    value, exact = _example_from_schema(schema, spec, depth, parents=parents)
    if value is not None or not exact or _schema_allows(schema, "null", spec):
        return value, exact
    value, exact = _example_from_schema(schema, spec, depth, allow_null=False, parents=parents)
    return value, exact and value is not None


def _is_stand_in(value: Any) -> bool:
    """Whether *value* says nothing that the spec gave. Also true for an equal example."""
    if isinstance(value, dict):
        return not value
    if isinstance(value, list):
        return all(map(_is_stand_in, value))
    return (
        value is None
        or isinstance(value, _Generated)
        or value in _TYPE_STUBS.values()
        or value in _FORMAT_STUBS.values()
    )


def _merge_stand_ins(base: Any, own: Any) -> Any:
    """One value from two for the same property, where *own* was built from a schema."""
    if isinstance(base, dict) and isinstance(own, dict):
        _count_example_data(_BUILT_VALUE_SIZE * (len(base) + len(own)))
        both = {key: _merge_stand_ins(base[key], own[key]) for key in base.keys() & own.keys()}
        return {**base, **own, **both}
    if own is None or (own in ([], {}) and isinstance(base, (list, dict))):
        return base
    return own if _is_stand_in(base) else base


def _object_stub(
    schema: dict,
    spec: dict,
    depth: int,
    parents: "tuple[int, ...] | None" = None,
    base: "dict | None" = None,
) -> dict:
    """Build an object from its properties, and those of *base*.

    A value that the spec gives replaces the one in *base*. Others are merged.
    """
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return {}
    required = schema.get("required")
    if not isinstance(required, list):
        required = []
    out: dict[str, Any] = {}
    if base:
        _count_example_data(_BUILT_VALUE_SIZE * len(base))
        out.update(base)
    for name, subschema in properties.items():
        value, exact = _schema_value(subschema, spec, depth + 1, parents)
        if base and base.get(name) is not None and not exact:
            value = _merge_stand_ins(base[name], value)
        if value is not None or exact:
            out[name] = value
        elif name in required:
            out[name] = _Generated("${" + _placeholder_name(name) + "}")
    return out


def _placeholder_name(raw: str) -> str:
    """A ``${...}`` name the templating engine will accept."""
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", raw).strip("_")
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"v_{cleaned}" if cleaned else "value"
    return cleaned


def _placeholder_names(raw_names: Iterable[str], reserved: set[str]) -> dict[str, str]:
    """A ``${...}`` name for each of *raw_names*, different for different names.

    ``user-id`` and ``user_id`` both clean up to ``user_id``. The name that needs
    no clean-up keeps it unless reserved. Colliding names get a number.
    """
    unique = list(dict.fromkeys(raw_names))
    names = {raw: raw for raw in unique if raw not in reserved and _placeholder_name(raw) == raw}
    taken = reserved.union(names)
    for raw in unique:
        if raw not in names:
            base = candidate = _placeholder_name(raw)
            number = 1
            while candidate in taken:
                number += 1
                candidate = f"{base}_{number}"
            names[raw] = candidate
            taken.add(candidate)
    return names


#: A ``{name}`` in a path of the spec.
_PATH_TOKEN = re.compile(r"\{([^{}]+)\}")


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------


_BAD_SERVER_NOTE = (
    "servers[] entry ignored: not an http(s) URL or a relative one, or it contains whitespace "
    "or a control character"
)
_UNFILLED_SERVER_NOTE = (
    "servers[] entry ignored: a {variable} in its URL has no usable default. "
    "Pass --base-url with the server's full URL, including its path."
)


def _fill_server_variables(entry: dict, url: str) -> "str | None":
    """*url* with each ``{variable}`` replaced by its default, or None without one."""
    variables = entry.get("variables")
    if not isinstance(variables, dict):
        variables = {}
    for name in dict.fromkeys(_PATH_TOKEN.findall(url)):
        variable = variables.get(name)
        default = variable.get("default") if isinstance(variable, dict) else None
        if isinstance(default, bool) or not isinstance(default, (str, int)):
            return None
        url = url.replace(f"{{{name}}}", str(default))
    return None if "{" in url or "}" in url else url


_ADD_PATH_ADVICE = " Add the path to --base-url if the target needs it."


def _server(
    servers: Any, base_url: "str | None", spec_url: "str | None", skipped: list[str]
) -> "tuple[str, str, str | None] | None":
    """The ``scheme://host`` to request, the path in front of a step, and a note.

    An absolute server URL gives both. A relative one is resolved against
    *spec_url*, where the document came from. *base_url* replaces the scheme and
    host, and also the path when it has one or when the server URL is absolute.
    The host is empty when nothing names one. None: *servers* has no usable entry.
    """
    given = urlsplit(base_url) if base_url else None
    origin = f"{given.scheme}://{given.netloc}" if given else ""
    if given and given.path.rstrip("/"):
        return origin, given.path.rstrip("/"), None

    relative: "tuple[str, str] | None" = None
    for entry in servers if isinstance(servers, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
            continue
        written = entry["url"].strip()
        if not written:
            continue
        url = _fill_server_variables(entry, written)
        if url is None:
            skipped.append(_UNFILLED_SERVER_NOTE)
            continue
        try:
            # Before the join, which would drop a newline without a word.
            check_url_chars(url)
            is_relative = not urlsplit(url).scheme and not url.startswith(("//", "?", "#"))
            if is_relative or (url.startswith("//") and spec_url):
                url = urljoin(spec_url or "http://relative.invalid/", url)
            validate_target_url(url)
        except ValueError:
            skipped.append(_BAD_SERVER_NOTE)
            continue
        server = urlsplit(url)
        # Keep the host spelling and port without needing to decode the userinfo.
        _, at, authority = server.netloc.rpartition("@")
        host, path = f"{server.scheme}://{authority}", server.path.rstrip("/")
        notes = ["Userinfo was stripped from the server URL."] if at else []
        if not is_relative:
            if given:
                if path:
                    notes.append(
                        f"--base-url replaces the server URL of the spec, whose path `{path}` is "
                        f"not in the steps.{_ADD_PATH_ADVICE}"
                    )
                return origin, "", " ".join(notes) or None
            if url != written and "{" in written:
                notes.append(
                    f"The server URL of the spec has variables; their defaults give {host}{path}."
                )
            return host, path, " ".join(notes) or None
        if path:
            notes.append(
                f"The server URL of the spec is relative, so the step paths start with `{path}`."
            )
        note = " ".join(notes)
        if given or spec_url:
            return origin or host, path, note or None
        # No host for it. An absolute entry further on is the better choice.
        relative = relative or (path, note)
    if relative:
        return "", relative[0], relative[1] or None
    return None


@dataclass
class _Place:
    """Where one step goes: ``scheme://host`` and the path in front of its own."""

    host: str
    prefix: str
    #: What to say about a server that is not the one of the document.
    notes: "tuple[str, ...]" = ()


def _place_operations(
    spec: dict, config: OpenApiImportConfig, operations: "list[Operation]", skipped: list[str]
) -> "tuple[str, list[_Place], str | None]":
    """The host for the whole file, the place of each operation, and a note.

    The closest ``servers`` list with a usable entry applies: of the operation, its
    path item or the document.
    """
    given = urlsplit(config.base_url) if config.base_url else None
    # No servers at all means the one server "/", next to the document.
    top_level = spec.get("servers") or ([{"url": "/"}] if config.spec_url else [])
    default = _server(top_level, config.base_url, config.spec_url, skipped)
    host, prefix, note = default or (f"{given.scheme}://{given.netloc}" if given else "", "", None)

    # Operations of one path item share a list, so read it once.
    known: "dict[tuple[int, ...], _Place]" = {}

    def own_place(lists: "list[list]") -> _Place:
        notes: list[str] = []
        for servers in lists:
            found = _server(servers, config.base_url, config.spec_url, notes)
            if found:
                own_host, own_prefix, own_note = found
                if own_note:
                    # Two different paths cannot both go into --base-url.
                    notes.append(own_note.replace(_ADD_PATH_ADVICE, ""))
                # A relative URL has no host of its own.
                return _Place(own_host or host, own_prefix, tuple(notes))
        return _Place(host, prefix, tuple(notes))

    places = []
    for operation in operations:
        key = tuple(map(id, operation.servers))
        if key not in known:
            known[key] = own_place(operation.servers) if key else _Place(host, prefix)
        places.append(known[key])

    if len({_host_key(place.host) for place in places}) == 1 and places[0].host:
        host = places[0].host  # also when it is not the one of the document
    return host, places, note


def _host_key(host: str) -> str:
    """*host* in the form in which two spellings of the same one are equal."""
    host = host.lower()
    default_port = ":443" if host.startswith("https:") else ":80"
    return host.removesuffix(default_port)


def _place_notes(host: str, placed: "list[tuple[str, _Place]]", output_format: str) -> list[str]:
    """Lines about steps with a server of their own, one for all with the same text.

    A scenario has one ``base_url``, so there the steps of another host are named.
    """
    names: dict[str, list[str]] = {}
    for name, place in placed:
        lines = list(place.notes)
        if output_format == "scenario" and _host_key(place.host) != _host_key(host):
            lines.append(
                f"the server in the spec is {place.host}{place.prefix}, but a scenario has one "
                "host for all steps. Import these operations on their own with --include."
            )
        for line in lines:
            names.setdefault(line, []).append(name)
    result = []
    for line, who in names.items():
        more = f" and {len(who) - 3} more" if len(who) > 3 else ""
        result.append(f"{', '.join(who[:3])}{more}: {line}")
    hosts = {_host_key(place.host) for _, place in placed}
    if output_format != "scenario" and len(hosts) > 1:
        result.append(
            f"The file has {len(hosts)} hosts. A credential that you pass with -H or -C goes to "
            "all of them."
        )
    return result


_NO_HEADERS = "a URL file has no headers."
_UNTEMPLATED_AUTH = (
    "`{name}`: its scheme or key name contains '${{', which pywrkr would run as a template, "
    "so no header was generated. Add the credentials by hand."
)
_INVALID_AUTH_NOTE = (
    "`{name}`: the {field} must be an HTTP token, so no header was generated. "
    "Add the credentials by hand."
)


def _is_http_token(value: Any) -> bool:
    """Test HTTP token syntax without quoting the spec value in a diagnostic."""
    if not isinstance(value, str):
        return False
    try:
        check_header(value, "", "HTTP token")
    except ValueError:
        return False
    return True


def _security_schemes(security: Any) -> "list[str] | None":
    """The schemes a ``security`` list names, or None when there is no such list."""
    if not isinstance(security, list):
        return None
    return [
        name for requirement in security if isinstance(requirement, dict) for name in requirement
    ]


def _declares_operation_security(spec: dict) -> bool:
    """Whether any operation of the spec, selected or not, has its own ``security``."""
    for path_item in spec["paths"].values():
        if not isinstance(path_item, dict):
            continue
        path_item = _typed(_resolve(path_item, spec), dict, "a path item")
        for method in _ALL_METHODS:
            raw = path_item.get(method.lower())
            if isinstance(raw, dict) and isinstance(raw.get("security"), list):
                return True
    return False


def _auth_requirements(
    spec: dict, operations: "Sequence[Operation]", output_format: str
) -> tuple[list[dict[str, str]], list[str]]:
    """The templated auth headers of each operation, plus guidance.

    An operation's own ``security`` wins over the top-level list, and an empty one
    makes it public. Credentials are never invented.
    """
    schemes = _typed(spec.get("components"), dict, "`components`").get("securitySchemes")
    if not isinstance(schemes, dict) or not schemes:
        return [{} for _ in operations], []

    default = _security_schemes(spec.get("security"))
    if default is None:
        # Schemes that nothing refers to: assume that every operation needs them.
        default = [] if _declares_operation_security(spec) else list(schemes)

    by_scheme: dict[str, dict[str, str]] = {}
    notes: list[str] = []
    result: list[dict[str, str]] = []
    for operation in operations:
        headers: dict[str, str] = {}
        for name in default if operation.security is None else operation.security:
            if name not in by_scheme:
                try:
                    entry = schemes.get(name)
                    scheme = _resolve(entry, spec)
                    if scheme is not entry and not isinstance(scheme, dict):
                        scheme = {}  # reported as unknown
                    by_scheme[name], note = _scheme_header(name, scheme, output_format)
                except SpecError as e:
                    by_scheme[name], note = {}, f"`{name}`: {e}. Add the credentials by hand."
                if note:
                    notes.append(note)
            headers.update(by_scheme[name])
        result.append(headers)
    return result, notes


def _scheme_header(
    name: str, scheme: Any, output_format: str
) -> "tuple[dict[str, str], str | None]":
    """The header that one security scheme needs, if any, and what to tell the user."""
    if not isinstance(scheme, dict):
        return {}, None
    in_scenario = output_format == "scenario"
    kind = str(scheme.get("type", "")).lower()
    if kind == "http":
        style = scheme.get("scheme", "bearer")
        if isinstance(style, str) and "${" in style:
            return {}, _UNTEMPLATED_AUTH.format(name=name)
        if not _is_http_token(style):
            return {}, _INVALID_AUTH_NOTE.format(name=name, field="HTTP scheme")
        style = style.lower()
        label = style.title()
        what = f"`{name}` is HTTP {style}"
        if not in_scenario:
            return {}, f"{what}: {_NO_HEADERS} Pass it with -H when you run the file."
        return {"Authorization": _Generated(f"{label} ${{token}}")}, (
            f"{what}: the Authorization header is templated as `${{token}}`. Set it {_BIND_ADVICE}."
        )
    if kind == "apikey":
        location = str(scheme.get("in", "header")).lower()
        raw_key = scheme.get("name", "X-API-Key")
        key = str(raw_key)
        if "${" in key:
            return {}, _UNTEMPLATED_AUTH.format(name=name)
        if location == "header" and not _is_http_token(raw_key):
            return {}, _INVALID_AUTH_NOTE.format(name=name, field="apiKey header name")
        what = f"`{name}` is an apiKey in the {location} named `{key}`"
        if location in ("header", "cookie") and not in_scenario:
            option = "-C" if location == "cookie" else "-H"
            return {}, f"{what}: {_NO_HEADERS} Pass it with {option} when you run the file."
        if location != "header":
            todo = {
                "query": f"Add it to the query string of each {'step' if in_scenario else 'URL'}.",
                "cookie": "Add a `Cookie` header to the steps.",
            }.get(location, "Add it by hand.")
            return {}, f"{what}: it is not written. {todo}"
        variable = _placeholder_name(key)
        return {key: _Generated(f"${{{variable}}}")}, (
            f"{what}: templated as `${{{variable}}}`. Set it {_BIND_ADVICE}."
        )
    return {}, (
        f"`{name}` is `{kind or 'unknown'}`, which pywrkr does not template. "
        "Add the credentials by hand."
    )


def openapi_to_scenario(
    spec: dict,
    config: "OpenApiImportConfig | None" = None,
    name: "str | None" = None,
) -> ImportReport:
    """Turn a loaded spec into a scenario dict plus a report of what it could not infer."""
    return _build_report(spec, config, name, "scenario")


def _build_report(
    spec: dict, config: "OpenApiImportConfig | None", name: "str | None", output_format: str
) -> ImportReport:
    """The steps, with a report whose lines are true for a file in *output_format*."""
    config = config or OpenApiImportConfig()
    if config.base_url:
        try:
            validate_target_url(config.base_url, context=" in --base-url")
        except ValueError as e:
            raise SpecError(str(e)) from None
    operations, skipped = select_operations(spec, config)
    auth_headers, auth_notes = _auth_requirements(spec, operations, output_format)
    # Template bindings are shared by every step in the scenario.
    auth_values = {value for headers in auth_headers for value in headers.values()}
    auth_variables = set(_find_placeholders(list(auth_values)))

    # A run uses only scheme://host[:port] of base_url, so a path such as /v1
    # goes into the steps. The step names keep the path the spec declares.
    server_notes: list[str] = []
    host, places, note = _place_operations(spec, config, operations, server_notes)

    steps: list[dict] = []
    placed: list[tuple[str, _Place]] = []
    placeholders: list[Placeholder] = []
    limit = _example_data_left.set([_MAX_EXAMPLE_DATA, _MAX_FULL_BODIES])
    try:
        for operation, headers, place in zip(operations, auth_headers, places, strict=True):
            step = _build_step(
                operation, spec, config, headers, auth_variables, placeholders, skipped
            )
            if step is not None:
                step["path"] = f"{place.prefix}{step['path']}"
                steps.append(step)
                placed.append((str(operation.name), place))
    finally:
        _example_data_left.reset(limit)

    if not operations:
        skipped.append("No operations matched. Check --method, --include/--exclude and --tag.")

    raw_info = spec.get("info")
    info: dict = raw_info if isinstance(raw_info, dict) else {}
    scenario: dict = {
        "name": name or str(info.get("title") or "OpenAPI scenario"),
        "steps": steps,
    }
    skipped.extend(server_notes)
    skipped.extend(_place_notes(host, placed, output_format))
    if host:
        scenario["base_url"] = host
    if config.think_time is not None:
        scenario["think_time"] = config.think_time

    return ImportReport(
        scenario=scenario,
        placeholders=placeholders,
        auth_notes=auth_notes,
        skipped=skipped,
        server_note=note,
        output_format=output_format,
        step_count=len(steps),
        step_hosts=[place.host for _, place in placed],
    )


def _named_example(
    holder: dict, schema: Any, spec: dict, *, allow_null: bool = True
) -> tuple[Any, bool]:
    """The first usable value in the ``examples`` map of a parameter or media type.

    An entry without a ``value`` (an ``externalValue``, for example) and a ``$ref``
    that does not resolve count as not given. So does a null that *schema* does
    not allow or the caller cannot use. The flag says whether there is a value.
    """
    examples = holder.get("examples")
    if not isinstance(examples, dict):
        return None, False
    for entry in examples.values():
        with suppress(SpecError):
            entry = _resolve(entry, spec)
            if not isinstance(entry, dict) or "value" not in entry:
                continue
            value = entry["value"]
            if value is not None or (allow_null and _schema_allows(schema, "null", spec)):
                return value, True
    return None, False


def _full_body(schema: Any, spec: dict) -> "tuple[Any, bool, bool]":
    """The value of a body schema, whether the spec gave it, and whether it is complete.

    A complete value has an object's own properties next to those of its ``allOf``,
    and optional models nested as deep as others. That can be very much larger, so
    it has limits of its own. Over them, fewer levels are tried and added to the
    plain value.
    """
    left = _example_data_left.get() or [_MAX_EXAMPLE_DATA, _MAX_FULL_BODIES]
    for levels in (_MAX_VALUE_DEPTH, 4, 2):
        allowance = min(_MAX_FULL_BODY, left[1])
        budget = [allowance, 0]
        token = _example_data_left.set(budget)
        try:
            full, given = _schema_value(schema, spec, _MAX_VALUE_DEPTH - levels, parents=())
            fits = _written_size(full) <= _MAX_FULL_BODY
        except SpecError:  # over the limit
            fits = False
        finally:
            _example_data_left.reset(token)
            left[1] -= allowance - max(budget[0], 0)
        if fits and levels == _MAX_VALUE_DEPTH:
            return full, given, True
        if fits:
            value, exact = _schema_value(schema, spec)
            return (value, True, False) if exact else (_merge_stand_ins(value, full), given, False)
    value, exact = _schema_value(schema, spec)
    # A large example in the spec is complete all the same.
    return value, exact, exact


def _body_value(operation: Operation, spec: dict) -> "tuple[Any, bool, bool]":
    """The body to send, whether the spec gave it exactly, and whether it is complete."""
    if not isinstance(operation.body, dict):
        return None, False, True
    schema = operation.body.get("schema")
    nullable = _schema_allows(schema, "null", spec)
    example = operation.body.get("example")
    if example is not None or ("example" in operation.body and nullable):
        return example, True, True
    value, given = _named_example(operation.body, schema, spec)
    return (value, True, True) if given else _full_body(schema, spec)


def _schema_allows(schema: Any, wanted: str, spec: dict, depth: int = 0) -> bool:
    """Whether the schema declares the type *wanted* (``"null"`` also by ``nullable``)."""
    memo: dict[tuple[int, str, int], bool] = {}

    def allows(node: Any, depth: int) -> bool:
        if depth > 8:
            return False
        try:
            node = _resolve(node, spec, depth)
        except SpecError:
            return False
        if not isinstance(node, dict):
            return False

        # Aliases share a result after resolution, provided their composition
        # depth is the same. Deeper paths have less room to find a match.
        cache_key = (id(node), wanted, depth)
        cached = memo.get(cache_key)
        if cached is not None:
            return cached

        declared = node.get("type")
        allowed = (
            declared == wanted
            or (isinstance(declared, list) and wanted in declared)
            or (wanted == "null" and node.get("nullable") is True)
        )
        if not allowed:
            for key in ("allOf", "anyOf", "oneOf"):
                options = node.get(key)
                if isinstance(options, list) and options:
                    # Null has to satisfy every part of an allOf.
                    combine = all if key == "allOf" and wanted == "null" else any
                    if combine(allows(option, depth + 1) for option in options):
                        allowed = True
                        break
        memo[cache_key] = allowed
        return allowed

    return allows(schema, depth)


def _body_text(value: Any, operation: Operation, spec: dict) -> Any:
    """The body as the scenario stores it: the runner sends a string verbatim.

    Objects and arrays are JSON-encoded by the runner. A string is encoded here
    only for a JSON media type, and not when it is the JSON text of a value that
    the schema does not call a string.
    """
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str) and not _is_json_type(operation.body_content_type or ""):
        return value
    schema = operation.body.get("schema") if isinstance(operation.body, dict) else None
    return _json_text(value, schema, spec)


def _is_json_type(content_type: str) -> bool:
    media_type = content_type.partition(";")[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


def _json_text(value: Any, schema: Any, spec: dict) -> str:
    """*value* as JSON, unless it is JSON text already and *schema* wants no string."""
    if isinstance(value, str) and not _schema_allows(schema, "string", spec):
        try:
            json.loads(value)
            return value
        except (ValueError, RecursionError):
            pass
    return json.dumps(value)


def _spec_template_location(path: str, headers: dict, body: Any) -> "str | None":
    """Where text from the spec holds a ``${``, or None.

    The template grammar has no escape, so a spec string with ``${`` would run
    as a template. Only strings the importer made (:class:`_Generated`) are
    allowed. The body is walked with an explicit stack, and each container once,
    so a deep or self-referencing (YAML alias) body cannot exhaust the stack or
    the clock.
    """
    if "${" in path:
        return "path"
    for key, value in headers.items():
        for text in (key, value):
            if isinstance(text, str) and not isinstance(text, _Generated) and "${" in text:
                return "header"
    stack: list[Any] = [body]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if not isinstance(node, _Generated) and "${" in node:
                return "body"
        elif isinstance(node, (dict, list, tuple)):
            if id(node) in seen:
                continue
            seen.add(id(node))
            if isinstance(node, dict):
                stack.extend(node.keys())
                stack.extend(node.values())
            else:
                stack.extend(node)
    return None


def _build_step(
    operation: Operation,
    spec: dict,
    config: OpenApiImportConfig,
    auth_headers: dict[str, str],
    auth_variables: set[str],
    placeholders: list[Placeholder],
    skipped: list[str],
) -> "dict | None":
    """One step, or None (with a reason in *skipped*) when the spec holds a template."""
    mark = len(placeholders)
    notes: list[str] = []
    value, exact, complete = _body_value(operation, spec)
    if not complete:
        notes.append(
            f"{operation.name}: the schema of the request body is very large, so nested values may "
            "be missing. Check the body, or give it an example in the spec."
        )
    _count_example_data(_written_size(value))
    has_body = value is not None or exact
    if operation.body_required and not has_body:
        notes.append(
            f"{operation.name}: the request body is required, but the spec gives no usable "
            "value or type for it. Add it by hand."
        )
    content_type = operation.body_content_type if has_body else None
    location = "path" if "${" in operation.path else None
    path = query = ""
    headers: dict[str, str] = {}
    if location is None:
        supplied_headers = {name.lower() for name in auth_headers}
        if content_type:
            supplied_headers.add("content-type")
        path, query, headers = _render_parameters(
            operation, spec, supplied_headers, auth_variables, placeholders, notes
        )
        _count_example_data(sum(map(len, (path, query, *headers.values()))))
        location = _spec_template_location(operation.path, headers, value)
        if location is None and content_type and "${" in content_type:
            location = "header"
    if location is not None:
        del placeholders[mark:]
        # A path key is spec text, so it is named by method or operationId only.
        who = (operation.operation_id or operation.method) if location == "path" else operation.name
        skipped.append(
            f"{who}: the spec's {location} contains '${{', which pywrkr would run as a template"
        )
        return None

    merged = {**auth_headers, **headers}
    try:
        for header, header_value in merged.items():
            check_header(header, header_value, f"{operation.name}: header")
    except ValueError as e:
        del placeholders[mark:]
        skipped.append(str(e))
        return None

    skipped.extend(notes)
    step: dict = {"name": operation.name, "path": path + query, "method": operation.method}
    if content_type:
        merged = {name: val for name, val in merged.items() if name.lower() != "content-type"}
        merged["Content-Type"] = content_type
    if merged:
        step["headers"] = merged

    if has_body:
        step["body"] = _body_text(value, operation, spec)
        for unresolved in _find_placeholders(value):
            placeholders.append(
                Placeholder(operation.name, "body", unresolved, "no example in the schema")
            )
        if not exact and not isinstance(value, (str, int, float, bool)):
            logger.debug("Body for %s built from type stubs", operation.name)

    if config.assert_status and operation.success_status:
        step["assert_status"] = operation.success_status
    return step


def _encode_value(rendered: str, safe: str = "", generated: bool = False) -> str:
    """Percent-encode a parameter value, unless the importer made it a placeholder.

    ``generated`` is set only for the importer's own ``${name}`` marker for
    something the user has to supply. Encoding it would turn the braces into
    %7B/%7D and the substitution would never match. Everything else is spec
    text and is always encoded, whatever it looks like, so it cannot carry a
    placeholder, a space or a line break into a URL.
    """
    if generated:
        return rendered
    return quote(rendered, safe=safe)


#: The style of a parameter that does not name one.
_DEFAULT_STYLES = {"path": "simple", "query": "form", "header": "simple"}

#: How a style writes a value: what comes first, what separates exploded items,
#: whether the parameter name is written, and what separates items otherwise.
_STYLES = {
    ("path", "simple"): ("", ",", False, ","),
    ("path", "label"): (".", ".", False, ","),
    ("path", "matrix"): (";", ";", True, ","),
    ("header", "simple"): ("", ",", False, ","),
    ("query", "form"): ("", "&", True, ","),
    ("query", "spaceDelimited"): ("", "&", True, "%20"),
    ("query", "pipeDelimited"): ("", "&", True, "%7C"),
}


def _serialize_parameter(
    param: dict, location: str, name: str, value: Any
) -> "tuple[str, str | None]":
    """Write *value* the way the parameter's ``style`` and ``explode`` ask for.

    Returns:
        The text, and what was wrong when the style cannot hold the value. The
        value is then written as JSON text. An empty array or object is written
        as nothing, and null items are left out, as in RFC 6570.
    """
    default = _DEFAULT_STYLES[location]
    style = param.get("style") or default
    explode = param.get("explode")
    if not isinstance(explode, bool):
        explode = style == "form"

    def encode(item: Any) -> str:
        if location == "header":  # not part of the URL
            return _stringify(item)
        return _encode_value(_stringify(item), generated=isinstance(item, _Generated))

    deep = location == "query" and style == "deepObject" and isinstance(value, dict)
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    problem = None
    if not deep and (not isinstance(style, str) or (location, style) not in _STYLES):
        problem = f"style {style!r} cannot be used for this value"
    elif any(isinstance(item, (dict, list)) for item in items):
        problem = f"style {style!r} does not define nested values"
    if problem:
        problem += "; it is written as plain text in the default style, so check the step"
        style, deep = default, False
        if isinstance(value, (dict, list)):
            value = _stringify(value)

    if isinstance(value, dict):
        pairs = [(str(k), encode(v)) for k, v in value.items() if v is not None]
        if deep:
            return "&".join(f"{encode(f'{name}[{k}]')}={v}" for k, v in pairs), None
        if explode:
            parts = [f"{encode(k)}={v}" for k, v in pairs]
        else:
            parts = [part for k, v in pairs for part in (encode(k), v)]
    elif isinstance(value, list):
        parts = [encode(item) for item in value if item is not None]
    else:
        parts = [encode(value)]
    if not parts:
        return "", None

    first, separator, named, delimiter = _STYLES[location, style]
    key = f"{encode(name)}=" if named else ""
    if not explode:
        return first + key + delimiter.join(parts), problem
    if isinstance(value, dict):  # its own keys replace the parameter name
        key = ""
    return first + separator.join(key + part for part in parts), problem


def _parameter_content(param: dict) -> "tuple[str, dict] | None":
    """The media type and its object, for a parameter that has ``content``, not a style."""
    content = param.get("content")
    if "schema" in param or not isinstance(content, dict):
        return None
    for media_type, media in content.items():  # there is exactly one
        if isinstance(media_type, str) and isinstance(media, dict):
            return media_type, media
    return None


def _serialize_content(
    content: "tuple[str, dict]", location: str, name: str, value: Any, spec: dict
) -> "tuple[str, str | None]":
    """Like :func:`_serialize_parameter`, for a value in the media type of ``content``."""
    media_type, media = content
    problem = None
    if _is_json_type(media_type):
        text = _json_text(value, media.get("schema"), spec)
    else:
        text = _stringify(value)
        if isinstance(value, (dict, list)):
            problem = (
                f"{media_type} is not a JSON type; the value is written as JSON, so check the step"
            )
    if location == "header":  # not part of the URL
        return text, problem
    text = _encode_value(text)
    return (f"{_encode_value(name)}={text}" if location == "query" else text), problem


def _parameter_value(param: dict, spec: dict, *, allow_null: bool = True) -> tuple[Any, bool]:
    content = _parameter_content(param)
    if content:
        media = content[1]
        value, exact = _given_value(media, media.get("schema"), spec, allow_null)
        if exact and value is not None:
            return value, True
        # Not valid beside `content`, but a value all the same.
        found = _given_value(param, param, spec, allow_null)
        return found if found[1] else (value, exact)
    return _given_value(param, param.get("schema", param), spec, allow_null)


def _given_value(holder: dict, schema: Any, spec: dict, allow_null: bool) -> tuple[Any, bool]:
    """The value of a parameter or of its media type: its own example, then the schema's."""
    if "example" in holder and (allow_null or holder["example"] is not None):
        return holder["example"], True
    value, exact = _named_example(holder, schema, spec, allow_null=allow_null)
    if exact:
        return value, True
    return _example_from_schema(schema, spec, allow_null=allow_null)


def _render_parameters(
    operation: Operation,
    spec: dict,
    supplied_headers: set[str],
    auth_variables: set[str],
    placeholders: list[Placeholder],
    notes: list[str],
) -> tuple[str, str, dict[str, str]]:
    """Fill path/query/header parameters, recording every one that was guessed.

    *notes* gets a line for each value that its declared style cannot hold, and
    for each required cookie parameter, because cookies are not written.
    """
    tokens = list(dict.fromkeys(_PATH_TOKEN.findall(operation.path)))
    path_values: dict[str, str] = {}
    query_parts: list[str] = []
    headers: dict[str, str] = {}
    values: list[tuple[str, str, dict, bool, str, str | None]] = []
    for param in operation.parameters:
        name = str(param["name"])
        location = str(param.get("in", "query")).lower()
        if location == "path" and name not in tokens:
            continue  # nowhere to put it, so there is no value to ask for
        if location == "header" and name.lower() in supplied_headers:
            continue  # the credential, or the type of the body
        if location not in _DEFAULT_STYLES:
            if param.get("required"):
                notes.append(
                    f"{operation.name}: {location} parameter `{name}` is required, but only path, "
                    "query and header parameters are written. Add it by hand."
                )
            continue
        required = bool(param.get("required")) or location == "path"
        value, exact = _parameter_value(param, spec)
        # A null query or header parameter is omitted, so it cannot satisfy
        # a requirement to include the parameter.
        recover_null = required and location != "path" and exact and value is None
        if recover_null:
            value, exact = _parameter_value(param, spec, allow_null=False)
        missing = not exact or value is None
        if missing and not required:
            # Leave optional parameters without an exact value out of the request.
            continue
        # Spec values are encoded before going into a URL. The serializer
        # leaves the importer's own placeholders alone for later substitution.
        content = _parameter_content(param)
        text: str = ""
        problem: "str | None" = None
        if content and value is not None and not missing:
            text, problem = _serialize_content(content, location, name, value, spec)
        elif not missing:
            text, problem = _serialize_parameter(param, location, name, value)
        if recover_null and location == "query" and not text:
            missing = True
        values.append((name, location, param, missing, text, problem))

    declared = {name for name, location, *_ in values if location == "path"}
    leftovers = [token for token in tokens if token not in declared]
    variables = _placeholder_names([v[0] for v in values if v[3]] + leftovers, auth_variables)

    for name, location, param, missing, text, problem in values:
        if missing:
            variable = variables[name]
            generated = _Generated(f"${{{variable}}}")
            placeholders.append(
                Placeholder(
                    operation.name,
                    location,
                    variable,
                    "required, and the spec gives no example/default/enum",
                )
            )
            if location == "header":
                text = generated
            else:
                text, problem = _serialize_parameter(param, location, name, generated)
        if problem:
            notes.append(f"{operation.name}: {location} parameter `{name}`: {problem}")
        if location == "path":
            path_values[name] = text
        elif location == "header":
            headers[name] = text
        elif text:
            query_parts.append(text)

    # A path template the spec never declared a parameter for still has to go
    # somewhere a human will see it, rather than being sent as a literal brace.
    for leftover in leftovers:
        path_values[leftover] = f"${{{variables[leftover]}}}"
        placeholders.append(
            Placeholder(
                operation.name, "path", variables[leftover], "no matching parameter in the spec"
            )
        )

    # One pass over the spec's own path. Replacing one name after another would
    # also match inside a value or a ${placeholder} that was just written (#679).
    path = ""
    end = 0
    for token in _PATH_TOKEN.finditer(operation.path):
        # Only whitespace and control characters of the literal text are encoded.
        path += encode_url_chars(operation.path[end : token.start()])
        path += path_values[token[1]]
        end = token.end()
    path += encode_url_chars(operation.path[end:])

    query = f"?{'&'.join(query_parts)}" if query_parts else ""
    return path, query, headers


def _stringify(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        return json.dumps(value)
    return str(value)


#: A `${...}` in a generated body: either a bare name that needs binding, or a
#: generator call such as `${uuid()}` that resolves itself at run time.
_BODY_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(\([^{}]*\))?\}")


def _find_placeholders(value: Any) -> list[str]:
    """Every ``${name}`` in a generated body that still needs a value.

    Generator calls are excluded: ``${uuid()}`` resolves itself on every
    request, so listing it under "needs input" would send the reader looking
    for something to bind that does not need binding.
    """
    found: list[str] = []
    stack: list[Any] = [value]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            found.extend(name for name, call in _BODY_PLACEHOLDER.findall(node) if not call)
        elif isinstance(node, (dict, list)):
            if id(node) in seen:
                continue
            seen.add(id(node))
            stack.extend(reversed(list(node.values() if isinstance(node, dict) else node)))
    return found


def openapi_to_url_file(spec: dict, config: "OpenApiImportConfig | None" = None) -> ImportReport:
    """Render the selection as a url-file instead of a scenario."""
    report = _build_report(spec, config, None, "url-file")
    hosts = report.step_hosts or [report.scenario.get("base_url", "")]
    # A url-file has nowhere to put a base URL, so a relative line is not a
    # smaller version of the right answer -- it is a file that load_url_file
    # accepts and the run then fails on with an opaque connection error, well
    # after the import looked like it had worked.
    if not all(hosts):
        raise SpecError(
            "url-file needs an absolute host: the spec has no usable servers[].url; pass --base-url"
        )
    lines = []
    left_out = []
    bodies = headers = 0
    for number, (step, base) in enumerate(zip(report.scenario["steps"], hosts), start=1):
        if step["method"] not in HTTP_METHODS:
            left_out.append(step)
            continue
        url = f"{base}{step['path']}"
        if urlsplit(url)[:2] != urlsplit(base)[:2]:
            raise SpecError(f"step {step['name']!r}: the generated URL leaves the base URL's host")
        # One line per operation, always: a CR, LF or space in a URL would be read
        # back as another request.
        try:
            validate_target_url(url)
            url.encode()  # half of a surrogate pair cannot be written
        except ValueError as e:
            raise SpecError(f"step {number}: {e}") from None
        lines.append(f"{step['method']} {url}" if step["method"] != "GET" else url)
        bodies += "body" in step
        headers += any(name.lower() != "content-type" for name in step.get("headers", {}))
    if left_out:
        methods = ", ".join(sorted({step["method"] for step in left_out}))
        reason = f"a url-file cannot hold the method {methods}; use --format scenario"
        if not lines:
            raise SpecError(f"nothing to write: {reason}")
        report.skipped.extend(f"{s['method']} {s['path']}: {reason}" for s in left_out)
        names = [step["name"] for step in left_out]
        report.placeholders = [p for p in report.placeholders if p.step not in names]
    if not lines:
        # An empty url-file cannot be loaded, and has no place for a note.
        raise SpecError(f"nothing to write: {'; '.join(report.skipped)}")
    for count, part in ((bodies, "request body"), (headers, "header parameters")):
        if count:
            report.skipped.append(
                f"the {part} of {count} operation(s): a url-file holds only methods and URLs; "
                "use --format scenario"
            )
    report.placeholders = [p for p in report.placeholders if p.location in ("path", "query")]
    report.step_count = len(lines)
    report.scenario = {"_url_file": "\n".join(lines) + "\n"}
    return report


def convert_openapi(
    spec_source: str,
    output_path: "str | None" = None,
    output_format: str = "scenario",
    config: "OpenApiImportConfig | None" = None,
    name: "str | None" = None,
    ssl_config=None,
    timeout: float = 30.0,
) -> tuple[str, ImportReport]:
    """Load a spec and render it, returning the text and the report."""
    spec = load_spec(spec_source, ssl_config, timeout)
    if urlsplit(spec_source).scheme in ("http", "https"):
        config = replace(config or OpenApiImportConfig(), spec_url=split_userinfo(spec_source)[0])
    if output_format == "url-file":
        report = openapi_to_url_file(spec, config)
        content = report.scenario["_url_file"]
    else:
        report = openapi_to_scenario(spec, config, name)
        try:
            content = json.dumps(report.scenario, indent=2) + "\n"
            # A scenario without steps is documented; the report says why it is empty.
            if report.scenario["steps"]:
                parse_scenario(json.loads(content), strict_datasets=True)
        except (ValueError, RecursionError) as e:  # also a YAML alias inside its own value
            raise SpecError(f"the generated scenario cannot be loaded: {e}") from None

    if output_path:
        with open(output_path, "w", encoding="utf-8") as handle:
            handle.write(content)
    return content, report
