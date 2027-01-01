# Importing HAR and OpenAPI

`pywrkr har-import` turns a browser recording into a [scenario](scenarios.md) or URL file.
`pywrkr openapi-import` does the same from an OpenAPI 3 document.

## HAR import

```bash
pywrkr har-import recording.har -o scenario.json
pywrkr --scenario scenario.json -u 10 -c 10 -d 60

pywrkr har-import recording.har --format url-file -o urls.txt
pywrkr --url-file urls.txt -c 50 -d 30
```

The imported scenario pauses as the recording did: it sets `think_time: 0`, and each step with a
recorded pause has its own value. With `--no-think-time` the file sets no pause at all, so
`--think-time` decides when you run it (see [think time](scenarios.md#think-time)).

To record a HAR file in Chrome, open DevTools, go to the Network tab, use the application, then
choose "Save all as HAR with content". Proxies such as Charles and Fiddler also export HAR.

### Options

| Option | Default | Meaning |
|--------|---------|---------|
| `har_file` | required | The HAR file. |
| `-o`, `--output FILE` | stdout | Where to write. |
| `--format scenario\|url-file` | `scenario` | Output format. |
| `--name NAME` | file name without extension | Scenario name. |
| `--include-static` | off | Keep static assets. |
| `--domain HOST[:PORT]` | all | Keep this host and its subdomains (repeatable). |
| `--include REGEX` | all | Keep only URLs that match one of these (repeatable). |
| `--exclude REGEX` | none | Drop URLs that match (repeatable). |
| `--preserve-headers` | off | Keep recorded request headers. |
| `--skip-headers NAME` | none | Add a header to the skip list (repeatable, one name each). |
| `--keep-header NAME` | none | Remove a header from the skip list (repeatable). |
| `--no-think-time` | off | Do not derive pauses from the recording. |
| `--think-time-multiplier X` | `1.0` | Multiply the derived pauses. At least 0. |
| `--assert-status` | off | Add `assert_status` for recorded 2xx and 3xx responses ([exceptions](#scenario-output)). |

Filter rules:

- `--domain` accepts a host, `host:port` or a pasted URL. A bare host matches any port. An IP
  address matches only itself. A URL without a port means the scheme's default port.
- `--include` and `--exclude` are searched in the full URL (first 8,192 characters). A pattern with
  heavy backtracking can hang the import.

### What is kept and what is dropped

Dropped:

- Entries that are not `http` or `https`. `ws`, `wss` and `ftp` entries are counted in a warning.
  `data:` and similar are dropped silently.
- Entries with an invalid method or URL, with a warning.
- Static assets, unless `--include-static`. The extension of the URL path decides: `.css`, `.js`,
  `.map`, `.png`, `.jpg`, `.jpeg`, `.gif`, `.svg`, `.ico`, `.webp`, `.avif`, `.woff`, `.woff2`,
  `.ttf`, `.eot`, `.otf`, `.mp4`, `.webm`, `.mp3`, `.ogg`.
- Binary request bodies recorded as base64 (with a warning). Base64 text is decoded and kept.
- Response bodies and cookies from the response. Only the status is used, for `--assert-status`.

Headers:

- Without `--preserve-headers`, a step gets only `Content-Type`, and only when it has a body. This
  drops `Cookie` and `Authorization`.
- With `--preserve-headers`, all headers are kept except the skip list: `accept-encoding`,
  `connection`, `content-length`, `host`, `keep-alive`, `origin`, `proxy-connection`, `referer`,
  `sec-ch-ua`, `sec-ch-ua-mobile`, `sec-ch-ua-platform`, `sec-fetch-dest`, `sec-fetch-mode`,
  `sec-fetch-site`, `sec-fetch-user`, `te`, `trailer`, `transfer-encoding`, `upgrade`,
  `upgrade-insecure-requests`, `user-agent`. Dropped names are listed in a warning.
- Repeated `Accept`, `Accept-Charset`, `Accept-Encoding`, `Accept-Language`, `If-Match`, and
  `If-None-Match` fields are joined with a comma and space in recorded order. Repeated `Cookie`
  fields are joined with a semicolon and space. These fields use the casing of the first recorded name.
  For other headers, the last value for each exact spelling is kept.
- HTTP/2 pseudo-headers (`:authority`, `:method`, `:path`, `:scheme`), which browsers record, are
  always dropped, also with `--keep-header`. A server refuses a request that carries them.

Recorded text that contains `${...}` is treated as a [template](scenarios.md#templates) when the
scenario runs. A request with a template that pywrkr cannot fill, such as `${price(1)}` or
`${foo.bar}`, is left out of the scenario with a warning, because the file would not load.
For the others, a warning names the steps and the place (path, header or body):

- An unknown `${name}` stops the step. Supply the value, or set `"on_template_error": "keep_literal"`
  in the scenario to send the text as recorded.
- A function such as `${uuid()}` is always replaced, so the server gets another value than the
  recorded one. There is no way to send that text as it is.

### Scenario output

- All requests must use one origin (scheme, host, port and user info), which becomes `base_url`.
  Otherwise the import fails. Narrow it with `--domain`, or use `--format url-file`.
- A step keeps the method, path (with parameters such as `;color=red`) and query, body and chosen
  headers. JSON object and array bodies are written as JSON, or as the recorded text when JSON would
  change a value: a repeated key, `-0`, or a number that a float cannot hold. Steps are named `Step N: METHOD /path`.
- A URL-encoded form that the recording lists as parameters (`postData.params`) becomes the body, with
  the order and repeated names kept. The recorded text wins if there is one. For a multipart form or a
  file listed this way, the step has no body and pywrkr warns.
- With `--assert-status`, a step recorded as 304 gets no assertion when `If-None-Match` and
  `If-Modified-Since` are not in the file, and one recorded as 206 when `Range` is not. The server would
  answer 200 to it. A warning names these steps. With `--preserve-headers` they keep the assertion, which
  holds as long as the recorded `ETag` or date is still valid.
- The pause on a step runs after its request. It is the time between the end of this request and the
  start of the next kept one, times the multiplier, limited to 30 seconds and rounded to 0.01.
  If any kept request is missing a usable timestamp, the import uses each request's duration for
  its pause. The import omits zero pauses and leaves the last kept step without a pause.

### URL-file output

One `METHOD URL` line per request (`GET` lines have only the URL). Duplicates are removed. Hosts may
differ. **Headers, bodies, pauses and assertions are not carried.** pywrkr warns when bodies are
dropped, and when it skips a request whose method a [URL file](load-modes.md#url-file-format) cannot hold, such as
`PROPFIND`. The import fails if no request is left.

### Recorded credentials

A HAR from a logged-in session contains its secrets. They can end up in the output:

- query strings and path parameters (such as `;jsessionid=...`) are always copied into step paths and
  URL lines;
- request bodies (such as a login password) are copied in scenario format;
- `--preserve-headers` keeps `Cookie`, `Authorization`, `X-API-Key` and similar;
- `user:password@` in a recorded URL stays in `base_url` (or the URL lines).

pywrkr keeps these values because a scenario is usually replayed against the same system. It warns
when a header, path parameter, query parameter or body field has a credential-like name, or a body's
text mentions a password, secret, token, API key or credential. The warning names fields, not values;
a name that looks like a value shows as `<unnamed field>`. It can give false alarms and it can miss
things.
Read the file before you commit it. Replace secrets with `${...}` placeholders and supply them with
a [data set](scenarios.md#data-sets) or an [`extract`](scenarios.md#extraction-and-correlation) step.

User info in a recorded URL has its own warning, which does not show the value. Remove it from the
file before you commit it.

```text
WARNING [pywrkr.har_import] The generated output contains headers Authorization, Cookie and query parameters access_token and request body fields password, which may hold live credentials from the recorded session. Replace the values with a template such as ${token} and supply them at run time before committing this file.
```

## OpenAPI import

```bash
pywrkr openapi-import openapi.json -o scenario.json
pywrkr openapi-import http://localhost:8000/openapi.json -o scenario.json
pywrkr openapi-import spec.yaml --include '/api/v2' --exclude '/admin' \
  --method GET --method POST --tag public \
  --base-url https://api.example.com --assert-status -o scenario.json
```

The input is an OpenAPI 3.0 or 3.1 document: a file or an `http(s)` URL, in JSON or YAML. YAML
needs `pip install "pywrkr[yaml]"`. Swagger 2.0 is rejected; convert it first.

### Options

| Option | Default | Meaning |
|--------|---------|---------|
| `spec` | required | File path or URL. |
| `-o`, `--output FILE` | stdout | Where to write. |
| `--format scenario\|url-file` | `scenario` | Output format. |
| `--name NAME` | `info.title` | Scenario name. |
| `--method METHOD` | `GET`, `HEAD` | Method to include (repeatable). **Replaces** the default. |
| `--include REGEX` | all | Keep paths that match (repeatable). |
| `--exclude REGEX` | none | Drop paths that match (repeatable). Wins over `--include`. |
| `--tag TAG`, `--tag-filter TAG` | all | Keep operations with this tag, ignoring case (repeatable). |
| `--base-url URL` | first usable `servers[].url` | Target URL to write. |
| `--assert-status` | off | Assert the lowest documented 2xx status. |
| `--think-time SECONDS` | none | Scenario `think_time`, at least 0. `0` means no pause. |
| `--timeout SECONDS` | `30` | Timeout for fetching the spec, above 0. |
| `--ssl-verify` | off | Verify the spec host's certificate (`PYWRKR_SSL_VERIFY`). |
| `--ca-bundle FILE` | none | Trust this CA; implies `--ssl-verify` (`PYWRKR_CA_BUNDLE`). |
| `--allow-insecure-credentials` | off | Send URL credentials without verification (`PYWRKR_ALLOW_INSECURE_CREDENTIALS`). |

`--include` and `--exclude` match the path key in the document, such as `/widgets/{id}`.

To add write operations, name all the methods you want: `--method GET --method POST`.
`--method POST` alone generates only `POST` operations.

### How values are filled

pywrkr does not invent data such as ids.

- A schema value comes from `example`, then `examples[0]`, `default`, the first `enum` value or
  `const`. A parameter's or request body's own `example` wins, then the first entry with a `value` in
  its `examples`. For `allOf`, `anyOf` and `oneOf`,
  only the first option is read. In OpenAPI 3.1, such a value next to a schema's `$ref` comes before
  those of the schema it refers to. In 3.0 it is ignored, as that version requires.
- A required or path parameter with no such value becomes `${name}` and is listed in the report.
- An optional parameter with no such value is left out. Cookie parameters are not written;
  the report lists the required ones under Skipped.
- Arrays and objects follow the parameter's `style` and `explode`. By default a query array repeats the
  name (`?tag=red&tag=blue`), and a path or header array is comma-separated. The report names a value
  that its style cannot hold, such as a nested array.
- A parameter with `content` in place of `schema` gets its value from there, in the same order. For a
  JSON media type it is written as JSON (`?filter=%7B%22a%22%3A%201%7D`).
- A request body is generated only for JSON content types. Every property is filled, required or
  not, with its value or a stand-in: `"string"`, `1`, `1.0`, `true`, `[]`, `{}`, or a sample for the
  formats `date`, `date-time`, `email`, `uri`, `hostname`, `ipv4`. `format: uuid` gives `${uuid()}`.
  A required property with no usable type becomes `${name}`; an optional one is left out. So is what
  lies deeper than eight levels of properties and arrays. The report names a required body for which
  the spec gives neither a value nor a type.
- An object's own `properties` next to an `allOf`, `anyOf` or `oneOf` are added to the body. A very
  large body, such as one from models that refer to each other, is filled less deep, and the report
  names it.
- A step with a body gets the `Content-Type` the spec declares, such as `application/merge-patch+json`.
  A range such as `application/*+json` becomes `application/json`.
- For `application/json` and `+json` types, a number, boolean or string example is sent as JSON, so
  `hello` goes out as `"hello"`. A string that is itself JSON text is sent as written when the
  schema's type is not `string`. For other types, such as `application/x-ndjson`, a string is always
  sent as written.
- A body example or default that is null or empty is sent as `null` only when the schema allows null.
  Otherwise it counts as not given. This also applies to each property and array item.
- The `components.securitySchemes` that an operation needs become headers of its step. These are the
  ones in its own `security`, or in the top-level `security` if it has none. `security: []` means
  public, so such a step (a login, for example) gets no auth header. If the spec has no `security`
  at all, every step gets all schemes. HTTP auth gives `Authorization: Bearer ${token}` (or `Basic ${token}`), and a header
  API key gives `${name}`. Query or cookie keys and OAuth2 or OpenID Connect are only described in
  the report. No credentials are written. A header parameter with the name of such a header, in any
  case, is left out, because the scheme already gives it.

Steps are named after `operationId`, or `METHOD /path`.

A key without a value (null in YAML) counts as empty. If `parameters`, `tags`, `requestBody` or
`components` has another type, or a YAML value does not fit its tag (`!!int abc`), the import stops
with exit code 64. In YAML, a date and every key (`200`, `on`) stay
the text that is written. So does a value that only YAML 1.1 reads as a boolean or a number, such as
`NO`, `on`, `12:30`, `1_000`, `0x1F`, `007` or `+1555`. The fields `required`, `explode`, `nullable` and
`allowReserved`, and the default or example of a `type: boolean` schema, still accept `yes`, `no`, `on`
and `off`.

### The report

The report goes to stderr, so `> scenario.json` still gives valid JSON.

```text
Authentication (no credentials were invented):
  - `bearerAuth` is HTTP bearer: the Authorization header is templated as `${token}`. Set it with an earlier `extract` step, or change it to `${set.column}` and add a data set with --data.

Needs input -- 2 value(s) the spec did not supply. Each is a ${placeholder}; set it with an earlier `extract` step, or change it to `${set.column}` and add a data set with --data:
  - listWidgets: query `cursor` -- required, and the spec gives no example/default/enum
  - getWidget: path `widgetId` -- required, and the spec gives no example/default/enum

Skipped:
  - 2 mutating operation(s) (POST/PUT/PATCH/DELETE). Only safe methods are generated by default; add --method POST to include them.
```

A placeholder such as `${widgetId}` is a plain variable. Set it with an `extract` step, or change it
to `${set.column}` and add a [data set](scenarios.md#data-sets). `--data` cannot set a plain
variable.

Characters that a placeholder name cannot have become `_`. If two parameters of an operation, such as
`user-id` and `user_id`, would then get the same name, one of them gets a number: `${user_id_2}`.

Which `POST` produces the id a later `GET` needs is not inferred. When nothing matches, pywrkr
writes a scenario with no steps, which cannot be run.

### Before you run the scenario

- A path in the server URL is part of each step. With `https://api.example.com/v1`, `base_url` is
  `https://api.example.com` and the steps request `/v1/widgets`. If you pass another URL when you
  run, only its scheme, host and port are used ([target host rules](scenarios.md#target-host-rules)).
- A relative `servers[].url`, such as `/api/v1`, also becomes part of each step. The host comes from
  `--base-url`, or from the URL that you imported the spec from. With neither, pass the URL when you
  run.
- A spec without `servers` that you import from a URL gets the host of that URL.
- `servers` of an operation, or else of its path item, replace the top-level list for its steps. A
  scenario has one `base_url`, so the report lists the operations whose server is another host. Import
  those on their own with `--include`. A URL file gets the right host on each line, so credentials
  that you pass with `-H` or `-C` go to every host in it.
- In a templated `servers[].url`, such as `https://{region}.example.com/v2`, the `default` of each
  variable is used. If one has none, the entry is ignored and listed under Skipped.
- `--base-url` with a path replaces the server URL completely. Without a path it keeps the path of a
  relative server URL, but not the path of an absolute one. The report says so.
- An `https` scenario with an `Authorization` header needs `--ssl-verify`.
- Without `openapi-import --think-time`, the file sets no pause. Pass `--think-time 0` when you run it
  to skip the default one-second pause.

### URL-file output

`--format url-file` writes one `METHOD URL` line per operation, with the server URL's path included.
It needs a host from `--base-url`, `servers[].url` or the spec's own URL. Headers, bodies, names, pauses and assertions
are lost, and `${...}` placeholders are **sent as literal text**. Replace them before you use the
file. The report names the placeholders that are in the file, and counts the operations that lose a body or
header parameters. Pass credentials with `-H` or `-C` when you run the file. A URL file cannot hold `TRACE`: such operations are listed as skipped. The import fails if no
operation is left.

### Text from the spec is data

- Only placeholders the importer creates are live. A parameter example such as `${id}` is
  URL-encoded.
- An operation whose path key, header parameters or body contain `${` is skipped and listed under
  Skipped, without the value. Add it by hand.
- Path keys that do not start with `/` are skipped.
- A `servers[].url` that is neither a clean `http(s)` URL nor a relative one is ignored. A bad `--base-url` is an
  error.
- `$ref` must point inside the same document. Bundle multi-file specs first
  (for example `redocly bundle`).

### Fetching a remote spec

- At most 5 redirects, to `http` or `https` only, never from `https` to `http`.
- The spec may be at most 32 MiB.
- `user:password@` in the URL is sent as Basic auth on the first request only, and is not printed.
  Over `https` it needs `--ssl-verify` or `--allow-insecure-credentials`.
- Without verification, an `https` URL prints a one-line note.
- System proxy settings apply.

## Exit codes of the importers

| Code | Meaning |
|------|---------|
| 0 | Output written. |
| 1 | The spec could not be fetched (refused, timeout, 5xx), or the output file could not be written. |
| 64 | Bad option, unreadable or invalid input (also a field of the wrong type), nothing left to write (but see [scenarios without steps](#the-report)), or an output directory that does not exist. |

See also [exit codes](cli-reference.md#exit-codes).

## Examples

- [`sample-recording.har`](../examples/sample-recording.har) and
  [`har-import-scenario.json`](../examples/har-import-scenario.json)
- [`openapi-widget-api.json`](../examples/openapi-widget-api.json) and
  [`openapi-import-scenario.json`](../examples/openapi-import-scenario.json)
