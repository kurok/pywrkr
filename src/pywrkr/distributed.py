"""Distributed master/worker mode for pywrkr."""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import socket
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from pywrkr.assertions import StepAssertions, parse_step_assertions
from pywrkr.backends import (
    HTTP2_INSTALL_HINT,
    check_ca_bundle,
    check_credentials_over_tls,
    http2_available,
)
from pywrkr.compare import COMPARE_FORMATS, is_known_metric, parse_fail_on
from pywrkr.config import (
    _MAX_STEP_NAMES,
    DEFAULT_CONNECTIONS,
    DEFAULT_MAX_RESPONSE_BYTES,
    DEFAULT_RESERVOIR_SIZE,
    DEFAULT_THINK_TIME_JITTER,
    DEFAULT_THREADS,
    DEFAULT_TIMEOUT,
    LATENCY_PHASES,
    MAX_TIMELINE_ENTRIES,
    SESSION_CHOICES,
    STEP_RESERVOIR_SIZE,
    BenchmarkConfig,
    BreakdownSampler,
    BreakdownTotals,
    DeclaredLengths,
    Interrupt,
    LatencyBreakdown,
    LatencySampler,
    LatencyTotals,
    Scenario,
    ScenarioStep,
    SSLConfig,
    Threshold,
    WorkerStats,
    WsStats,
    check_basic_auth,
    check_scenario_steps,
    check_url_scheme,
    check_verbosity,
    count_content_encoding,
    default_step_name,
    fit_rps_per_second,
    loggable_url,
    merge_stats,
    normalize_content_encoding,
    parse_extract_spec,
    rps_slot_duration,
    step_sample_capacity,
    validate_target_url,
)
from pywrkr.exit_codes import (
    EXIT_INTERRUPTED,
)
from pywrkr.feeders import (
    CONSUMING_STRATEGIES,
    FEEDER_STRATEGIES,
    Feeder,
    shard_rows,
    validate_unique_capacity,
)
from pywrkr.netguard import DENY_PRIVATE_ENV, deny_private_targets
from pywrkr.reporting import (
    print_results,
    started_at_now,
)
from pywrkr.run_checks import check_request_options
from pywrkr.run_lifecycle import finish_run
from pywrkr.status_keys import OTHER_STATUS, normalize_status_key
from pywrkr.streaming import PushFailureLog, push_results
from pywrkr.templating import ON_EXTRACT_FAILURE_CHOICES, ON_TEMPLATE_ERROR_CHOICES
from pywrkr.traffic_profiles import CsvProfile, TrafficProfile, parse_traffic_profile
from pywrkr.workers import apply_verbosity_logging, run_benchmark, run_user_simulation

if TYPE_CHECKING:  # pragma: no cover - typing only
    from pywrkr.streaming import Snapshot

logger = logging.getLogger(__name__)

# Hard cap on a single distributed-mode message. Length-prefixed framing on its
# own would let a peer claim a 4 GiB payload and exhaust memory before the JSON
# parser ever sees it. Configs and merged stats fit well under this in practice.
_MAX_MESSAGE_BYTES = 256 * 1024 * 1024  # 256 MiB
# Frames read before the peer has proved the shared secret: a challenge, an
# auth reply and a proof are a few hundred bytes.
_MAX_HANDSHAKE_BYTES = 4096


def _peer_repr(value: object, limit: int = 80) -> str:
    """A bounded ``repr`` of a peer-supplied value, safe to put in a log line."""
    try:
        text = repr(value)
    except Exception:  # RecursionError, a hostile __repr__, ...
        return "<unrepresentable>"
    return text if len(text) <= limit else text[: limit - 3] + "..."


# Default ceiling for how long a worker should wait for the master to send the
# initial config before assuming the master is dead.
_WORKER_RECV_TIMEOUT_SECONDS = 300.0

# Timeout for the HMAC challenge-response handshake (master and worker sides).
_WORKER_AUTH_TIMEOUT_SECONDS = 5.0

# Handshake version 2 (#486). Each proof covers a role label and both nonces,
# under a key derived with a label the version 1 handshake never signed.
_AUTH_VERSION = 2
_AUTH_NONCE_BYTES = 32
_AUTH_NONCE_RE = re.compile(r"[0-9a-f]{%d}" % (_AUTH_NONCE_BYTES * 2))


def _auth_mac(secret: str, role: bytes, master_nonce: bytes, worker_nonce: bytes) -> str:
    """The version 2 handshake proof for *role* (``b"master"`` or ``b"worker"``).

    The key is derived with the label as the HMAC key and the secret as the
    message. A version 1 peer signs whatever bytes it is sent with the raw
    secret, so it could be made to sign a version 2 message if the raw secret
    were the key here. Both nonces have a fixed length, so the concatenation is
    unambiguous.
    """
    key = hmac.new(b"pywrkr-auth-v2", secret.encode(), hashlib.sha256).digest()
    return hmac.new(key, role + b"|" + master_nonce + worker_nonce, hashlib.sha256).hexdigest()


def _auth_nonce(msg: dict) -> bytes:
    """Return the handshake nonce in *msg*, or raise ValueError if it is malformed."""
    value = msg.get("nonce")
    if not isinstance(value, str) or not _AUTH_NONCE_RE.fullmatch(value):
        raise ValueError("handshake nonce must be %d hex digits" % (_AUTH_NONCE_BYTES * 2))
    return bytes.fromhex(value)


def _mac_matches(offered: object, expected: str) -> bool:
    """Compare a peer's proof with *expected* without raising on odd input."""
    if not isinstance(offered, str) or not offered.isascii():
        return False
    return hmac.compare_digest(offered.encode("ascii"), expected.encode("ascii"))


MASTER_AUTH_REQUIRED_MESSAGE = (
    "a master on a non-loopback bind address requires --worker-secret "
    "(or PYWRKR_WORKER_SECRET); the control channel would otherwise be "
    "unauthenticated. Use --bind 127.0.0.1 for a local run."
)


def _resolved_is_loopback(sockaddr: tuple) -> bool:
    """True for a loopback address, or an IPv6 link-local one on a loopback interface.

    Some hosts files map ``localhost`` to ``fe80::1%lo0`` as well as ``::1``;
    that address is only reachable through the loopback interface.
    """
    addr = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.is_link_local and len(sockaddr) >= 4:
        try:
            return re.fullmatch(r"lo\d*", socket.if_indextoname(int(sockaddr[3]))) is not None
        except (OSError, ValueError, AttributeError):
            return False
    return False


def is_loopback_bind(host: str | Sequence[str] | None) -> bool:
    """Report whether binding *host* listens on the loopback interface only.

    Literal ``127.0.0.0/8`` and ``::1`` count. ``localhost``
    counts only if every address it resolves to is loopback (or link-local on
    a loopback interface), since a hosts file can point it elsewhere. A list
    of hosts, as ``asyncio.start_server`` accepts, counts only if every entry
    does. Every other value counts as reachable from off the machine:
    ``None``, ``""`` and ``[]`` (asyncio's "every interface"), ``0.0.0.0``,
    ``::`` and any other name.

    Args:
        host: The address, or addresses, passed to ``--bind`` / ``run_master``.

    Returns:
        True only when the listener cannot be reached from another host.
    """
    if not host:
        return False
    if not isinstance(host, str):
        return all(isinstance(h, str) and is_loopback_bind(h) for h in host)
    # Judged exactly as given: this is the string handed to start_server, so
    # a form that would not bind (``[::1]``, padded) is not loopback either.
    h = host
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        pass
    if h.lower() != "localhost":
        return False
    try:
        infos = socket.getaddrinfo(h, None)
    except OSError:
        return False
    return bool(infos) and all(_resolved_is_loopback(info[4]) for info in infos)


def check_master_auth(host: str | Sequence[str] | None, worker_secret: str | None) -> None:
    """Refuse an unauthenticated master that other hosts can reach (#303).

    The one place the rule lives: the CLI turns the error into a usage error
    before doing any work, and ``run_master`` enforces it for API callers.

    Args:
        host: The address the master will bind.
        worker_secret: The shared HMAC secret, or None / empty for none.

    Raises:
        ValueError: *host* is not loopback-only and no secret is set.
    """
    if not worker_secret and not is_loopback_bind(host):
        raise ValueError(MASTER_AUTH_REQUIRED_MESSAGE)


def normalize_host(host: str) -> str:
    """Strip whitespace and IPv6 brackets: ``" [::1] "`` -> ``"::1"``.

    Args:
        host: A ``--bind`` value or a master address.

    Returns:
        The form ``asyncio`` binds or connects to, and the one the loopback
        checks judge.
    """
    h = host.strip()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    return h


WORKER_AUTH_REQUIRED_MESSAGE = (
    "a worker connecting to a non-loopback master requires --worker-secret "
    "(or PYWRKR_WORKER_SECRET); without it, whatever answers on that address "
    "chooses the target, headers and body the worker sends. Point a local run "
    "at 127.0.0.1."
)


def check_worker_auth(master_host: str | None, worker_secret: str | None) -> None:
    """Refuse an unauthenticated worker whose master is off the machine (#304).

    The worker-side twin of :func:`check_master_auth`: without a secret the
    worker cannot tell its master from any other peer, so it only runs
    against a loopback master.

    Args:
        master_host: The master address the worker connects to.
        worker_secret: The shared HMAC secret, or None / empty for none.

    Raises:
        ValueError: *master_host* is not loopback and no secret is set.
    """
    if not worker_secret and not is_loopback_bind(master_host):
        raise ValueError(WORKER_AUTH_REQUIRED_MESSAGE)


#: Hosts that answer as a cloud instance-metadata service but are not
#: link-local literals: GCE's name and AWS's IPv6 IMDS (a ULA address).
_METADATA_HOSTS = frozenset({"metadata.google.internal", "metadata", "fd00:ec2::254"})


def _is_metadata_or_link_local(host: str | None) -> bool:
    """True for a link-local address or a known instance-metadata host."""
    if not host:
        return False
    h = host.rstrip(".").lower()
    if h in _METADATA_HOSTS:
        return True
    try:
        addr = ipaddress.ip_address(h.split("%", 1)[0])
    except ValueError:
        # Numeric spellings the resolver also accepts: 2852039166, 0xa9fea9fe,
        # 169.254.43518 all mean 169.254.169.254.
        if ":" in h:
            return False
        try:
            addr = ipaddress.IPv4Address(socket.inet_aton(h))
        except OSError:
            return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_link_local or str(addr) in _METADATA_HOSTS


def _warn_if_link_local(url: str, what: str) -> None:
    if _is_metadata_or_link_local(urlparse(url).hostname):
        logger.warning(
            "Worker: the master sent a link-local or metadata %s: %s",
            what,
            loggable_url(url),
        )


def check_worker_target(config: BenchmarkConfig) -> None:
    """Refuse a config from the master that the CLI would refuse itself (#304).

    * The target must be http(s), by the rule the CLI applies to its own URL.
    * A ``ws:`` scenario step must be ws(s) or http(s), and its ``path`` -- the URL the
      worker actually connects to -- must equal ``ws``, as the scenario
      loader requires. A value that starts with ``${`` is only known once
      rendered, so its scheme and host are checked when the step runs (#533).
    * ``otel_endpoint`` and ``prom_remote_write``, if sent by an older master, must be http(s).

    * An HTTP step path must start with ``/``, ``?`` or ``#`` when it is
      literal, so a step cannot move a request to another host (#493).

    * The method, headers, and cookies must be ones that HTTP can send.
    * Credentials require certificate verification for TLS unless explicitly opted out.

    A link-local or instance-metadata host in any of these is allowed but
    logged: the master chose it, not this host. The host itself is not
    restricted -- the master picks the target anyway; the secret, or a
    loopback master, is what makes that master trusted.

    Args:
        config: The configuration received from the master.

    Raises:
        ValueError: A URL in *config* is one the worker will not contact, or
            (``CABundleError``) the CA bundle for a verified TLS target or
            scenario step cannot be loaded on this node, or
            (``InsecureCredentialsError``) the run would send credentials over
            unverified TLS without an opt-out.
    """
    validate_target_url(config.url, context=" from master")
    if config.basic_auth is not None:
        check_basic_auth(config.basic_auth)
    check_verbosity(config.verbosity)
    check_request_options(
        config,
        {
            "method": "method from master",
            "headers": "headers from master",
            "cookies": "cookies from master",
            "max_response_bytes": "max_response_bytes from master",
        },
    )
    _warn_if_link_local(config.url, "target")
    check_scenario_steps(config, " from master")
    # The bundle is the master's setting. It is read here only when this run
    # would open it: a TLS target or scenario step with verification on.
    check_ca_bundle(
        config.ssl_config,
        [config.url],
        config.scenario,
        "ca_bundle from master",
        follow_redirects=config.follow_redirects,
    )
    if config.scenario is not None:
        for i, step in enumerate(config.scenario.steps, 1):
            if step.ws is not None:
                _warn_if_link_local(step.path, f"scenario step {i} URL")
    for name in ("otel_endpoint", "prom_remote_write"):
        endpoint = getattr(config, name)
        if endpoint:
            check_url_scheme(endpoint, f" in {name} from master")
            _warn_if_link_local(endpoint, name)
    check_credentials_over_tls(config, [config.url])


def _serialize_ssl_config(ssl_cfg: SSLConfig) -> dict:
    """Serialize SSLConfig to a JSON-safe dict."""
    return {
        "verify": ssl_cfg.verify,
        "ca_bundle": ssl_cfg.ca_bundle,
        "allow_insecure_credentials": ssl_cfg.allow_insecure_credentials,
    }


def _deserialize_ssl_config(data: dict | None) -> SSLConfig:
    """Deserialize a dict back into SSLConfig.

    A missing ``verify`` means on, not off (#491): the master always sends it,
    so its absence is a damaged or foreign frame and must not weaken TLS.
    """
    if not data:
        return SSLConfig(verify=True)
    ca_bundle = data.get("ca_bundle")
    if ca_bundle is not None and not isinstance(ca_bundle, str):
        raise TypeError(f"ca_bundle must be a string, got {type(ca_bundle).__name__}")
    verify = data.get("verify", True)
    if not isinstance(verify, bool):
        raise TypeError(f"verify must be a boolean, got {type(verify).__name__}")
    allow = data.get("allow_insecure_credentials", False)
    if not isinstance(allow, bool):
        raise TypeError(f"allow_insecure_credentials must be a boolean, got {type(allow).__name__}")
    return SSLConfig(verify=verify, ca_bundle=ca_bundle, allow_insecure_credentials=allow)


def _serialize_threshold(th: Threshold) -> dict:
    return {
        "metric": th.metric,
        "operator": th.operator,
        "value": th.value,
        "raw_expr": th.raw_expr,
        # Without this a per-step threshold would arrive at the worker as an
        # aggregate one, silently gating on a different number.
        "step": th.step,
    }


def _deserialize_threshold(data: dict) -> Threshold:
    metric = data.get("metric")
    if not isinstance(metric, str) or not is_known_metric(metric):
        raise ValueError("invalid threshold metric")
    if data.get("operator") not in ("<", "<=", ">", ">=", "=="):
        raise ValueError("invalid threshold operator")
    if not isinstance(data.get("raw_expr"), str) or (
        data.get("step") is not None and not isinstance(data["step"], str)
    ):
        raise ValueError("invalid threshold expression or step")
    _wire_number("threshold value", data.get("value"))
    return Threshold(
        metric=data["metric"],
        operator=data["operator"],
        value=data["value"],
        raw_expr=data["raw_expr"],
        step=data.get("step"),
    )


_REGEX_FLAGS = {
    re.IGNORECASE: "i",
    re.MULTILINE: "m",
    re.DOTALL: "s",
    re.VERBOSE: "x",
    re.ASCII: "a",
}


def _pattern_text(pattern: "re.Pattern[str]") -> str:
    """The text that compiles to *pattern*, with its flags written as ``(?i)``.

    So a worker of any version applies them.
    """
    flags = pattern.flags
    with contextlib.suppress(re.error):  # a comment of VERBOSE can hold anything
        flags &= ~re.compile(pattern.pattern).flags
    letters = "".join(letter for flag, letter in _REGEX_FLAGS.items() if flags & flag)
    return f"(?{letters}){pattern.pattern}" if letters else pattern.pattern


def _serialize_assertions(rules: StepAssertions) -> dict:
    """The rules beyond status and body text, in their scenario-file shape.

    The worker recompiles them, as it does extractors. Rules that are not set
    are left out.
    """
    result: dict = {}
    if rules.body_regex is not None:
        result["assert_body_regex"] = _pattern_text(rules.body_regex)
    if rules.json_rules:
        result["assert_json"] = {rule.expr: rule.expected for rule in rules.json_rules}
    if rules.header_rules:
        result["assert_header"] = {
            rule.name: {"regex": _pattern_text(rule.pattern)} if rule.pattern else rule.expected
            for rule in rules.header_rules
        }
    if rules.max_latency is not None:
        result["assert_max_latency"] = rules.max_latency
    return result


def _needs_assertion_support(scenario: Scenario | None) -> bool:
    """Whether a worker from before #588 would silently skip some of the rules."""
    return scenario is not None and any(_serialize_assertions(s.assertions) for s in scenario.steps)


def _serialize_scenario_step(step: ScenarioStep) -> dict:
    return {
        "path": step.path,
        "method": step.method,
        "body": step.body,
        "headers": dict(step.headers),
        # From the rules, which are what a run without workers checks. The fields
        # of the step are not set when it was built with a StepAssertions.
        "assert_status": step.assertions.status,
        "assert_body_contains": step.assertions.body_contains,
        **_serialize_assertions(step.assertions),
        "think_time": step.think_time,
        "name": step.name,
        # Extractors travel in their scenario-file shape ({"json": "$.token"});
        # the worker recompiles them, so compiled regexes never cross the wire.
        "extract": {name: {rule.source: rule.expr} for name, rule in step.extract.items()},
        # Without these a distributed run would turn a ws: step into an HTTP
        # request against a ws:// URL, which fails obscurely on the worker.
        "ws": step.ws,
        "send": step.send,
        "expect_message_contains": step.expect_message_contains,
        "hold": step.hold,
    }


def _deserialize_scenario_step(data: dict) -> ScenarioStep:
    if not isinstance(data, dict) or not isinstance(data.get("headers", {}), dict):
        raise ValueError("scenario steps and their headers must be objects")
    hold = data.get("hold")
    step_label = data.get("name") or default_step_name(data.get("method", "GET"), data["path"])
    return ScenarioStep(
        path=data["path"],
        method=data.get("method", "GET"),
        body=data.get("body"),
        headers=data.get("headers", {}),
        assert_status=data.get("assert_status"),
        assert_body_contains=data.get("assert_body_contains"),
        think_time=data.get("think_time"),
        name=data.get("name"),
        extract=parse_extract_spec(
            data.get("extract"),
            f"Step {step_label}",
        ),
        assertions=parse_step_assertions(data, f"Step {step_label}"),
        ws=data.get("ws"),
        send=data.get("send"),
        expect_message_contains=data.get("expect_message_contains"),
        hold=0.0 if hold is None else _non_negative("scenario step hold", hold),
    )


def _serialize_scenario(scenario: Scenario | None) -> dict | None:
    if scenario is None:
        return None
    result: dict = {
        "name": scenario.name,
        # A number for workers of an earlier version; the flag tells 0 from "not set".
        "think_time": scenario.think_time or 0.0,
        "think_time_set": scenario.think_time is not None,
        "steps": [_serialize_scenario_step(s) for s in scenario.steps],
        "on_extract_failure": scenario.on_extract_failure,
        "on_template_error": scenario.on_template_error,
        "session": scenario.session,
        # Rows travel with the config; see _shard_config_feeders for how they are
        # split so a consuming strategy stays globally unique across nodes.
        "data": {
            name: {
                "strategy": feeder.strategy,
                "source": feeder.source,
                "rows": [dict(row) for row in feeder.rows],
            }
            for name, feeder in scenario.data.items()
        },
    }
    if scenario.base_url:
        result["base_url"] = scenario.base_url
    return result


def _is_string_map(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    )


def _deserialize_scenario(data: dict | None) -> Scenario | None:
    if data is None:
        return None
    defaults = Scenario()
    for key, choices in (
        ("session", SESSION_CHOICES),
        ("on_template_error", ON_TEMPLATE_ERROR_CHOICES),
        ("on_extract_failure", ON_EXTRACT_FAILURE_CHOICES),
    ):
        if key in data and data[key] not in choices:
            raise ValueError(f"invalid scenario {key}")
    if not isinstance(data.get("steps", []), list):
        raise ValueError("scenario steps must be an array")
    feeders = {}
    for name, spec in (data.get("data") or {}).items():
        strategy = spec.get("strategy", FEEDER_STRATEGIES[0])
        if strategy not in FEEDER_STRATEGIES:
            raise ValueError("invalid scenario feeder strategy")
        rows = spec.get("rows", [])
        # A consuming feeder can have an empty shard, but every row that
        # reaches template validation must be a mapping of strings.
        if not isinstance(rows, list) or not all(_is_string_map(row) for row in rows):
            raise ValueError("scenario feeder rows must be an array of string mappings")
        feeders[name] = Feeder(
            name=name,
            strategy=strategy,
            rows=tuple(rows),
            source=spec.get("source", ""),
        )
    think_time = data.get("think_time")
    if not data.get("think_time_set"):
        # An earlier master sends 0.0 for "not set".
        think_time = think_time or None
    return Scenario(
        name=data.get("name", "Unnamed Scenario"),
        base_url=data.get("base_url"),
        think_time=think_time,
        steps=[_deserialize_scenario_step(s) for s in data.get("steps", [])],
        on_extract_failure=data.get("on_extract_failure", defaults.on_extract_failure),
        on_template_error=data.get("on_template_error", defaults.on_template_error),
        session=data.get("session", defaults.session),
        data=feeders,
    )


def _shard_config_load(config_data: dict, index: int, count: int) -> dict:
    """Give node *index* its share of ``-n`` and ``--rate``.

    docs/distributed.md promises the master splits the workload evenly across workers,
    but num_requests, rate and rate_ramp went to every node unchanged: three
    workers ran ``-n 1000`` three times over and ``--rate 100`` drove 300 rps,
    so a capacity or SLO gate applied three times the load it was asked for.

    ``connections`` is deliberately left alone -- it describes one node's own
    pool, not a share of the cluster's work -- as is ``duration``, since every
    node runs for the whole window.
    """
    if count <= 1:
        return config_data
    sharded = dict(config_data)
    total = config_data.get("num_requests")
    if isinstance(total, int) and not isinstance(total, bool) and total > 0:
        # The remainder goes to the low-numbered nodes so the shards sum to
        # exactly -n rather than however the rounding happens to land.
        sharded["num_requests"] = total // count + (1 if index < total % count else 0)
    for key in ("rate", "rate_ramp"):
        value = config_data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            sharded[key] = value / count
    # Without this every node sends its first request at once, so four nodes
    # sent four requests in the first second of --rate 1.
    sharded["rate_shard"] = [index, count]
    return sharded


def _describe_sharded_load(config: BenchmarkConfig, count: int) -> "str | None":
    """One line naming the cluster total and each node's share, or None."""
    if count <= 1:
        return None
    parts = []
    if config.num_requests:
        per_node = [
            config.num_requests // count + (1 if i < config.num_requests % count else 0)
            for i in range(count)
        ]
        parts.append(f"-n {config.num_requests:,} -> {'/'.join(str(n) for n in per_node)}")
    if config.rate:
        parts.append(f"--rate {config.rate:,.6g} -> {config.rate / count:,.6g} rps each")
    if config.rate_ramp:
        parts.append(
            f"--rate-ramp {config.rate_ramp:,.6g} -> {config.rate_ramp / count:,.6g} rps each"
        )
    return ", ".join(parts) or None


def _shard_config_feeders(config_data: dict, index: int, count: int) -> dict:
    """Return *config_data* with this node's slice of the consuming data sets.

    ``unique`` and ``sequential`` promise a row is used at most once for the
    whole run, which a per-node cursor cannot enforce on its own — every node
    would start at row 0. Handing each node a disjoint contiguous range makes the
    promise hold across the cluster. ``loop`` and ``random`` reuse rows by
    design, so they are sent whole.
    """
    scenario = config_data.get("scenario")
    if not scenario or not scenario.get("data") or count <= 1:
        return config_data

    sharded = {}
    for name, spec in scenario["data"].items():
        if spec.get("strategy") not in CONSUMING_STRATEGIES:
            sharded[name] = spec
            continue
        rows = list(shard_rows(tuple(spec.get("rows", [])), index, count))
        sharded[name] = {**spec, "rows": rows}
        logger.debug(
            "Master: data set %r -> worker %d gets %d of %d rows",
            name,
            index,
            len(rows),
            len(spec.get("rows", [])),
        )

    return {**config_data, "scenario": {**scenario, "data": sharded}}


def _serialize_traffic_profile(profile: "TrafficProfile | None") -> "dict | None":
    """Put a --traffic-profile on the wire.

    Built-ins travel as the spec string the worker re-parses. A csv profile
    carries its parsed points instead: the worker has the master's file path
    but not the file. Without this the key was simply absent, every worker
    deserialized ``traffic_profile=None`` and ran a flat --rate -- and the
    report was labelled as a shaped run that never happened.
    """
    if profile is None:
        return None
    if isinstance(profile, CsvProfile):
        return {
            "kind": "csv",
            "filepath": profile.filepath,
            "points": [[t, v] for t, v in profile.points],
            "is_multiplier": profile.is_multiplier,
        }
    if profile.spec is None:
        raise ValueError(
            f"Cannot send traffic profile {profile.describe()!r} to workers: it was built "
            f"programmatically rather than parsed from --traffic-profile, so there is nothing "
            f"to reconstruct it from."
        )
    return {"kind": "spec", "spec": profile.spec}


def _deserialize_traffic_profile(data: "dict | None") -> "TrafficProfile | None":
    if data is None:
        return None
    if data.get("kind", "spec") not in ("spec", "csv"):
        raise ValueError("invalid traffic profile kind")
    if data.get("kind") == "csv":
        profile: TrafficProfile = CsvProfile.from_points(
            data.get("filepath", "<master>"),
            [(float(t), float(v)) for t, v in data.get("points", [])],
            bool(data.get("is_multiplier", False)),
        )
    else:
        spec = data["spec"]
        # A master sends a CSV profile as parsed points (kind "csv" above). A
        # "csv:<path>" spec would make the worker open a file of the master's
        # choosing on its own disk (#304).
        if not isinstance(spec, str) or spec.split(":", 1)[0].strip().lower() == "csv":
            raise ValueError("a traffic profile from the master must not name a file")
        profile = parse_traffic_profile(spec)
    return profile


def _serialize_config(config: BenchmarkConfig) -> dict:
    """Serialize a BenchmarkConfig to a JSON-safe dict for network transport."""
    return {
        "url": config.url,
        "connections": config.connections,
        "duration": config.duration,
        "num_requests": config.num_requests,
        "threads": config.threads,
        "method": config.method,
        "headers": dict(config.headers),
        "body": base64.b64encode(config.body).decode() if config.body is not None else None,
        "timeout_sec": config.timeout_sec,
        "keepalive": config.keepalive,
        "basic_auth": config.basic_auth,
        "cookies": list(config.cookies),
        "session_cookies": config.session_cookies,
        "http2": config.http2,
        "follow_redirects": config.follow_redirects,
        # Master-side only, but carried so the round-trip stays complete.
        "allow_partial": config.allow_partial,
        "verify_content_length": config.verify_content_length,
        "verbosity": config.verbosity,
        "random_param": config.random_param,
        "rate": config.rate,
        "rate_ramp": config.rate_ramp,
        "rate_shard": list(config.rate_shard),
        "fail_on_rate": config.fail_on_rate,
        "traffic_profile": _serialize_traffic_profile(config.traffic_profile),
        "latency_breakdown": config.latency_breakdown,
        "users": config.users,
        "ramp_up": config.ramp_up,
        "think_time": config.think_time,
        "think_time_jitter": config.think_time_jitter,
        # Previously missing fields:
        "ssl_config": _serialize_ssl_config(config.ssl_config),
        "tags": dict(config.tags),
        # Exporter URLs stay on the master because they can contain credentials.
        "export_interval": config.export_interval,
        "thresholds": [_serialize_threshold(t) for t in config.thresholds],
        # Carried for a faithful round-trip; a worker never acts on them, because
        # _finalize_run skips the gate for a sub-run (see run_baseline_gate).
        "baseline": config.baseline,
        "save_baseline": config.save_baseline,
        "fail_on": [rule.raw for rule in config.fail_on],
        "strict_config": config.strict_config,
        "compare_format": config.compare_format,
        # Without this a worker would read bodies while the master reported a
        # run that did not, or the reverse.
        "read_body": config.read_body,
        "max_response_bytes": config.max_response_bytes,
        "scenario": _serialize_scenario(config.scenario),
        "html_report": config.html_report,
        "csv_output": config.csv_output,
        "json_output": config.json_output,
        "html_output": config.html_output,
        "live_dashboard": config.live_dashboard,
    }


def _deserialize_rate_shard(raw: object) -> tuple[int, int]:
    """This node's place in the cluster's rate schedule; an older master sends none."""
    if raw is None:
        return (0, 1)
    if not (
        isinstance(raw, list)
        and len(raw) == 2
        and all(isinstance(n, int) and not isinstance(n, bool) for n in raw)
        and 0 <= raw[0] < raw[1] <= _MAX_WIRE_NUMBER
    ):
        raise ValueError("rate_shard must be a node index and a larger node count")
    return (raw[0], raw[1])


class _ConfigFieldError(ValueError):
    """A refusal safe to send to the master. Never include peer-supplied values."""


def _check_config_fields(data: dict) -> None:
    """Validate wire types before decoding or iterating over peer-supplied fields."""
    if not isinstance(data, dict) or not isinstance(data.get("url"), str):
        raise _ConfigFieldError("Missing target URL from master")
    for key in (
        "body",
        "basic_auth",
        "otel_endpoint",
        "prom_remote_write",
        "baseline",
        "save_baseline",
        "html_report",
        "csv_output",
        "json_output",
    ):
        if data.get(key) is not None and not isinstance(data[key], str):
            raise _ConfigFieldError(f"{key} must be a string")
    for key in (
        "keepalive",
        "session_cookies",
        "http2",
        "follow_redirects",
        "allow_partial",
        "verify_content_length",
        "random_param",
        "latency_breakdown",
        "strict_config",
        "read_body",
        "html_output",
        "live_dashboard",
    ):
        if key in data and not isinstance(data[key], bool):
            raise _ConfigFieldError(f"{key} must be a boolean")
    for key in ("connections", "threads", "users", "num_requests"):
        if key not in data or (key in ("users", "num_requests") and data[key] is None):
            continue
        value = data[key]
        # A node can have no work when the request budget is smaller than the cluster.
        minimum = 0 if key == "num_requests" else 1
        if type(value) is not int or not minimum <= value <= _MAX_WIRE_NUMBER:
            raise _ConfigFieldError(f"{key} must be an integer of at least {minimum}")
    for key in ("duration", "timeout_sec", "rate", "rate_ramp", "fail_on_rate", "export_interval"):
        if key not in data or (key != "timeout_sec" and data[key] is None):
            continue
        if _wire_number(key, data[key]) <= 0 or (key == "fail_on_rate" and data[key] > 100):
            raise _ConfigFieldError(f"{key} is out of range")
    for key in ("ramp_up", "think_time", "think_time_jitter"):
        if key in data and (
            _wire_number(key, data[key]) < 0 or (key == "think_time_jitter" and data[key] > 1)
        ):
            raise _ConfigFieldError(f"{key} is out of range")
    # Virtual users have a default duration. Ordinary and scenario workers
    # otherwise need a deadline or a counter, including a zero-work shard.
    if data.get("users") is not None and data.get("num_requests") is not None:
        raise _ConfigFieldError("users cannot be combined with num_requests")
    if all(data.get(key) is None for key in ("duration", "num_requests", "users")):
        raise _ConfigFieldError("a run requires duration or num_requests")
    if data.get("compare_format", "table") not in COMPARE_FORMATS:
        raise _ConfigFieldError("invalid compare_format")
    for key in ("ssl_config", "scenario", "traffic_profile"):
        if data.get(key) is not None and not isinstance(data[key], dict):
            raise _ConfigFieldError(f"{key} must be an object")
    if not _is_string_map(data.get("tags", {})):
        raise _ConfigFieldError("tags must map strings to strings")
    for key, entry_type in (("thresholds", dict), ("fail_on", str)):
        entries = data.get(key, [])
        if not isinstance(entries, list) or not all(isinstance(e, entry_type) for e in entries):
            raise _ConfigFieldError(f"invalid {key} array")


def _deserialize_config(data: dict) -> BenchmarkConfig:
    """Deserialize a dict back into a BenchmarkConfig."""
    _check_config_fields(data)
    body = base64.b64decode(data["body"], validate=True) if data.get("body") is not None else None
    config = BenchmarkConfig(
        url=data["url"],
        connections=data.get("connections", DEFAULT_CONNECTIONS),
        duration=data.get("duration"),
        num_requests=data.get("num_requests"),
        threads=data.get("threads", DEFAULT_THREADS),
        method=data.get("method", "GET"),
        headers=data.get("headers", {}),
        body=body,
        timeout_sec=data.get("timeout_sec", DEFAULT_TIMEOUT),
        keepalive=data.get("keepalive", True),
        basic_auth=data.get("basic_auth"),
        cookies=data.get("cookies", []),
        session_cookies=data.get("session_cookies", True),
        http2=data.get("http2", False),
        follow_redirects=data.get("follow_redirects", False),
        allow_partial=data.get("allow_partial", False),
        verify_content_length=data.get("verify_content_length", False),
        verbosity=data.get("verbosity", 0),
        random_param=data.get("random_param", False),
        rate=data.get("rate"),
        rate_ramp=data.get("rate_ramp"),
        rate_shard=_deserialize_rate_shard(data.get("rate_shard")),
        fail_on_rate=data.get("fail_on_rate"),
        traffic_profile=_deserialize_traffic_profile(data.get("traffic_profile")),
        latency_breakdown=data.get("latency_breakdown", False),
        users=data.get("users"),
        ramp_up=data.get("ramp_up", 0.0),
        think_time=data.get("think_time", 0.0),
        think_time_jitter=data.get("think_time_jitter", DEFAULT_THINK_TIME_JITTER),
        # Previously missing fields:
        ssl_config=_deserialize_ssl_config(data.get("ssl_config")),
        tags=data.get("tags", {}),
        otel_endpoint=data.get("otel_endpoint"),
        prom_remote_write=data.get("prom_remote_write"),
        export_interval=data.get("export_interval"),
        thresholds=[_deserialize_threshold(t) for t in data.get("thresholds", [])],
        baseline=data.get("baseline"),
        save_baseline=data.get("save_baseline"),
        fail_on=[parse_fail_on(expr) for expr in data.get("fail_on", [])],
        strict_config=data.get("strict_config", False),
        compare_format=data.get("compare_format", "table"),
        read_body=data.get("read_body", True),
        max_response_bytes=data.get("max_response_bytes", DEFAULT_MAX_RESPONSE_BYTES),
        scenario=_deserialize_scenario(data.get("scenario")),
        html_report=data.get("html_report"),
        csv_output=data.get("csv_output"),
        json_output=data.get("json_output"),
        html_output=data.get("html_output", False),
        live_dashboard=data.get("live_dashboard", False),
        _quiet=True,
    )
    check_request_options(config)
    check_verbosity(config.verbosity)
    if config.basic_auth is not None:
        check_basic_auth(config.basic_auth)
    return config


def _running_values(samples: list) -> dict:
    """What a :class:`LatencySampler` keeps beside its sample, for the wire.

    A value that is not finite (no sample, or an infinite one) is sent as null.
    """
    if not isinstance(samples, LatencySampler):
        samples = LatencySampler.from_list(samples, max(len(samples), 1))
    totals = samples.totals()
    values = {
        "min": totals.low,
        "max": totals.high,
        "sum": totals.total,
        "sum_squares": totals.squares,
    }
    return {key: value if math.isfinite(value) else None for key, value in values.items()}


def _breakdown_values(samples: list) -> dict:
    """What a :class:`BreakdownSampler` keeps beside its sample, for the wire."""
    if not isinstance(samples, BreakdownSampler):
        samples = BreakdownSampler.from_list(samples, max(len(samples), 1))
    totals = samples.totals()
    phases = [
        (phase, low, high)
        for phase, low, high in zip(LATENCY_PHASES, totals.lows, totals.highs)
        if low <= high
    ]
    return {
        "new_connections": totals.new_connections,
        "min": {phase: low for phase, low, _ in phases},
        "max": {phase: high for phase, _, high in phases},
    }


def _serialize_stats(stats: WorkerStats) -> dict:
    """Serialize WorkerStats to a JSON-safe dict."""
    return {
        "total_requests": stats.total_requests,
        "total_bytes": stats.total_bytes,
        "errors": stats.errors,
        "content_length_errors": stats.content_length_errors,
        # Additive: null without --verify-length; absent from older workers,
        # whose lengths the master cannot compare with those of other nodes.
        # Pairs, not an object: the first length is the node's reference.
        "declared_lengths": None
        if stats.declared_lengths is None
        else [
            [method, target, [list(pair) for pair in lengths.counts.items()]]
            for (method, target), lengths in stats.declared_lengths.items()
        ],
        # Additive: absent from older workers, which followed with the headers.
        "redirect_headers_withheld": stats.redirect_headers_withheld,
        "extract_failures": stats.extract_failures,
        "template_errors": stats.template_errors,
        # Additive: absent from older workers, whose crashes then stay unknown (0).
        "crashed_workers": stats.crashed_workers,
        # Additive: absent from older workers, which leaves a -n run's rate
        # window unknown on the master.
        "rate_span": stats.rate_span,
        "latencies": list(stats.latencies),
        "latencies_total_seen": getattr(stats.latencies, "total_seen", len(stats.latencies)),
        # Additive, as are the other *_running keys: absent from older workers,
        # whose extremes the master then takes from their samples.
        "latencies_running": _running_values(stats.latencies),
        "error_types": dict(stats.error_types),
        "status_codes": {str(k): v for k, v in stats.status_codes.items()},
        "http_versions": dict(stats.http_versions),
        # Additive: absent from older workers, whose responses then count as
        # "encoding unknown" on the master rather than as uncompressed.
        "content_encodings": dict(stats.content_encodings),
        "total_wire_bytes": stats.total_wire_bytes,
        "wire_bytes_responses": stats.wire_bytes_responses,
        "encoding_unknown_responses": stats.encoding_unknown_responses,
        "rps_timeline": stats.rps_timeline,
        # Additive: absent from older nodes, which makes the master fall back to
        # bucketing rps_timeline for the run. Counted from this node's run start.
        "rps_per_second": list(stats.rps_per_second),
        # Previously missing:
        "step_latencies": {k: v for k, v in stats.step_latencies.items()},
        # An older worker sends every latency of a step, and neither of these.
        "step_latencies_total_seen": {
            k: getattr(v, "total_seen", len(v)) for k, v in stats.step_latencies.items()
        },
        "step_latencies_running": {k: _running_values(v) for k, v in stats.step_latencies.items()},
        "step_errors": dict(stats.step_errors),
        # Additive: absent from older workers, whose steps then fall back to
        # their sample and error counts.
        "step_requests": dict(stats.step_requests),
        "breakdowns": [
            {
                "dns": b.dns,
                "connect": b.connect,
                "tls": b.tls,
                "ttfb": b.ttfb,
                "transfer": b.transfer,
                "is_reused": b.is_reused,
                # Which phases this sample actually measured. Without it the
                # master rebuilt every breakdown with the full default set, so
                # a --http2 worker's unmeasured DNS/TCP/TLS zeros were averaged
                # in and reported as an impossibly fast connection phase.
                "available": list(b.available),
            }
            for b in stats.breakdowns
        ],
        "breakdowns_total_seen": getattr(stats.breakdowns, "total_seen", len(stats.breakdowns)),
        "breakdowns_running": _breakdown_values(stats.breakdowns),
        # Additive: null when no ws: step ran; absent from older workers, which
        # makes the master leave the websocket section out.
        "ws": None if stats.ws is None else _serialize_ws_stats(stats.ws),
    }


_WS_COUNTERS = (
    "connections_opened",
    "connections_failed",
    "connections_dropped",
    "connections_unfinished",
    "reconnects",
    "peak_concurrent",
    "messages_sent",
    "messages_received",
    "bytes_sent",
    "bytes_received",
    "reply_timeouts",
    "unexpected_replies",
    "close_frames_sent",
    "close_unacked",
)
_WS_RESERVOIRS = ("handshake_latencies", "rtt_latencies")
_WS_LABELS = {
    "latency_metric": ("rtt", "handshake", "step"),
    "primary_metric": ("messages", "connections", "steps"),
}


def _serialize_ws_stats(ws: WsStats) -> dict:
    """Serialize WsStats to a JSON-safe dict."""
    data: dict = {key: getattr(ws, key) for key in (*_WS_COUNTERS, *_WS_LABELS)}
    data["close_codes"] = dict(ws.close_codes)
    for key in _WS_RESERVOIRS:
        samples = getattr(ws, key)
        data[key] = list(samples)
        data[f"{key}_total_seen"] = getattr(samples, "total_seen", len(samples))
        data[f"{key}_running"] = _running_values(samples)
    return data


def _deserialize_ws_stats(data: object) -> WsStats:
    """Deserialize a dict back into WsStats; ValueError if it does not conform."""
    if not isinstance(data, dict):
        raise ValueError(f"ws must be an object, got {type(data).__name__}")
    ws = WsStats()
    for key in _WS_COUNTERS:
        setattr(ws, key, int(_non_negative(key, data.get(key, 0), "ws")))
    for key, allowed in _WS_LABELS.items():
        value = data.get(key, getattr(ws, key))
        if value not in allowed:
            raise ValueError(f"ws.{key} {_peer_repr(value)} is not one of {', '.join(allowed)}")
        setattr(ws, key, value)
    for code, count in _field_mapping(data, "close_codes").items():
        # A close code is 16 bits, so this also bounds the number of keys.
        if not (
            len(code) <= 5
            and code.isascii()
            and code.isdigit()
            and str(int(code)) == code
            and int(code) <= 0xFFFF
        ):
            raise ValueError(f"ws.close_codes key {_peer_repr(code)} is not a close code")
        ws.close_codes[code] = int(_non_negative(code, count, "ws.close_codes"))
    for key in _WS_RESERVOIRS:
        items = _sample_list(f"ws.{key}", data.get(key, []), DEFAULT_RESERVOIR_SIZE)
        seen, running = data.get(f"{key}_total_seen", len(items)), data.get(f"{key}_running")
        setattr(ws, key, _latency_sampler(f"ws.{key}", items, seen, running))
    return ws


def _field_mapping(data: dict, key: str) -> dict:
    """The dict at *key*, or a clear ValueError naming the field."""
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ValueError(f"{key} must be an object, got {type(value).__name__}")
    return value


def _field_sequence(data: dict, key: str) -> Sequence:
    """The array at *key*, without copying it before checking its size."""
    value = data.get(key, [])
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{key} must be an array, got {type(value).__name__}")
    return value


# WorkerStats.step_key reserves one additional row for "[other steps]".
_MAX_STEP_ROWS = _MAX_STEP_NAMES + 1
_MAX_STEP_SAMPLES = _MAX_STEP_ROWS * step_sample_capacity(_MAX_STEP_ROWS)
# normalize_http_version produces 1.1, 2, 3 or unknown.
_MAX_HTTP_VERSIONS = 4


def _check_size(name: str, count: int, limit: int) -> None:
    if count > limit:
        raise ValueError(f"{name} has {count} entries, more than the limit of {limit}")


def _check_stats_sizes(data: dict, max_length_targets: int) -> None:
    """Bound worker collections before constructing any per-entry objects."""
    _check_size("rps_timeline", len(_field_sequence(data, "rps_timeline")), MAX_TIMELINE_ENTRIES)
    _check_size("breakdowns", len(_field_sequence(data, "breakdowns")), DEFAULT_RESERVOIR_SIZE)
    _check_size("http_versions", len(_field_mapping(data, "http_versions")), _MAX_HTTP_VERSIONS)
    if data.get("declared_lengths") is not None:
        targets = _field_sequence(data, "declared_lengths")
        _check_size("declared_lengths", len(targets), max_length_targets)

    names: set[str] = set()
    for key in (
        "step_latencies",
        "step_latencies_total_seen",
        "step_latencies_running",
        "step_requests",
        "step_errors",
    ):
        mapping = _field_mapping(data, key)
        _check_size(key, len(mapping), _MAX_STEP_ROWS)
        names.update(mapping)
        _check_size(f"{key} (combined step names)", len(names), _MAX_STEP_ROWS)

    # Before step reservoirs a worker sent every latency, without either
    # metadata map. Allow it the largest current worker's entire sample budget.
    steps = _field_mapping(data, "step_latencies")
    sampled = "step_latencies_total_seen" in data or "step_latencies_running" in data
    capacity = step_sample_capacity(len(steps))
    total = 0
    for key, samples in steps.items():
        name = f"step_latencies[{_peer_repr(key, 40)}]"
        if not isinstance(samples, (list, tuple)):
            raise ValueError(f"{name} must be an array, got {type(samples).__name__}")
        if sampled:
            _check_size(name, len(samples), capacity)
        total += len(samples)
        _check_size("step_latencies", total, _MAX_STEP_SAMPLES)


# Above this a float stops counting by ones, so sums and differences of wire
# numbers stay exact and cannot overflow below it.
_MAX_WIRE_NUMBER = 2**53


def _wire_number(name: str, value: object) -> float:
    """*value* as a finite number of a size a float counts exactly, or a ValueError."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {type(value).__name__}")
    # isfinite() raises OverflowError on a huge int, so only a float goes to it.
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value}")
    if abs(value) > _MAX_WIRE_NUMBER:
        raise ValueError(f"{name} is out of range")
    return value


def _non_negative(key: str, value: object, field: str = "") -> float:
    """*value* as a :func:`_wire_number` that is not negative; the error names the field."""
    name = f"{field}[{key!r}]" if field else key
    number = _wire_number(name, value)
    if number < 0:
        raise ValueError(f"{name} must not be negative, got {number}")
    return number


def _sample_list(
    name: str, value: object, limit: int | None = None, allow_inf: bool = False
) -> list[float]:
    """A list of finite, non-negative samples, or a ValueError naming the field.

    With *limit*, only the first *limit* items are looked at (and returned),
    which is all a reservoir of that size keeps. With *allow_inf*, positive
    infinity is also kept: a step's samples may hold one, and the report
    filters non-finite samples out.
    """
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be an array, got {type(value).__name__}")
    items = value[:limit] if limit is not None else value
    for i, x in enumerate(items):
        if not (allow_inf and x == math.inf):
            _non_negative(f"{i}", x, name)
    return items if isinstance(items, list) else list(items)


def _checked_seen(name: str, seen: int, kept: int, size: int = DEFAULT_RESERVOIR_SIZE) -> int:
    """A reservoir's ``total_seen``, which must agree with the samples sent.

    It weights the worker's samples in the merge, so a value below the number
    of samples, or above zero with none, would let one worker outweigh or erase
    the others. (It is not compared with ``total_requests``: WebSocket
    messages add samples without adding requests.)
    """
    if seen < kept:
        raise ValueError(f"{name} is {seen}, less than the {kept} samples sent")
    if kept == 0 and seen > 0:
        raise ValueError(f"{name} is {seen} but no samples were sent")
    # A reservoir drops samples only once it is full, so one that is not full
    # has seen exactly what it kept. Without this, one sample with a huge
    # total_seen would take over the merged reservoir. A worker of 6.0.0 or
    # earlier rounds the share of each connection when it merges them, which can
    # leave a full reservoir some samples short: hence nine tenths.
    if kept < size * 9 // 10 and seen != kept:
        raise ValueError(
            f"{name} is {seen}, but a reservoir holding {kept} samples has seen exactly {kept}"
        )
    return seen


#: Relative error allowed in a sum of floats that the peer added up in another order.
_SUM_TOLERANCE = 1e-6


def _latency_sampler(
    name: str,
    items: list[float],
    total_seen: object,
    running: object,
    size: int = DEFAULT_RESERVOIR_SIZE,
) -> LatencySampler:
    """The sampler sent as *items*, ``<name>_total_seen`` and ``<name>_running``.

    *size* is the fewest samples that a reservoir which dropped any still holds.
    A reservoir that dropped none is described by its samples, so its running
    values only have to agree with them. An older worker sends no running values
    (None): the extremes are then those of its samples.

    Raises:
        ValueError: The running values do not fit the samples, or each other.
    """
    seen_name = f"{name}_total_seen"
    seen = _checked_seen(seen_name, int(_non_negative(seen_name, total_seen)), len(items), size)
    if len(items) > DEFAULT_RESERVOIR_SIZE and running is None and seen == len(items):
        # Older workers sent every step latency. Feed the whole list through
        # the reservoir so even dropped samples count toward the exact totals.
        return LatencySampler(DEFAULT_RESERVOIR_SIZE, items)
    sampler = LatencySampler.from_list(items, total_seen=seen)
    if running is None:
        return sampler

    name = f"{name}_running"
    if not isinstance(running, dict):
        raise ValueError(f"{name} must be an object, got {type(running).__name__}")
    values = {
        k: None if running.get(k) is None else _non_negative(k, running[k], name)
        for k in ("min", "max", "sum", "sum_squares")
    }
    low, high, total, squares = values.values()
    sent = sampler.totals()
    finite = sent.low <= sent.high
    if (low is None) != (high is None) or (low is None and finite):
        raise ValueError(f"{name} must have both min and max")
    if low is None or high is None:
        return sampler
    if low > high:
        raise ValueError(f"{name} has min {low} above max {high}")
    if not finite or low > sent.low or high < sent.high:
        raise ValueError(f"{name} has samples outside min {low} and max {high}")
    if seen == len(items):
        if (low, high) != (sent.low, sent.high):
            raise ValueError(f"{name} has a min or max that is not among the samples")
        return sampler
    if total is None or squares is None:
        # An infinite sample: no finite sum, so the mean comes from the samples.
        sampler.set_totals([LatencyTotals(low, high, math.inf, math.inf)])
        return sampler
    slack = 1 + _SUM_TOLERANCE
    if not seen * low / slack <= total <= seen * high * slack:
        raise ValueError(f"{name} has a sum of {total}, which {seen} samples cannot have")
    if not total * total / seen / slack <= squares <= total * high * slack:
        raise ValueError(f"{name} has a sum_squares of {squares}, which its sum cannot have")
    sampler.set_totals([LatencyTotals(low, high, total, squares)])
    return sampler


def _breakdown_sampler(items: list[LatencyBreakdown], data: dict) -> BreakdownSampler:
    """The breakdowns sent as *items*, checked like :func:`_latency_sampler` does."""
    seen = int(
        _non_negative("breakdowns_total_seen", data.get("breakdowns_total_seen", len(items)))
    )
    seen = _checked_seen("breakdowns_total_seen", seen, len(items))
    sampler = BreakdownSampler.from_list(items, total_seen=seen)
    if data.get("breakdowns_running") is None:
        return sampler

    name = "breakdowns_running"
    running = _field_mapping(data, name)
    new = int(_non_negative("new_connections", running.get("new_connections"), name))
    reused_kept = sum(b.is_reused for b in items)
    if not len(items) - reused_kept <= new <= seen - reused_kept:
        raise ValueError(f"{name} has {new} new_connections, which its samples cannot have")
    for side in ("min", "max"):
        _check_size(f"{name}.{side}", len(_field_mapping(running, side)), len(LATENCY_PHASES))
    lows, highs = (
        {k: _non_negative(k, v, f"{name}.{side}") for k, v in _field_mapping(running, side).items()}
        for side in ("min", "max")
    )
    if lows.keys() != highs.keys() or not lows.keys() <= set(LATENCY_PHASES):
        raise ValueError(f"{name} must have the same known phases in min and max")
    totals = BreakdownTotals(
        new,
        [lows.get(phase, math.inf) for phase in LATENCY_PHASES],
        [highs.get(phase, -math.inf) for phase in LATENCY_PHASES],
    )
    sent = sampler.totals()
    for phase, low, high, sent_low, sent_high in zip(
        LATENCY_PHASES, totals.lows, totals.highs, sent.lows, sent.highs
    ):
        if low > sent_low or high < sent_high or (phase in lows and low > high):
            raise ValueError(f"{name} has samples outside the min and max of {phase}")
    if seen > len(items):
        sampler.set_totals([totals])
    return sampler


def _declared_lengths(
    data: dict, mismatches: int
) -> "dict[tuple[str, str], DeclaredLengths] | None":
    """The lengths a node saw per target, or None when it did not record any.

    *mismatches* is the node's own count. Its lengths must account for no more
    than that, or the merge could take mismatches of other nodes away.
    """
    if data.get("declared_lengths") is None:
        return None
    targets: dict[tuple[str, str], DeclaredLengths] = {}
    differing = 0
    for entry in _field_sequence(data, "declared_lengths"):
        if (
            not isinstance(entry, (list, tuple))
            or len(entry) != 3
            or not isinstance(entry[0], str)
            or not isinstance(entry[1], str)
            or not isinstance(entry[2], (list, tuple))
        ):
            raise ValueError("declared_lengths entry must be [method, target, lengths]")
        method, target, pairs = entry
        if (method, target) in targets or len(pairs) > DeclaredLengths.MAX_VALUES:
            raise ValueError("declared_lengths has a repeated target or too many lengths")
        counts: dict[int, int] = {}
        for pair in pairs:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise ValueError("declared_lengths length must be [length, count]")
            length, count = pair
            if isinstance(length, bool) or not isinstance(length, int) or length in counts:
                raise ValueError("declared_lengths length must be an integer given once")
            counts[length] = int(_non_negative("count", count, "declared_lengths"))
        targets[method, target] = DeclaredLengths(counts)
        differing += sum(list(counts.values())[1:])
    if differing > mismatches:
        raise ValueError(
            f"declared_lengths has {differing} differing lengths, "
            f"more than the {mismatches} content_length_errors"
        )
    return targets


def _count_map(data: dict, key: str) -> dict:
    """The mapping at *key* with every value a non-negative integer."""
    return {k: int(_non_negative(k, v, key)) for k, v in _field_mapping(data, key).items()}


def _reported_duration(value: object, limit: float) -> float | None:
    """A worker's measured duration, or None when it is absent or unusable.

    Usable means a number (not a bool) with ``0 < value <= limit``. The
    comparison runs before the conversion, because ``float()`` raises
    ``OverflowError`` on a huge int; it also rejects nan and infinity.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 < value <= limit:
        return None
    return float(value)


# A standalone decoder has no run clock. Keep a generous sanity limit there,
# while a master with a known schedule can justify even a very slow first slot.
_DEFAULT_MAX_RATE_SPAN = 365 * 24 * 60 * 60


def _rate_span_limit(config: BenchmarkConfig, elapsed: float) -> float:
    """Bound RateLimiter.send_span() by elapsed time plus one closing slot."""
    # The hosts measure elapsed time on different monotonic clocks. Allow
    # 200 ppm of drift, capped at one second even for a long run.
    elapsed += min(elapsed * 0.0002, 1.0)
    if config.rate is None or config.rate <= 0:
        return elapsed
    if config.traffic_profile is not None or config.rate_ramp is not None:
        # A shaped slot closes with a gap already traversed by the limiter.
        # Even a later shard's fractional first gap contributes at most that gap.
        return 2 * elapsed
    # Each node divides its own interval by the shard count, so use the
    # master's cluster rate. Even one immediate release fills a whole slot.
    return elapsed + 1.0 / config.rate


def _deserialize_stats(
    data: dict,
    max_span: float | None = None,
    *,
    max_length_targets: int = 1_000,
    max_rate_span: float | None = None,
) -> WorkerStats:
    """Deserialize a dict back into WorkerStats.

    *max_span* is the longest time, in seconds, that a run can last. With it,
    a timeline that spans more, or a per-second series longer than it, is
    rejected, so a peer cannot size the master's lists and loops.
    A send span is limited separately by *max_rate_span* when the master's
    schedule is known, otherwise by *max_span* or a standalone sanity limit.
    The master supplies *max_length_targets* from its own configuration.
    Without a configuration, allow up to a million declared length pairs.

    Raises:
        ValueError: The payload does not conform. Every check names the field
            it rejected, because the caller logs this against one worker and
            keeps the rest of the cluster's results -- a bad payload from one
            node (the control plane is unauthenticated unless --worker-secret
            is set) must not become the whole run's traceback.
    """
    if not isinstance(data, dict):
        raise ValueError(f"expected an object, got {type(data).__name__}")

    _check_stats_sizes(data, max_length_targets)
    ws = WorkerStats()
    # A negative counter would cancel out another worker's count in the merge.
    ws.total_requests = int(_non_negative("total_requests", data.get("total_requests", 0)))
    ws.total_bytes = int(_non_negative("total_bytes", data.get("total_bytes", 0)))
    ws.errors = int(_non_negative("errors", data.get("errors", 0)))
    ws.content_length_errors = int(
        _non_negative("content_length_errors", data.get("content_length_errors", 0))
    )
    ws.declared_lengths = _declared_lengths(data, ws.content_length_errors)
    ws.redirect_headers_withheld = int(
        _non_negative("redirect_headers_withheld", data.get("redirect_headers_withheld", 0))
    )
    ws.extract_failures = int(_non_negative("extract_failures", data.get("extract_failures", 0)))
    ws.template_errors = int(_non_negative("template_errors", data.get("template_errors", 0)))
    ws.crashed_workers = int(_non_negative("crashed_workers", data.get("crashed_workers", 0)))
    if data.get("rate_span") is not None:
        span = _wire_number("rate_span", data["rate_span"])
        if max_rate_span is None:
            max_rate_span = max_span if max_span is not None else _DEFAULT_MAX_RATE_SPAN
        if not 0 < span <= max_rate_span:
            raise ValueError("rate_span must be positive and within the run's send window")
        ws.rate_span = float(span)
    lat_items = _sample_list("latencies", data.get("latencies", []), DEFAULT_RESERVOIR_SIZE)
    ws.latencies = _latency_sampler(
        "latencies",
        lat_items,
        data.get("latencies_total_seen", len(lat_items)),
        data.get("latencies_running"),
    )
    # One key at a time: update() would skip the cap, and an older worker sends
    # every code as its own key.
    for k, n in _count_map(data, "error_types").items():
        ws.error_types[normalize_status_key(k)] += n
    for k, n in _count_map(data, "status_codes").items():
        # Length first: int() of a very long digit string raises ValueError.
        if (
            not isinstance(k, str)
            or not 1 <= len(k) <= 3
            or not (k.isascii() and k.isdigit())
            or not (100 <= int(k) <= 999 or int(k) == OTHER_STATUS)
        ):
            raise ValueError(f"status_codes key {_peer_repr(k)} is not a status code")
        ws.status_codes[int(k)] = n
    ws.http_versions.update(_count_map(data, "http_versions"))
    if "content_encodings" in data:
        for k, v in _field_mapping(data, "content_encodings").items():
            count = int(_non_negative(k, v, "content_encodings"))
            encoding = normalize_content_encoding(k)
            if encoding is not None:
                count_content_encoding(ws.content_encodings, encoding, count)
        ws.total_wire_bytes = int(
            _non_negative("total_wire_bytes", data.get("total_wire_bytes", 0))
        )
        ws.wire_bytes_responses = int(
            _non_negative("wire_bytes_responses", data.get("wire_bytes_responses", 0))
        )
        ws.encoding_unknown_responses = int(
            _non_negative("encoding_unknown_responses", data.get("encoding_unknown_responses", 0))
        )
    else:
        # A worker that predates these fields: its responses' encoding was not
        # recorded, which is not the same as "uncompressed".
        ws.encoding_unknown_responses = ws.total_requests
    timeline = []
    for entry in _field_sequence(data, "rps_timeline"):
        if not isinstance(entry, (list, tuple)):
            raise ValueError(f"rps_timeline entry must be an array, got {type(entry).__name__}")
        if len(entry) != 2:
            raise ValueError("rps_timeline entry must be [time, count]")
        stamp, count = entry
        if (
            isinstance(stamp, bool)
            or not isinstance(stamp, (int, float))
            # Size first: isfinite() raises OverflowError on a huge int.
            or abs(stamp) > _MAX_WIRE_NUMBER
            or not math.isfinite(stamp)
        ):
            raise ValueError(f"rps_timeline time must be a finite number, got {stamp!r:.100}")
        timeline.append((stamp, _non_negative("count", count, "rps_timeline")))
    if max_span is not None and timeline:
        span = max(t for t, _ in timeline) - min(t for t, _ in timeline)
        if span > max_span:
            raise ValueError(
                f"rps_timeline spans {span:.0f}s, more than the {max_span:.0f}s this run can last"
            )
    ws.rps_timeline = timeline
    if "rps_per_second" in data:
        per_second = _field_sequence(data, "rps_per_second")
        if max_span is not None and len(per_second) > math.ceil(max_span) + 1:
            raise ValueError(
                f"rps_per_second has {len(per_second)} entries, "
                f"more than the {max_span:.0f}s this run can last"
            )
        for c in per_second:
            if isinstance(c, bool) or not isinstance(c, int) or c < 0:
                raise ValueError(f"rps_per_second entry must be a non-negative integer, got {c!r}")
            if c > _MAX_WIRE_NUMBER:
                raise ValueError("rps_per_second entry is too large")
        ws.rps_per_second = list(per_second)
    # Previously missing:
    step_seen = _field_mapping(data, "step_latencies_total_seen")
    step_running = _field_mapping(data, "step_latencies_running")
    for k, v in _field_mapping(data, "step_latencies").items():
        name = f"step_latencies[{_peer_repr(k, 40)}]"
        items = _sample_list(name, v, allow_inf=True)
        ws.step_latencies[k] = _latency_sampler(
            name, items, step_seen.get(k, len(items)), step_running.get(k), STEP_RESERVOIR_SIZE
        )
    ws.step_errors.update(_count_map(data, "step_errors"))
    if "step_requests" in data:
        ws.step_requests.update(_count_map(data, "step_requests"))
    else:
        # A worker that predates step_requests: take its attempts per step as the
        # larger of its samples and errors, here, so the merge sums real
        # attempts. Left to build_step_stats after the merge, the max would
        # swallow the new workers' attempts.
        for k in dict.fromkeys([*ws.step_latencies, *ws.step_errors]):
            samples = ws.step_latencies.get(k)
            attempts = samples.total_seen if isinstance(samples, LatencySampler) else 0
            ws.step_requests[k] = max(attempts, ws.step_errors.get(k, 0))
    bd_items = []
    for b in _field_sequence(data, "breakdowns"):
        if not isinstance(b, dict):
            raise ValueError(f"breakdowns entry must be an object, got {type(b).__name__}")
        available = b.get("available")
        if available is not None:
            if not isinstance(available, (list, tuple)):
                raise ValueError(
                    f"breakdowns.available must be an array, got {type(available).__name__}"
                )
            _check_size("breakdowns.available", len(available), len(LATENCY_PHASES))
            if any(not isinstance(p, str) or p not in LATENCY_PHASES for p in available):
                raise ValueError("breakdowns.available has an unknown phase")
        is_reused = b.get("is_reused", False)
        if not isinstance(is_reused, bool):
            raise ValueError(
                f"breakdowns.is_reused must be a boolean, got {type(is_reused).__name__}"
            )
        bd_items.append(
            LatencyBreakdown(
                dns=_non_negative("dns", b.get("dns", 0.0), "breakdowns"),
                connect=_non_negative("connect", b.get("connect", 0.0), "breakdowns"),
                tls=_non_negative("tls", b.get("tls", 0.0), "breakdowns"),
                ttfb=_non_negative("ttfb", b.get("ttfb", 0.0), "breakdowns"),
                transfer=_non_negative("transfer", b.get("transfer", 0.0), "breakdowns"),
                is_reused=is_reused,
                # An older worker does not send it; the full set is what it
                # would have meant.
                available=tuple(available) if available is not None else LATENCY_PHASES,
            )
        )
    ws.breakdowns = _breakdown_sampler(bd_items, data)
    if data.get("ws") is not None:
        ws.ws = _deserialize_ws_stats(data["ws"])
    return ws


# ---------------------------------------------------------------------------
# Progress reporting (worker -> master, during the run)
# ---------------------------------------------------------------------------

#: Config key the master sets to ask workers for periodic progress. Absent
#: means "do not send", so a new worker talking to an old master stays silent
#: instead of provoking an unexpected-message error every interval.
PROGRESS_INTERVAL_KEY = "progress_interval"

#: Message type carrying one interval's numbers. `result` is untouched, so the
#: end-of-run path is identical whether or not progress is in use.
MSG_PROGRESS = "progress"

#: Master to worker, after ``config`` only: stop the run now and send the result
#: gathered so far (marked ``interrupted``). A worker from an older release never
#: reads it, which the master tolerates (see WORKER_STOP_GRACE_SECONDS).
MSG_STOP = "stop"

#: How long a master that was interrupted waits for its workers' partial results
#: before it reports without them, in seconds. A worker needs up to 2 s for
#: in-flight requests and up to 5 s to flush its progress queue, plus the
#: transfer. The wait ends as soon as every worker has answered, so this is a
#: ceiling that only a hung or pre-``stop`` worker reaches.
WORKER_STOP_GRACE_SECONDS = 10.0

#: Per-worker bound on sending ``stop``, so one stalled peer cannot hold up the rest.
_STOP_SEND_TIMEOUT_SECONDS = 2.0

#: Bound on ``wait_closed()`` for a peer connection. A peer that stopped reading
#: with unsent data in the buffer would otherwise block it forever.
_CLOSE_TIMEOUT_SECONDS = 1.0

#: Bound on sending the result of an interrupted run, so a master that is
#: connected but no longer reads cannot keep a worker that was told to stop.
#: Longer than the master's grace: a master that gave up has closed the socket.
_INTERRUPTED_SEND_TIMEOUT_SECONDS = 30.0


def progress_interval_for(config: BenchmarkConfig) -> "float | None":
    """The interval to ask workers to report at, or None to ask for nothing.

    Only asked for when the master actually has somewhere to put the data.
    Absent from the config message otherwise -- which is also exactly what an
    older master looks like, so a worker's silence is the correct default in
    both cases and no version negotiation is needed.
    """
    if not config.export_interval:
        return None
    if not (config.otel_endpoint or config.prom_remote_write):
        return None
    return float(config.export_interval)


def requested_progress_interval(config_message: dict) -> "float | None":
    """What the master asked a worker to report at, if anything.

    A bool is not a number here: ``True`` would otherwise be read as a
    one-second interval.
    """
    value = config_message.get(PROGRESS_INTERVAL_KEY)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 0 else None


def _serialize_snapshot(snapshot: "Snapshot", seq: int) -> dict:
    """Wire form of one interval.

    Counters are cumulative for the sending worker, so the master must use each
    worker's *latest* message rather than summing every message it has received.
    Raw ``window_samples`` travel because percentiles cannot be merged across
    nodes by averaging: the master pools the samples and computes its own. They
    are capped, so the number of latencies and their extremes travel as well.
    """
    return {
        "type": MSG_PROGRESS,
        "seq": seq,
        "elapsed": round(snapshot.elapsed, 3),
        "total_requests": snapshot.total_requests,
        "total_errors": snapshot.total_errors,
        "total_bytes": snapshot.total_bytes,
        "window_seconds": round(snapshot.window_seconds, 6),
        "window_requests": snapshot.window_requests,
        "window_errors": snapshot.window_errors,
        "window_samples": [round(x, 6) for x in snapshot.window_samples],
        "window_sample_count": snapshot.window_sample_count,
        "window_min": snapshot.window_latency.get("min"),
        "window_max": snapshot.window_latency.get("max"),
        "active_users": snapshot.active_users,
        "target_rate": snapshot.target_rate,
        "final": snapshot.final,
    }


@dataclass
class WorkerProgress:
    """The master's view of one worker's latest interval."""

    seq: int
    elapsed: float
    total_requests: int
    total_errors: int
    total_bytes: int
    window_seconds: float
    window_requests: int
    window_errors: int
    window_samples: list[float] = field(default_factory=list)
    #: Latencies of the interval, of which ``window_samples`` is a selection.
    window_sample_count: int = 0
    window_min: "float | None" = None
    window_max: "float | None" = None
    active_users: "int | None" = None
    target_rate: "float | None" = None
    received_at: float = 0.0


#: Most window samples read from one progress frame.
_MAX_PROGRESS_SAMPLES = 100_000


def _deserialize_progress(data: dict, received_at: float) -> WorkerProgress:
    """Progress from a worker frame; never raises for any JSON object."""

    def _num(key: str, default=0):
        value = data.get(key, default)
        # Size first: isfinite() raises OverflowError on a huge int.
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or abs(value) > _MAX_WIRE_NUMBER
            or not math.isfinite(value)
        ):
            return default
        return value

    raw_samples = data.get("window_samples")
    samples: list[float] = []
    if isinstance(raw_samples, list):
        for x in raw_samples[:_MAX_PROGRESS_SAMPLES]:
            if (
                not isinstance(x, bool)
                and isinstance(x, (int, float))
                and 0 <= x <= _MAX_WIRE_NUMBER
                and math.isfinite(x)
            ):
                samples.append(float(x))
    low, high = _num("window_min", None), _num("window_max", None)
    users = data.get("active_users")
    if not isinstance(users, int) or isinstance(users, bool) or not 0 <= users <= _MAX_WIRE_NUMBER:
        users = None
    target = _num("target_rate", None)
    return WorkerProgress(
        seq=int(_num("seq")),
        elapsed=float(_num("elapsed")),
        total_requests=int(_num("total_requests")),
        total_errors=int(_num("total_errors")),
        total_bytes=int(_num("total_bytes")),
        window_seconds=float(_num("window_seconds")),
        window_requests=int(_num("window_requests")),
        window_errors=int(_num("window_errors")),
        window_samples=samples,
        window_sample_count=int(_num("window_sample_count")),
        window_min=low if low is None or low >= 0 else None,
        window_max=high if high is None or high >= 0 else None,
        active_users=users,
        target_rate=float(target) if target is not None and target >= 0 else None,
        received_at=received_at,
    )


#: Reports kept for one worker until the next snapshot. Beyond that the oldest are
#: joined, so a worker that reports too often cannot fill the master's memory.
_MAX_UNUSED_REPORTS = 5


def _latency_count(progress: WorkerProgress) -> int:
    """The latencies that ``window_samples`` stand for."""
    return progress.window_sample_count or progress.window_requests


def _join_windows(first: WorkerProgress, second: WorkerProgress) -> WorkerProgress:
    """*second* with the interval of *first* added.

    Counts, seconds, minimum and maximum stay exact. Only the samples of one of
    them are kept, with the weight of both.
    """
    lows = [p.window_min for p in (first, second) if p.window_min is not None]
    highs = [p.window_max for p in (first, second) if p.window_max is not None]
    return replace(
        second,
        window_seconds=first.window_seconds + second.window_seconds,
        window_requests=first.window_requests + second.window_requests,
        window_errors=first.window_errors + second.window_errors,
        window_samples=second.window_samples or first.window_samples,
        window_sample_count=_latency_count(first) + _latency_count(second),
        window_min=min(lows, default=None),
        window_max=max(highs, default=None),
    )


class ProgressAggregator:
    """Merges the workers' intervals since the last snapshot into one for the cluster.

    Two things this has to get right:

    * **Counters must not go backwards.** Each worker's numbers are cumulative
      for that worker, so the cluster total is the sum of each worker's *latest*
      report. Summing everything received instead would climb far too fast and
      would not be monotonic when reports arrive out of step.
    * **A worker that stops reporting is not a worker that stopped working, and
      neither is it one still going.** Its last figures stay in the cumulative
      totals -- the requests it sent really happened -- but it is excluded from
      the current window and named as stale, so a partitioned node cannot make
      the cluster look busier than it is.
    """

    def __init__(self, expect_workers: int, interval: float) -> None:
        self.expect_workers = expect_workers
        self.interval = max(interval, 0.001)
        self._latest: dict[int, WorkerProgress] = {}
        # Reports of each worker that no snapshot has counted yet. The master and
        # the workers have clocks of their own, so there can be more than one.
        self._unused: dict[int, list[WorkerProgress]] = {}

    def record(self, index: int, progress: WorkerProgress) -> None:
        """Take one worker's report, ignoring one that arrives out of order."""
        previous = self._latest.get(index)
        if previous is not None and progress.seq < previous.seq:
            logger.debug(
                "Master: ignoring out-of-order progress from worker %s (seq %s < %s)",
                index,
                progress.seq,
                previous.seq,
            )
            return
        self._latest[index] = progress
        unused = self._unused.setdefault(index, [])
        if previous is not None and progress.seq == previous.seq:
            # The same interval again. It counts once, and not at all if a
            # snapshot has already counted it.
            if unused:
                unused[-1] = progress
            return
        unused.append(progress)
        if len(unused) > _MAX_UNUSED_REPORTS:
            unused[:2] = [_join_windows(*unused[:2])]

    @property
    def reporting(self) -> int:
        return len(self._latest)

    def stale_workers(self, now: float, max_age: "float | None" = None) -> list[int]:
        """Workers whose last report is too old to count as current."""
        limit = max_age if max_age is not None else self.interval * 3
        return sorted(i for i, p in self._latest.items() if now - p.received_at > limit)

    def build(self, now: float, elapsed: float, final: bool = False) -> "Snapshot | None":
        """One cluster snapshot, or None when no worker has reported yet."""
        from pywrkr.streaming import Snapshot, pooled_window

        if not self._latest:
            return None
        stale = set(self.stale_workers(now))

        total_requests = sum(p.total_requests for p in self._latest.values())
        total_errors = sum(p.total_errors for p in self._latest.values())
        total_bytes = sum(p.total_bytes for p in self._latest.values())

        current: list[WorkerProgress] = []
        window_requests = 0
        window_errors = 0
        longest = 0.0
        rate = 0.0
        for index, unused in self._unused.items():
            reports, unused[:] = list(unused), []
            if index in stale:
                # The worker has gone quiet. Counting its last report now would
                # show traffic that did not happen in this interval.
                continue
            current.extend(reports)
            requests = sum(p.window_requests for p in reports)
            window_requests += requests
            window_errors += sum(p.window_errors for p in reports)
            seconds = sum(p.window_seconds for p in reports)
            longest = max(longest, seconds)
            rate += requests / (seconds or self.interval)
        # The workers can cover a different number of intervals. Their rates add
        # up, so this is the time in which all of them together do the requests.
        window_seconds = window_requests / rate if rate else longest

        percentiles, latency = pooled_window(
            # A worker of an older version sends no count of its latencies.
            [(p.window_samples, _latency_count(p)) for p in current]
        )
        if latency:
            # The capped samples can miss a worker's fastest or slowest request.
            lows = [p.window_min for p in current if p.window_min is not None]
            highs = [p.window_max for p in current if p.window_max is not None]
            latency["min"] = min([latency["min"], *lows])
            latency["max"] = max([latency["max"], *highs])

        return Snapshot(
            elapsed=elapsed,
            total_requests=total_requests,
            total_errors=total_errors,
            total_bytes=total_bytes,
            window_seconds=window_seconds or self.interval,
            window_requests=window_requests,
            window_errors=window_errors,
            window_percentiles=percentiles,
            window_latency=latency,
            active_users=_sum_active_users(self._latest, stale),
            target_rate=_sum_target_rate(self._latest, stale),
            final=final,
        )


def _sum_active_users(latest: dict[int, WorkerProgress], stale: "set[int]") -> "int | None":
    counts = [
        p.active_users for i, p in latest.items() if i not in stale and p.active_users is not None
    ]
    return sum(counts) if counts else None


def _sum_target_rate(latest: dict[int, WorkerProgress], stale: "set[int]") -> "float | None":
    """The rate the reporting workers aim for together: each one holds its own share.

    None if one of them did not send it (an older version): the sum of the others
    would look like a lower target.
    """
    total = 0.0
    current = [p.target_rate for i, p in latest.items() if i not in stale]
    for rate in current:
        if rate is None:
            return None
        total += rate
    return total if current else None


class _MasterExporter:
    """Exports the cluster-wide snapshot on the master's own interval.

    Sampling is driven by the master's clock rather than by message arrival, so
    one chatty worker cannot pull the export cadence off the interval that was
    asked for.
    """

    def __init__(
        self,
        config: BenchmarkConfig,
        aggregator: ProgressAggregator,
        interval: float,
        start: float,
    ) -> None:
        self._config = config
        self._aggregator = aggregator
        self._interval = interval
        self._start = start
        self._task: "asyncio.Task | None" = None
        self._stop = asyncio.Event()
        self._push_log = PushFailureLog()

    def export_errors(self) -> list[dict[str, str]]:
        """``export_errors`` entries for the master's streaming, redacted.

        One per (exporter, endpoint) that failed a push, so a collector that
        refused every interval but accepted the closing snapshot still fails the
        run. Call after :meth:`aclose`.
        """
        return self._push_log.entries()

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while not self._stop.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
                return
            await self._export_safely(asyncio.get_running_loop().time(), final=False)

    async def _export_safely(self, now: float, final: bool) -> None:
        """One export; a failure is logged, never raised."""
        try:
            await self._export(now, final=final)
        except Exception as exc:
            logger.warning("Master: streaming export interval failed: %s", _peer_repr(exc, 200))

    async def aclose(self, now: float) -> None:
        """Emit a final cluster snapshot and stop.

        The final export matters most for a run cut short: the master otherwise
        has nothing at all, even though every worker had numbers the whole time.
        """
        if self._task is None:
            return
        self._stop.set()
        # Let an in-flight interval push finish (it records its outcome as it
        # goes) before the final one, so the two never interleave.
        task = self._task
        self._task = None
        try:
            _ = await task
        except asyncio.CancelledError:
            task.cancel()
            raise
        finally:
            await self._export_safely(now, final=True)

    async def _export(self, now: float, final: bool) -> None:
        snapshot = self._aggregator.build(now, elapsed=now - self._start, final=final)
        if snapshot is None:
            return
        stale = self._aggregator.stale_workers(now)
        if stale:
            logger.warning(
                "Master: worker(s) %s have not reported for more than %.1fs; excluded from "
                "this interval",
                ", ".join(str(i) for i in stale),
                self._interval * 3,
            )
        results = snapshot.to_results_dict()
        tags = dict(self._config.tags)
        tags["export"] = "final" if final else "interval"
        tags["role"] = "master"
        tags["workers_reporting"] = str(self._aggregator.reporting - len(stale))
        # In a thread: the push is synchronous HTTP (up to ~10s against an
        # OTel collector that does not answer), and this loop is also servicing the workers.
        # A failed push is logged there and recorded in the push log.
        await asyncio.to_thread(push_results, results, tags, self._config, self._push_log)


def _queue_msg(writer: asyncio.StreamWriter, obj: dict) -> None:
    """Queue one length-prefixed JSON message on *writer* without draining it.

    The whole frame is handed to the transport in one synchronous call, so a
    later cancelled ``drain()`` never leaves a partial frame behind.
    """
    payload = json.dumps(obj).encode()
    writer.write(len(payload).to_bytes(4, "big") + payload)


async def _send_msg(writer: asyncio.StreamWriter, obj: dict) -> None:
    """Send a length-prefixed JSON message."""
    _queue_msg(writer, obj)
    await writer.drain()


async def _send_flushed(writer: asyncio.StreamWriter, obj: dict) -> None:
    """Send a message and return only once the kernel has all of it.

    ``drain()`` normally returns with up to 64 KB still in the transport's
    buffer. For the last message of a connection that tail would depend on the
    close, which is bounded by ``_CLOSE_TIMEOUT_SECONDS`` and may drop it.
    """
    writer.transport.set_write_buffer_limits(high=0)
    await _send_msg(writer, obj)


async def _recv_json(reader: asyncio.StreamReader, max_bytes: int = _MAX_MESSAGE_BYTES) -> Any:
    """Receive a length-prefixed JSON value of any type.

    Raises:
        ConnectionError: If the remote end closes before the full message
            is received, if the peer announces a payload larger than the
            protocol limit, or if the body is not valid UTF-8 JSON.
    """
    try:
        length_bytes = await reader.readexactly(4)
        length = int.from_bytes(length_bytes, "big")
        if length > max_bytes:
            raise ConnectionError(
                f"Peer announced message of {length} bytes, exceeds limit of {max_bytes}"
            )
        payload = await reader.readexactly(length)
    except asyncio.IncompleteReadError as e:
        raise ConnectionError(
            f"Connection closed before full message received "
            f"(got {len(e.partial)} of {e.expected or '?'} bytes)"
        ) from e
    try:
        msg = json.loads(payload.decode())
    except (UnicodeDecodeError, ValueError) as e:
        # ValueError covers JSONDecodeError and the integer digit limit.
        raise ConnectionError(f"Malformed message body: {_peer_repr(str(e), 200)}") from e
    except RecursionError as e:
        # Deeply nested JSON from a peer; do not echo the content.
        raise ConnectionError("Malformed message body: nesting too deep") from e
    return msg


async def _recv_msg(reader: asyncio.StreamReader, max_bytes: int = _MAX_MESSAGE_BYTES) -> dict:
    """Receive a length-prefixed JSON message that is an object.

    The protocol only uses objects, so a body of any other type is refused.
    ``_recv_json`` returns any JSON value, for the worker's listener, which
    ignores messages it does not know.

    Raises:
        ConnectionError: If the remote end closes before the full message
            is received (wraps asyncio.IncompleteReadError), if the peer
            announces a payload larger than the protocol limit, or if the
            message body is not valid UTF-8 JSON (wraps UnicodeDecodeError /
            json.JSONDecodeError).
    """
    msg = await _recv_json(reader, max_bytes)
    if not isinstance(msg, dict):
        raise ConnectionError(
            f"Malformed message body: expected a JSON object, got {type(msg).__name__}"
        )
    return msg


#: What a malformed worker payload can raise while it is read or merged.
_PAYLOAD_ERRORS = (
    KeyError,
    ValueError,
    TypeError,
    AttributeError,
    ArithmeticError,
    RecursionError,
)


def merge_worker_stats(stats_list: list[WorkerStats]) -> WorkerStats:
    """Merge multiple WorkerStats into one. Delegates to config.merge_stats."""
    return merge_stats(stats_list)


#: How long a master waits for its workers to connect before giving up, in
#: seconds, when neither ``--worker-wait-timeout`` nor
#: ``PYWRKR_WORKER_WAIT_TIMEOUT`` says otherwise.
DEFAULT_WORKER_WAIT_TIMEOUT = 300.0


#: Seconds between two looks at the connected workers while the master waits.
_WAIT_CHECK_SECONDS = 0.5
#: Pause between the last worker's arrival and the last look before the run.
_SETTLE_SECONDS = 0.05


#: Seconds of silence before the system asks whether a worker's host is still
#: there, seconds between two such probes, and the probes without an answer after
#: which it closes the connection: about two minutes in all.
_KEEPALIVE = (60, 15, 4)


def _watch_for_lost_host(writer: asyncio.StreamWriter) -> None:
    """Have the system close the connection when the other host disappears.

    A worker sends nothing during a run. Without this, one that lost its power or
    its network looks the same as one that is still working.
    """
    sock = writer.get_extra_info("socket")
    # macOS calls the first of the three TCP_KEEPALIVE.
    idle = "TCP_KEEPIDLE" if hasattr(socket, "TCP_KEEPIDLE") else "TCP_KEEPALIVE"
    with contextlib.suppress(OSError, AttributeError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in zip((idle, "TCP_KEEPINTVL", "TCP_KEEPCNT"), _KEEPALIVE):
            sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)


def _peer_gone(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bool:
    """Whether the other side has closed or lost this idle connection."""
    return reader.at_eof() or reader.exception() is not None or writer.is_closing()


async def _wait_or_interrupt(
    event: asyncio.Event, timeout: float, interrupt: "Interrupt | None"
) -> bool:
    """Wait for *event*; return True when *interrupt* fired first.

    Raises ``asyncio.TimeoutError`` after *timeout* seconds, as ``wait_for`` does.
    """
    if interrupt is None:
        await asyncio.wait_for(event.wait(), timeout=timeout)
        return False
    ready = asyncio.ensure_future(event.wait())
    stop = asyncio.ensure_future(interrupt.interrupted.wait())
    try:
        done, _ = await asyncio.wait(
            {ready, stop}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        for fut in (ready, stop):
            fut.cancel()
    if not done:
        raise asyncio.TimeoutError
    return stop in done and ready not in done


async def _gather_or_interrupt(
    tasks: list[asyncio.Task],
    interrupt: "Interrupt | None",
    on_interrupt: "Callable[[], Awaitable[None]] | None" = None,
    grace: float = 0.0,
) -> bool:
    """Wait for *tasks*; on a first interrupt give them *grace* seconds, then cancel.

    Returns True when the interrupt cut the wait short, meaning at least one
    task was still unfinished when it fired. If every task had finished the run
    is complete and this returns False. The tasks that finished keep their
    results; a task that raised still raises here, as ``gather`` would have.

    On an interrupt, *on_interrupt* (if given) is started as its own task, so a
    blocked send cannot extend the grace. The grace deadline is fixed before it
    starts and ends early when every task is done or ``interrupt.force`` is set.
    """
    pending = set(tasks)
    stop = asyncio.ensure_future(interrupt.interrupted.wait()) if interrupt is not None else None
    helpers: list[asyncio.Future] = []
    interrupted = False
    try:
        while pending:
            watch = pending if stop is None else pending | {stop}
            done, _ = await asyncio.wait(watch, return_when=asyncio.FIRST_COMPLETED)
            pending -= done
            if stop is not None and stop in done:
                interrupted = bool(pending)
                break
        if interrupted and interrupt is not None:
            loop = asyncio.get_running_loop()
            grace_end = loop.time() + max(0.0, grace)
            if on_interrupt is not None:
                helpers.append(asyncio.ensure_future(on_interrupt()))
            force_waiter = asyncio.ensure_future(interrupt.force.wait())
            helpers.append(force_waiter)
            while pending and not force_waiter.done():
                remaining = grace_end - loop.time()
                if remaining <= 0:
                    break
                done, _ = await asyncio.wait(
                    pending | {force_waiter},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                pending -= done
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending)
    finally:
        if stop is not None:
            stop.cancel()
        for helper in helpers:
            helper.cancel()
        if helpers:
            await asyncio.gather(*helpers, return_exceptions=True)
    for task in tasks:
        if not task.cancelled() and task.exception() is not None:
            raise task.exception()  # type: ignore[misc]
    return interrupted


async def _close_peer(writer: asyncio.StreamWriter) -> None:
    """Close a connection to a peer without letting it raise or hang."""
    writer.close()
    with contextlib.suppress(asyncio.TimeoutError, OSError, ConnectionError):
        await asyncio.wait_for(writer.wait_closed(), timeout=_CLOSE_TIMEOUT_SECONDS)


async def _send_or_interrupt(
    writer: asyncio.StreamWriter, message: dict, interrupt: "Interrupt | None"
) -> bool:
    """Send *message*; return True when *interrupt* fired before the drain finished.

    The frame is queued whole and synchronously before the wait, so it is on the
    stream even when the interrupt abandons the drain.
    """
    _queue_msg(writer, message)
    if interrupt is None:
        await writer.drain()
        return False
    drain = asyncio.ensure_future(writer.drain())
    stop = asyncio.ensure_future(interrupt.interrupted.wait())
    try:
        await asyncio.wait({drain, stop}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.cancel()
        if not drain.done():
            drain.cancel()
            await asyncio.wait({drain})
    if drain.cancelled():
        return True
    drain.result()  # raises the drain's own ConnectionError/OSError
    return False


async def _report_interrupted_without_results(
    config: BenchmarkConfig, expect_workers: int
) -> tuple[WorkerStats, int]:
    """Report an interrupted master that has no worker results.

    Writes the zero-request report and the ``--json``/``--html-report`` files
    with ``interrupted: true``, then returns exit code 130, so the outputs exist
    as they do when some workers had finished. ``--csv`` needs latency samples,
    so none is written.
    """
    stats = WorkerStats()
    report_config = replace(
        config,
        tags={
            **config.tags,
            "workers_reported": "0",
            "workers_expected": str(expect_workers),
        },
    )
    outputs_ok = print_results(
        stats,
        0.0,
        0,
        0.0,
        report_config,
        started_at=started_at_now(),
        interrupted=True,
    )
    if not outputs_ok:
        logger.error("Master: could not write every output file for the interrupted run.")
    return stats, EXIT_INTERRUPTED


class MasterListenError(OSError):
    """The master cannot listen on the address and port that it was given."""

    def __init__(
        self, host: str | Sequence[str] | None, port: int, cause: OSError | UnicodeError
    ) -> None:
        code = cause.errno if isinstance(cause, OSError) else None
        if code is None or isinstance(cause, socket.gaierror):
            reason = getattr(cause, "strerror", None) or str(cause)
        else:
            # asyncio's own text repeats the address and the number.
            reason = os.strerror(code)
        where = host if isinstance(host, str) else ", ".join(host or ()) or "every interface"
        super().__init__(code, f"Cannot listen on {where} port {port}: {reason}")

    def __str__(self) -> str:
        return self.strerror or ""


async def run_master(
    config: BenchmarkConfig,
    host: str | Sequence[str] | None,
    port: int,
    expect_workers: int,
    worker_secret: str | None = None,
    ready: asyncio.Event | None = None,
    worker_wait_timeout: float = DEFAULT_WORKER_WAIT_TIMEOUT,
    interrupt: "Interrupt | None" = None,
) -> tuple[WorkerStats, int] | None:
    """Run in master mode: wait for workers, distribute config, collect results.

    With *interrupt* (the CLI passes one and installs the handlers), a first
    SIGINT/SIGTERM during the run sends every worker a ``stop`` message. Each
    worker ends its load, sends the numbers it has (marked ``interrupted``) and
    exits 130. The master waits up to ``WORKER_STOP_GRACE_SECONDS`` for them,
    merges what arrives, marks the result ``interrupted`` and returns exit code
    130. A second signal (``interrupt.force``) ends that wait at once. A worker
    that does not answer in time is dropped with a warning; it may still be
    sending load (a worker from before ``stop`` existed ignores it). With no
    result at all the report has zero requests (and is still written, marked
    ``interrupted``) and the code is 130.

    A result that carries ``"interrupted": true`` (a worker stopped by its own
    signal) also marks the merged run ``interrupted`` and gives 130, whatever
    the other workers did. The master does not stop the others in that case.

    An interrupt while the master still waits for workers closes the connections
    and sends nothing: no run has started, and those workers exit 1.

    The master waits up to *worker_wait_timeout* seconds for all
    *expect_workers* workers to connect and authenticate; if they have not by
    then, it logs the window it waited, closes the workers that did connect,
    and returns None. A worker still authenticating then is closed, not
    admitted. A worker that disconnects during the wait gives its place back,
    with a warning, and another one can take it.

    With a duration, the master waits for the results for three times the
    duration plus 120 seconds. A run without one has no known length, so the
    master waits for each worker until its connection ends.

    If *worker_secret* is set, each connecting worker must complete an
    HMAC-SHA256 challenge-response before it is admitted.  Workers that fail
    authentication or do not respond within ``_WORKER_AUTH_TIMEOUT_SECONDS``
    are disconnected.

    If *ready* is provided, it is set once the server is listening, so callers
    (and tests) can connect only after the bind completes instead of racing it.

    Raises ``ValueError`` when *host* is not a loopback address and no
    *worker_secret* is set: any peer that reaches the port would otherwise be
    sent the run's credentials and could forge the merged result. It is
    raised before binding, so *ready* is never set: a caller running this as
    a task should await the task (or ``asyncio.wait`` on both), not *ready*
    alone. The same holds for :class:`MasterListenError` (an ``OSError``), raised
    when the address cannot be bound, for example because the port is in use.
    """
    if not (worker_wait_timeout > 0 and math.isfinite(worker_wait_timeout)):
        raise ValueError(
            f"worker_wait_timeout must be a positive number of seconds, got {worker_wait_timeout!r}"
        )
    if config.scenario and config.scenario.data:
        validate_unique_capacity(
            config.scenario.data,
            config.users or config.connections,
            config.num_requests,
            len(config.scenario.steps),
            nodes=expect_workers,
        )
    # In a thread: resolving ``localhost`` is a blocking getaddrinfo call.
    await asyncio.to_thread(check_master_auth, host, worker_secret)
    logger.info(
        "Master: listening on %s:%s, waiting for %s worker(s)...", host, port, expect_workers
    )
    if worker_secret:
        logger.info("Master: worker authentication enabled (HMAC-SHA256).")

    worker_connections: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
    ready_event = asyncio.Event()
    # Bound before the try: the cleanup below runs even when the master is
    # cancelled while still waiting for workers, long before these are built.
    aggregator: "ProgressAggregator | None" = None
    master_exporter: "_MasterExporter | None" = None
    interrupted = False

    async def _authenticate_worker(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> bool:
        """Return True if the worker passes the HMAC challenge, False otherwise."""
        if worker_secret is None:
            return False
        peer = writer.get_extra_info("peername")
        master_nonce = os.urandom(_AUTH_NONCE_BYTES)
        try:
            await asyncio.wait_for(
                _send_msg(
                    writer,
                    {"type": "challenge", "v": _AUTH_VERSION, "nonce": master_nonce.hex()},
                ),
                timeout=_WORKER_AUTH_TIMEOUT_SECONDS,
            )
            msg = await asyncio.wait_for(
                _recv_msg(reader, max_bytes=_MAX_HANDSHAKE_BYTES),
                timeout=_WORKER_AUTH_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning("Master: auth timeout for %s", peer)
            return False
        except (ConnectionError, OSError) as e:
            # A peer that closes mid-handshake used to raise out of
            # handle_worker as an unhandled task exception, leaving the writer
            # open. Port scanners do this routinely.
            logger.warning("Master: connection lost during auth with %s: %s", peer, e)
            return False
        if msg.get("type") != "auth":
            logger.warning(
                "Master: unexpected auth message from %s (type %s)",
                peer,
                _peer_repr(msg.get("type")),
            )
            return False
        if msg.get("v") != _AUTH_VERSION:
            logger.warning(
                "Master: worker %s uses an older handshake; upgrade it to this pywrkr version",
                peer,
            )
            return False
        try:
            worker_nonce = _auth_nonce(msg)
        except ValueError:
            logger.warning("Master: worker %s sent a malformed nonce", peer)
            return False
        expected = _auth_mac(worker_secret, b"worker", master_nonce, worker_nonce)
        if not _mac_matches(msg.get("hmac"), expected):
            logger.warning("Master: auth failed for %s (wrong secret)", peer)
            return False

        # Prove the secret back, so the worker knows who it is taking orders
        # from. The proof covers the role and both nonces, so the worker's own
        # answer cannot be reflected back to it.
        proof = _auth_mac(worker_secret, b"master", master_nonce, worker_nonce)
        try:
            await asyncio.wait_for(
                _send_msg(writer, {"type": "auth_ok", "v": _AUTH_VERSION, "hmac": proof}),
                timeout=_WORKER_AUTH_TIMEOUT_SECONDS,
            )
        except (asyncio.TimeoutError, ConnectionError, OSError) as e:
            logger.warning("Master: could not send auth proof to %s: %s", peer, e)
            return False
        return True

    # Set when the wait ends, for a run or without one: nobody is admitted after it.
    wait_over = asyncio.Event()

    def drop_gone_workers() -> None:
        """Give the place of a worker that disconnected during the wait to another one."""
        for connection in [c for c in worker_connections if _peer_gone(*c)]:
            worker_connections.remove(connection)
            writer = connection[1]
            logger.warning(
                "  Worker %s disconnected before the run started (%s/%s connected)",
                writer.get_extra_info("peername"),
                len(worker_connections),
                expect_workers,
            )
            writer.close()

    def reject_surplus(writer: asyncio.StreamWriter) -> bool:
        """Close a connection beyond expect_workers; return True if it was one.

        A late, stale or retrying peer must not linger in the connection list
        and later stall result collection on a recv that never replies.
        """
        if not wait_over.is_set():
            drop_gone_workers()
        if len(worker_connections) < expect_workers:
            return False
        addr = writer.get_extra_info("peername")
        logger.warning("  Rejecting surplus worker connection: %s", addr)
        writer.close()
        return True

    async def handle_worker(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        if reject_surplus(writer):
            return
        if worker_secret:
            if not await _authenticate_worker(reader, writer):
                writer.close()
                return
            # Others may have taken the last place during the handshake.
            if reject_surplus(writer):
                return
        if wait_over.is_set():
            # The wait window closed while this worker was authenticating: the
            # run has been given up, so do not admit it and leave it waiting
            # for a config that never comes.
            logger.warning(
                "  Worker %s finished authenticating after the wait window; closing it",
                writer.get_extra_info("peername"),
            )
            writer.close()
            return
        addr = writer.get_extra_info("peername")
        _watch_for_lost_host(writer)
        worker_connections.append((reader, writer))
        logger.info(
            "  Worker connected: %s:%s (%s/%s)",
            addr[0],
            addr[1],
            len(worker_connections),
            expect_workers,
        )
        if len(worker_connections) >= expect_workers:
            ready_event.set()

    try:
        server = await asyncio.start_server(handle_worker, host, port)
    except (OSError, UnicodeError) as exc:
        raise MasterListenError(host, port, exc) from exc
    if ready is not None:
        # Signal that the listener is bound and accepting connections.
        ready.set()
    server_closed = False
    wait_deadline = time.monotonic() + worker_wait_timeout
    try:
        # Wait for all workers with a timeout. A worker sends nothing until it
        # has its config, so an end of stream here means that it is gone: look
        # for that regularly, and once more before the run starts.
        while True:
            wait_left = max(wait_deadline - time.monotonic(), 0.0)
            try:
                if await _wait_or_interrupt(
                    ready_event, min(wait_left, _WAIT_CHECK_SECONDS), interrupt
                ):
                    logger.warning("Master: interrupted while waiting for workers.")
                    # A worker still authenticating must not be admitted and then
                    # left waiting for a config that never comes.
                    wait_over.set()
                    for _, w in worker_connections:
                        await _close_peer(w)
                    return await _report_interrupted_without_results(config, expect_workers)
            except asyncio.TimeoutError:
                drop_gone_workers()
                if time.monotonic() < wait_deadline:
                    continue
            else:
                # The loop has to read a connection once to see that it is closed.
                await asyncio.sleep(_SETTLE_SECONDS)
                drop_gone_workers()
                if len(worker_connections) >= expect_workers:
                    wait_over.set()
                    break
                ready_event.clear()
                continue
            wait_over.set()
            logger.error(
                "Master: timed out after %ss waiting for workers (%s/%s connected); "
                "the window is set by --worker-wait-timeout, PYWRKR_WORKER_WAIT_TIMEOUT "
                "or run_master(worker_wait_timeout=)",
                f"{worker_wait_timeout:g}",
                len(worker_connections),
                expect_workers,
            )
            for _, w in worker_connections:
                await _close_peer(w)
            return None

        # Snapshot the first expect_workers connections and stop accepting more
        # before distributing config, so collection only ever talks to the
        # fixed set of workers we sent a config to. close() synchronously stops
        # accepting new connections; we deliberately do NOT await
        # wait_closed() here because the accepted worker connections are still
        # in use for the run, and in Python 3.12 wait_closed() blocks until
        # those handler connections finish, which would deadlock collection.
        selected = worker_connections[:expect_workers]
        server.close()
        server_closed = True

        logger.info("Master: all %s workers connected. Distributing config...", expect_workers)
        config_data = _serialize_config(config)
        progress_interval = progress_interval_for(config)
        shard_summary = _describe_sharded_load(config, len(selected))
        if shard_summary:
            logger.info(
                "Master: splitting the load across %s workers: %s", len(selected), shard_summary
            )
        # The run starts when the workers get their config (they start at once).
        started_at = started_at_now()
        dispatch_start = time.monotonic()
        # The workers that were sent (or were being sent) a config, in shard
        # order. An interrupt during distribution ends the loop; the rest never
        # got a config and are closed, and the stop below goes to these only.
        configured: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
        cut_during_config = False
        for shard_index, (reader, writer) in enumerate(selected):
            if interrupt is not None and interrupt.interrupted.is_set():
                cut_during_config = True
                break
            message: dict = {
                "type": "config",
                "config": _shard_config_load(
                    _shard_config_feeders(config_data, shard_index, len(selected)),
                    shard_index,
                    len(selected),
                ),
            }
            if progress_interval:
                message[PROGRESS_INTERVAL_KEY] = progress_interval
            # Counted before the send: the frame is queued even when an
            # interrupt abandons the drain, so this worker has its config and
            # needs the stop.
            configured.append((reader, writer))
            try:
                if await _send_or_interrupt(writer, message, interrupt):
                    cut_during_config = True
                    break
            except (ConnectionError, OSError) as e:
                # The collector sees the same dead connection and takes the
                # missing-worker path; one lost worker must not crash the master.
                logger.error("  Worker %s: could not send config: %s", shard_index, e)
        if cut_during_config:
            logger.warning("Master: interrupted while distributing config.")
            for _, writer in selected[len(configured) :]:
                await _close_peer(writer)

        logger.info("Master: benchmark running on all workers...")

        # Collect results concurrently under a single shared deadline so a slow
        # worker cannot block reads from already-finished workers and the
        # timeout is an overall budget rather than per-worker (N * timeout).
        loop = asyncio.get_event_loop()
        # Without a duration nobody knows how long the run takes: a fixed budget
        # threw away the results of healthy workers after ten minutes.
        run_start = loop.time()
        collect_budget = float(config.duration * 3 + 120) if config.duration else None

        def longest_run() -> float:
            """No result can cover more seconds than this; it bounds what a peer may claim."""
            if collect_budget is not None:
                return collect_budget
            return max(600.0, loop.time() - run_start + 60)

        all_stats: list[WorkerStats] = []
        all_have_per_second = True
        all_have_ws = True
        needs_assertions = _needs_assertion_support(config.scenario)
        worker_durations: list[float] = []
        # Workers whose own result says a signal cut their run short.
        interrupted_workers: set[int] = set()
        # Workers whose own result says their run was complete.
        complete_workers: set[int] = set()
        if progress_interval:
            aggregator = ProgressAggregator(expect_workers, progress_interval)
            master_exporter = _MasterExporter(config, aggregator, progress_interval, loop.time())
            await master_exporter.start()

        async def _collect_one(
            idx: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ):
            nonlocal all_have_per_second, all_have_ws
            try:
                while True:
                    left = None
                    if collect_budget is not None:
                        left = max(0.0, run_start + collect_budget - loop.time())
                    msg = await asyncio.wait_for(_recv_msg(reader), timeout=left)
                    if msg.get("type") != MSG_PROGRESS:
                        break
                    if aggregator is not None:
                        try:
                            aggregator.record(idx, _deserialize_progress(msg, loop.time()))
                        except _PAYLOAD_ERRORS as exc:
                            logger.warning(
                                "  Worker %s: malformed progress discarded: %s",
                                idx,
                                _peer_repr(exc, 200),
                            )
                if msg.get("type") == "error":
                    # A worker refused the run outright (e.g. it lacks the
                    # HTTP/2 backend). Say why instead of reporting a run that
                    # quietly had fewer nodes than asked for.
                    logger.error(
                        "  Worker %s refused the run: %s", idx, _peer_repr(msg.get("error"), 500)
                    )
                elif (
                    msg.get("type") == "result"
                    and needs_assertions
                    and msg.get("assertions_evaluated") is not True
                ):
                    # Merged, its unchecked responses would count as successes.
                    logger.error(
                        "  Worker %s: result discarded: it did not evaluate the scenario's "
                        "assertions (an older version?). Upgrade it to the master's version.",
                        idx,
                    )
                elif msg.get("type") == "result":
                    try:
                        # Lengths are keyed by method and literal path, independent
                        # of the cap on distinct step names.
                        ws = _deserialize_stats(
                            msg["stats"],
                            max_span=longest_run(),
                            max_rate_span=_rate_span_limit(
                                config, time.monotonic() - dispatch_start
                            ),
                            max_length_targets=len(config.scenario.steps) if config.scenario else 1,
                        )
                        # A value that slipped past validation fails here and
                        # is charged to this worker, not to the whole merge.
                        merge_worker_stats([ws])
                    except _PAYLOAD_ERRORS as exc:
                        # One node's bad payload must not take the cluster's
                        # results with it. Charge it to that worker and keep
                        # the others.
                        logger.error(
                            "  Worker %s: malformed result discarded: %s", idx, _peer_repr(exc, 200)
                        )
                    else:
                        all_stats.append(ws)
                        if "rps_per_second" not in msg["stats"]:
                            # An older node: its seconds cannot be summed in.
                            all_have_per_second = False
                        if "ws" not in msg["stats"]:
                            all_have_ws = False
                        if "latencies_running" not in msg[
                            "stats"
                        ] and ws.latencies.total_seen > len(ws.latencies):
                            logger.warning(
                                "  Worker %s: sent only a sample of its latencies (an older "
                                "version?); min, max and the connection counts are estimates.",
                                idx,
                            )
                        reported = _reported_duration(msg.get("duration"), longest_run())
                        if reported is not None:
                            worker_durations.append(reported)
                        elif msg.get("duration") is not None:
                            logger.warning(
                                "  Worker %s: ignoring an invalid duration (%.100r); "
                                "it must be a number from 0 to %ss",
                                idx,
                                msg.get("duration"),
                                f"{longest_run():g}",
                            )
                        # Only a real true counts: a result from before the
                        # field existed has none, and anything else is noise.
                        if msg.get("interrupted") is True:
                            interrupted_workers.add(idx)
                        elif msg.get("interrupted") is False:
                            complete_workers.add(idx)
                        addr = writer.get_extra_info("peername")
                        logger.info(
                            "  Worker %s:%s finished: %s requests, %s errors",
                            addr[0],
                            addr[1],
                            f"{ws.total_requests:,}",
                            ws.errors,
                        )
                else:
                    logger.error(
                        "  Worker %s: unexpected message type: %s", idx, _peer_repr(msg.get("type"))
                    )
            except (asyncio.TimeoutError, ConnectionError, OSError) as e:
                if isinstance(e, TimeoutError) and not str(e):  # the budget, not the network
                    logger.error("  Worker %s: no result within %gs", idx, collect_budget)
                else:
                    logger.error("  Worker %s: error receiving results: %s", idx, e)
            finally:
                # A misbehaving peer may have already reset the connection, or
                # stopped reading; neither may crash or hang the collection.
                await _close_peer(writer)

        collectors = [
            asyncio.create_task(_collect_one(i, reader, writer))
            for i, (reader, writer) in enumerate(configured)
        ]
        peer_names = [w.get_extra_info("peername") for _, w in configured]

        async def _send_stop() -> None:
            """Tell every worker still running to stop. Sole writer after config."""
            logger.warning("Master: interrupted; asking the workers to stop...")

            async def _one(writer: asyncio.StreamWriter) -> None:
                with contextlib.suppress(asyncio.TimeoutError, ConnectionError, OSError):
                    await asyncio.wait_for(
                        _send_msg(writer, {"type": MSG_STOP}),
                        timeout=_STOP_SEND_TIMEOUT_SECONDS,
                    )

            await asyncio.gather(
                *(_one(w) for (_, w), c in zip(configured, collectors) if not c.done())
            )

        interrupted = await _gather_or_interrupt(
            collectors, interrupt, on_interrupt=_send_stop, grace=WORKER_STOP_GRACE_SECONDS
        )
        # Set even with no collector left to notice: an interrupt that landed
        # during distribution can leave nothing configured.
        interrupted = interrupted or cut_during_config
        if interrupted and len(complete_workers) == expect_workers:
            # The signal landed after every run had ended, while results were
            # still in transit. Nothing was cut short, so it is not an
            # interrupted run, as a late signal is not in a single run.
            interrupted = False
        if interrupted:
            silent = [str(peer_names[i]) for i, c in enumerate(collectors) if c.cancelled()]
            if silent:
                logger.warning(
                    "Master: %s worker(s) did not stop in time and may still be sending load: %s",
                    len(silent),
                    ", ".join(silent),
                )
    finally:
        if master_exporter is not None:
            # aclose() is idempotent, and emitting the final cluster snapshot
            # here rather than on the happy path is what makes a run killed
            # mid-flight still leave its last interval behind.
            with contextlib.suppress(asyncio.CancelledError):
                await master_exporter.aclose(asyncio.get_event_loop().time())
        if not server_closed:
            server.close()

    # The master's own signal cut the run (``interrupted``), and a worker's
    # result can say its own signal did; either marks the merged run.
    master_interrupted = interrupted
    interrupted = master_interrupted or bool(interrupted_workers)

    if not all_stats:
        if interrupted:
            logger.warning(
                "Master: interrupted before any worker finished; reporting an empty run."
            )
            return await _report_interrupted_without_results(config, expect_workers)
        logger.error("Master: no results received from workers.")
        return None

    # Merge and report
    merged = merge_worker_stats(all_stats)
    # Use the real measured wall-clock reported by the workers (max, since they
    # run in parallel) instead of fabricating a fixed window: in request-count
    # (-n) mode config.duration is None, and in duration mode the run may end a
    # little off the requested value. Either way the reported Requests/sec and
    # any rps/throughput threshold must describe the load actually applied.
    if worker_durations:
        actual_duration = max(worker_durations)
    elif config.duration:
        actual_duration = config.duration
    else:
        actual_duration = 10.0

    if all_have_per_second:
        # Each node counted from its own run start, so nodes line up to within
        # the start-command skew (typically under a second).
        merged.rps_per_second = fit_rps_per_second(
            merged.rps_per_second, rps_slot_duration(config.duration, actual_duration)
        )
    else:
        # A node without rps_per_second would leave holes in the sum; the
        # reports bucket rps_timeline instead for this run.
        merged.rps_per_second = []

    if config.verify_content_length and any(
        s.declared_lengths is None and s.total_requests for s in all_stats
    ):
        logger.warning(
            "Master: a worker did not send the lengths it saw (an older version?); "
            "--verify-length cannot compare its responses with those of the other workers."
        )

    if merged.ws is not None and not all_have_ws:
        logger.warning(
            "Master: a worker did not send WebSocket statistics (an older version?); "
            "the websocket section is left out."
        )
        merged.ws = None

    logger.info("Master: %s worker(s) reported. Merged results:", len(all_stats))
    # The report covers every node that reported. -c and -u are per worker, while
    # -n is the cluster's total. How many nodes reported rides along with the
    # numbers, so a partial run stays identifiable in JSON output and in whatever
    # the metrics landed in -- not only in the exit code.
    reported = len(all_stats)
    report_config = replace(
        config,
        connections=config.connections * reported,
        users=None if config.users is None else config.users * reported,
        rate_nodes=reported,
        tags={
            **config.tags,
            "workers_reported": str(reported),
            "workers_expected": str(expect_workers),
        },
        _quiet=False,
    )
    # As in a single run: with -u the concurrency is the number of users, and the
    # connection pool is recorded on its own (``pool_size``).
    concurrency = report_config.connections if report_config.users is None else report_config.users

    # A worker that refused the run, timed out, or sent something unusable was
    # only ever logged. As long as one node reported, the master merged the
    # partial set and exited 0 -- so a 4-node CI gate where 3 nodes failed
    # passed on a quarter of the intended load.
    missing = reported < expect_workers and not master_interrupted
    failure = (
        f"only {reported} of {expect_workers} workers returned results"
        if missing and not config.allow_partial
        else None
    )

    def report_workers() -> None:
        if interrupted_workers:
            logger.warning(
                "Master: %s of %s workers were interrupted; the report covers the load they "
                "applied before they stopped.",
                len(interrupted_workers),
                expect_workers,
            )
        if master_interrupted:
            logger.warning(
                "Master: interrupted; reporting the results of %s of %s workers.",
                reported,
                expect_workers,
            )
        elif failure is not None:
            logger.error(
                "Master: only %s of %s workers returned results -- the run carried "
                "less load than asked for. Pass --allow-partial to accept this.",
                reported,
                expect_workers,
            )
        elif missing:
            logger.warning(
                "Master: %s of %s workers returned results; "
                "reporting the partial run because --allow-partial was given",
                reported,
                expect_workers,
            )
        if merged.crashed_workers:
            logger.error(
                "Master: %d connection(s) or virtual user(s) crashed on the workers; "
                "see the workers' logs.",
                merged.crashed_workers,
            )

    # The workers export and judge nothing (see run_worker_node): the gates and
    # exports belong to the merged result. Worker timelines are rebased to
    # [0, duration) offsets in merge_worker_stats, hence start_time=0.0 rather
    # than the master's own (unrelated) monotonic clock.
    exit_code = await finish_run(
        merged,
        actual_duration,
        concurrency,
        report_config,
        start_time=0.0,
        started_at=started_at,
        interrupted=interrupted,
        export_errors=master_exporter.export_errors() if master_exporter is not None else [],
        export_tags={"role": "master"},
        failure=failure,
        after_report=report_workers,
    )

    return merged, exit_code


def _current_loop() -> "asyncio.AbstractEventLoop | None":
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class _ProgressReporter:
    """Forwards a worker's interval snapshots to the master.

    Snapshots are queued and sent by one task so the stream has a single writer:
    interleaving frames from two coroutines would corrupt both messages. A queue
    that fills is drained of its oldest entry rather than blocking the run --
    the newest interval is the one worth having, and the drop is counted.

    :meth:`submit` is called from the exporter's executor thread, not from the
    event loop, so every queue touch is bounced back onto the loop with
    ``call_soon_threadsafe``. ``asyncio.Queue`` is not thread-safe: a
    ``put_nowait`` from another thread can enqueue without waking the getter,
    which leaves the sender parked forever on a queue that is not empty.
    """

    _QUEUE_SIZE = 8

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self._writer = writer
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=self._QUEUE_SIZE)
        self._task: "asyncio.Task | None" = None
        self._loop_ref: "asyncio.AbstractEventLoop | None" = None
        self._seq = 0
        self.sent = 0
        self.dropped = 0
        self.failed = 0

    async def start(self) -> None:
        self._loop_ref = asyncio.get_running_loop()
        self._task = asyncio.create_task(self._loop())

    def submit(self, snapshot: "Snapshot") -> None:
        """Called from the exporter's thread; must never block the run."""
        self._seq += 1
        payload = _serialize_snapshot(snapshot, self._seq)
        loop = self._loop_ref
        if loop is None or loop is _current_loop():
            self._enqueue(payload)
            return
        loop.call_soon_threadsafe(self._enqueue, payload)

    def _enqueue(self, payload: dict) -> None:
        """Always runs on the event loop that owns the queue."""
        try:
            self._queue.put_nowait(payload)
        except asyncio.QueueFull:
            with contextlib.suppress(asyncio.QueueEmpty):
                self._queue.get_nowait()
                self._queue.task_done()
            self.dropped += 1
            with contextlib.suppress(asyncio.QueueFull):
                self._queue.put_nowait(payload)

    async def _loop(self) -> None:
        while True:
            payload = await self._queue.get()
            try:
                await _send_msg(self._writer, payload)
                self.sent += 1
            except (ConnectionError, OSError) as e:
                # The master went away. The run continues -- it is the thing
                # being measured -- and the result send will report the failure.
                self.failed += 1
                logger.debug("Worker: could not send progress: %s", e)
            finally:
                self._queue.task_done()

    async def aclose(self) -> None:
        if self._task is None:
            return
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._queue.join(), timeout=5.0)
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            _ = await self._task
        self._task = None
        if self.dropped or self.failed:
            logger.warning(
                "Worker: progress reporting sent %d, dropped %d, failed %d",
                self.sent,
                self.dropped,
                self.failed,
            )


async def _watch_master(
    reader: asyncio.StreamReader, interrupt: "Interrupt", lost: asyncio.Event
) -> None:
    """Read the master's messages while the benchmark runs (the only reader).

    A ``stop`` sets ``interrupt.interrupted``. It must not call
    ``interrupt.handle_signal()``: after a local Ctrl-C that would count as the
    second signal and force the run. A closed or broken connection sets *lost*
    (unless the run was already being stopped) and stops the run at once: there
    is no reconnect, so the result could never be delivered, and carrying on
    would only load the target with nobody in control. Anything else is ignored,
    so a newer master can add messages.
    """
    while True:
        try:
            msg = await _recv_json(reader)
        except (ConnectionError, OSError) as e:
            if not interrupt.interrupted.is_set():
                lost.set()
                logger.error("Worker: lost the connection to the master: %s; stopping.", e)
            interrupt.interrupted.set()
            interrupt.force.set()
            return
        if isinstance(msg, dict) and msg.get("type") == MSG_STOP:
            logger.info("Worker: the master asked to stop; ending the run.")
            interrupt.interrupted.set()
        else:
            logger.debug("Worker: ignoring unexpected message from master: %s", _peer_repr(msg))


async def run_worker_node(
    master_host: str,
    master_port: int,
    worker_secret: str | None = None,
    interrupt: "Interrupt | None" = None,
) -> int:
    """Run in worker mode: connect to master, receive config, run benchmark, send results.

    If *worker_secret* is provided, the handshake is mutual HMAC-SHA256 (version
    2): the master sends a nonce, the worker answers with a nonce of its own and
    a proof, and the master must return a proof before the worker will accept a
    config from it. Each proof covers a role label and both nonces, under a key
    derived from the secret, so one worker's answer cannot be relayed to
    another. A master that speaks the older handshake is refused, and so is a
    worker that speaks it: there is no fallback, and master and workers must
    run the same pywrkr version.

    The secret authenticates both ends; it does not encrypt anything. The
    channel is plain TCP, so the config -- including any basic_auth and
    headers -- and the results travel in clear text. Run it on a trusted
    network or tunnel it.

    Without a secret the worker only runs against a loopback master (#304),
    and it refuses a config whose target is not http(s) whatever the secret.

    During the run the worker also reads the master: a ``stop`` message ends the
    load, the worker sends what it measured (``"interrupted": true``) and returns
    130. A lost connection ends the load too, and returns 1 with nothing sent.
    A SIGINT/SIGTERM during the run does the same as a ``stop``. Pass *interrupt*
    to share one signal state, whose handlers the caller installs; without it
    the worker installs its own around the run only. Before and after the run a
    Ctrl-C raises ``KeyboardInterrupt`` as usual.

    Returns:
        0 when a benchmark ran to its end and its results reached the master.
        130 when the run was cut short, by a signal or by the master's ``stop``,
        even if the partial result could not be delivered. 1 on every other
        give-up path, including a master that vanished mid-run. An orchestrator
        -- systemd, a k8s Job, a Jenkins agent -- has no other way to tell a
        completed run from a five-minute wait for a master that never appeared.
    """
    master_host = normalize_host(master_host)
    try:
        await asyncio.to_thread(check_worker_auth, master_host, worker_secret)
    except ValueError as e:
        logger.error("Worker: %s", e)
        return 1
    # A typo in the guard's variable must not turn it off silently (#485). The
    # control connection to the master is not a target and is not guarded.
    try:
        deny_private_targets()
    except ValueError as e:
        logger.error("Worker: %s", e)
        return 1
    logger.info("Worker: connecting to master at %s:%s...", master_host, master_port)

    try:
        reader, writer = await asyncio.open_connection(master_host, master_port)
    except (OSError, ConnectionError) as e:
        # ConnectionRefusedError used to escape as a raw traceback, which is a
        # poor way to tell an orchestrator the master is not up yet.
        logger.error("Worker: cannot reach master at %s:%s: %s", master_host, master_port, e)
        return 1
    logger.info("Worker: connected to master, waiting for config...")

    try:
        if worker_secret:
            try:
                challenge = await asyncio.wait_for(
                    _recv_msg(reader, max_bytes=_MAX_HANDSHAKE_BYTES),
                    timeout=_WORKER_AUTH_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.error("Worker: timed out waiting for auth challenge from master")
                return 1
            except (ConnectionError, OSError) as e:
                logger.error("Worker: connection lost while waiting for the auth challenge: %s", e)
                return 1
            if challenge.get("type") != "challenge":
                logger.error(
                    "Worker: expected auth challenge, got %s",
                    _peer_repr(challenge.get("type")),
                )
                return 1
            if challenge.get("v") != _AUTH_VERSION:
                logger.error(
                    "Worker: the master uses an older, insecure handshake; upgrade it to this "
                    "pywrkr version. Refusing to run"
                )
                return 1
            try:
                master_nonce = _auth_nonce(challenge)
            except ValueError:
                logger.error("Worker: the master sent a malformed challenge nonce; refusing to run")
                return 1
            # Our own nonce, for the master to sign. Both proofs cover both
            # nonces and a role, so a listener cannot relay one worker's
            # answer to another and pass as the master.
            worker_nonce = os.urandom(_AUTH_NONCE_BYTES)
            try:
                await asyncio.wait_for(
                    _send_msg(
                        writer,
                        {
                            "type": "auth",
                            "v": _AUTH_VERSION,
                            "nonce": worker_nonce.hex(),
                            "hmac": _auth_mac(worker_secret, b"worker", master_nonce, worker_nonce),
                        },
                    ),
                    timeout=_WORKER_AUTH_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.error("Worker: timed out sending auth response to master")
                return 1
            except (ConnectionError, OSError) as e:
                logger.error("Worker: connection lost while sending the auth response: %s", e)
                return 1
            try:
                proof = await asyncio.wait_for(
                    _recv_msg(reader, max_bytes=_MAX_HANDSHAKE_BYTES),
                    timeout=_WORKER_AUTH_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.error("Worker: timed out waiting for the master to prove the secret")
                return 1
            except (ConnectionError, OSError) as e:
                logger.error("Worker: connection lost while authenticating the master: %s", e)
                return 1
            if proof.get("type") != "auth_ok":
                logger.error(
                    "Worker: master did not prove the shared secret (got %s); refusing to run",
                    _peer_repr(proof.get("type")),
                )
                return 1
            expected_proof = _auth_mac(worker_secret, b"master", master_nonce, worker_nonce)
            if not _mac_matches(proof.get("hmac"), expected_proof):
                logger.error("Worker: master failed the shared-secret check; refusing to run")
                return 1
        try:
            msg = await asyncio.wait_for(_recv_msg(reader), timeout=_WORKER_RECV_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.error(
                "Worker: timed out after %ss waiting for config from master",
                _WORKER_RECV_TIMEOUT_SECONDS,
            )
            return 1
        except (ConnectionError, OSError) as e:
            logger.error("Worker: failed to receive config from master: %s", e)
            return 1
        if msg.get("type") != "config":
            logger.error("Worker: unexpected message type: %s", _peer_repr(msg.get("type")))
            return 1
        refusal: str | None = None
        try:
            config = _deserialize_config(msg["config"])
        except Exception as e:  # any parse failure is a refusal, never a traceback
            # Parser errors can contain credentials or other private values.
            reason = str(e) if isinstance(e, _ConfigFieldError) else type(e).__name__
            logger.error("Worker: malformed config from master: %s", reason)
            refusal = f"worker refused: malformed config ({reason})"
        else:
            try:
                check_worker_target(config)
            except ValueError as e:
                logger.error("Worker: refusing the config: %s", e)
                refusal = f"worker refused: {e}"
        if refusal is not None:
            with contextlib.suppress(OSError, ConnectionError):
                await _send_msg(writer, {"type": "error", "error": refusal})
            return 1
        logger.info("Worker: received config. Target: %s", loggable_url(config.url))
        # --worker exits main() before the CLI's own call, so the process that
        # issues the requests applies the master's verbosity here.
        apply_verbosity_logging(config.verbosity)
        # The master exports the merged cluster result. A worker pushing its own
        # partial, untagged stats to the same collector would duplicate or
        # collide with it, and its exit code is never seen. The interval stays:
        # the progress snapshots that flow to the master are driven by it.
        config.otel_endpoint = None
        config.prom_remote_write = None

        # The master decides the protocol, but each worker needs the backend
        # installed locally. Fail here with the fix, rather than silently
        # contributing HTTP/1.1 load to what is reported as an HTTP/2 run.
        if config.http2 and deny_private_targets():
            message = f"{DENY_PRIVATE_ENV} does not support --http2"
            logger.error("Worker: the master requested --http2, but %s", message)
            with contextlib.suppress(OSError, ConnectionError):
                await _send_msg(writer, {"type": "error", "error": f"worker: {message}"})
            return 1
        if config.http2 and not http2_available():
            logger.error(
                "Worker: the master requested --http2, but the HTTP/2 backend is not "
                "installed on this node. Install it with: %s",
                HTTP2_INSTALL_HINT,
            )
            with contextlib.suppress(OSError, ConnectionError):
                await _send_msg(
                    writer,
                    {
                        "type": "error",
                        "error": f"worker lacks the HTTP/2 backend ({HTTP2_INSTALL_HINT})",
                    },
                )
            return 1
        logger.info("Worker: starting benchmark...")

        # The master asks for progress by putting an interval in the config
        # message. Absent -- which is also what an old master looks like -- means
        # stay silent, so this never sends a message the peer cannot read.
        progress_interval = requested_progress_interval(msg)
        reporter: "_ProgressReporter | None" = None
        if progress_interval is not None:
            config.export_interval = float(progress_interval)
            reporter = _ProgressReporter(writer)
            await reporter.start()
            logger.info("Worker: reporting progress to master every %.1fs", progress_interval)

        # The run's own measured duration comes from on_complete; the wall clock
        # (which includes teardown) is only the fallback if it never fired.
        run_start = time.monotonic()
        measured: list[float] = []

        def _on_complete(_stats: WorkerStats, actual_duration: float, _concurrency: int) -> None:
            measured.append(actual_duration)

        own_interrupt = interrupt is None
        run_interrupt = Interrupt() if interrupt is None else interrupt
        uninstall = run_interrupt.install() if own_interrupt else None
        lost = asyncio.Event()
        watcher = asyncio.create_task(_watch_master(reader, run_interrupt, lost))
        # Run the appropriate benchmark
        try:
            if config.users is not None:
                stats, code = await run_user_simulation(
                    config,
                    on_snapshot=reporter.submit if reporter else None,
                    on_complete=_on_complete,
                    interrupt=run_interrupt,
                )
            else:
                stats, code = await run_benchmark(
                    config,
                    on_snapshot=reporter.submit if reporter else None,
                    on_complete=_on_complete,
                    interrupt=run_interrupt,
                )
        finally:
            # Only the reporter and then the result send write to this stream,
            # one after the other: two writers would interleave frames and
            # corrupt both messages. The watcher only reads.
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
            if reporter is not None:
                await reporter.aclose()
            if uninstall is not None:
                uninstall()
        run_duration = measured[0] if measured else time.monotonic() - run_start
        # From the code the run returned, not from the event: the run sampled it
        # when the load ended, and a signal after that must not mark a complete run.
        cut = code == EXIT_INTERRUPTED

        logger.info(
            "Worker: benchmark %s. %s requests, %s errors",
            "interrupted" if cut else "complete",
            f"{stats.total_requests:,}",
            stats.errors,
        )
        if lost.is_set():
            # Nobody to send to, and the master has given up on this worker.
            return 1

        # Send results back to master, including the measured run duration.
        result = {
            "type": "result",
            "stats": _serialize_stats(stats),
            "duration": run_duration,
            "interrupted": cut,
            # Tells the master that every assert_* rule was evaluated (#588).
            "assertions_evaluated": True,
        }
        try:
            await asyncio.wait_for(
                _send_flushed(writer, result),
                timeout=_INTERRUPTED_SEND_TIMEOUT_SECONDS if cut else None,
            )
        except (asyncio.TimeoutError, ConnectionError, OSError) as e:
            logger.error(
                "Worker: could not send results to the master: %s", str(e) or "it stopped reading"
            )
            return EXIT_INTERRUPTED if cut else 1
        logger.info("Worker: results sent to master. Done.")
        return EXIT_INTERRUPTED if cut else 0
    finally:
        # The master may have reset the connection; closing must not turn the
        # exit code into a traceback.
        await _close_peer(writer)
