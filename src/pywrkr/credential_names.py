"""Which header, query, form and JSON names look like they hold a credential.

One rule for the whole package: the check that refuses to send credentials over
unverified TLS, and the warning of ``har-import`` about recorded ones. With a
rule each, a token header could pass the first and be named by the second (#708).
"""

from __future__ import annotations

import re

# The base is a substring rule (see _COMPACT_RE), applied to the lower-cased name
# with separators removed, so "passWord", "x-api-keys" and "apikeyid" all match.
# The only names it deliberately passes are the ordinary words below: each is cut
# out of the name before the match, so "monkey" is quiet but "monkey_api_key" is
# not. Leaning towards a match is intended: a missed credential is sent or
# committed silently, a spurious one costs a glance or an option.
_ORDINARY_WORDS = tuple(
    sorted(
        {
            # ...key
            "monkey", "donkey", "turkey", "hockey", "jockey", "whiskey", "turnkey",
            "keyboard", "keyword", "keynote", "keyframe", "keystroke", "hotkey",
            "sortkey", "cachekey", "idempotencykey", "partitionkey", "foreignkey",
            "publickey", "dedupkey", "keyspace",
            # ...sig
            "design", "signup", "signin", "signout", "signal", "assign", "assignee",
            "assigned", "assignment", "consign",
            "resign", "insight",
            # ...secret
            "secretary",
            # ...pass
            "passport", "passenger", "passage", "passive", "passed", "passing",
            "passes", "compass", "bypass", "surpass", "trespass", "overpass",
            "underpass", "passthrough",
            # ...token: counts and pagination cursors, not secrets
            "maxtokens", "maxnewtokens", "prompttokens", "completiontokens",
            "totaltokens", "inputtokens", "outputtokens", "stoptokens", "numtokens",
            "tokencount", "tokenizer", "nexttoken", "pagetoken", "nextpagetoken",
            "continuationtoken", "csrftokencount",
            # ...auth and author
            "author", "authority", "authtype", "authprovider", "authmethod", "authscheme",
            # ...cookie
            "cookieconsent", "cookiepolicy",
        },
        key=len,
        reverse=True,
    )
)  # fmt: skip
_COMPACT_RE = re.compile(
    r"token|key|secret|pass|pwd|sig|credential|sessid|session|jwt|cookie|csrf|xsrf"
)
_SEGMENT_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
# Short words that are a credential only as a whole segment ("sid", "otp"), and
# ones that are only as the last segment ("card_pin", but not "pin_code_hint").
_WHOLE_SEGMENTS = frozenset({"sid", "otp", "bearer"})
_LAST_SEGMENTS = frozenset({"pin"})
# "X-Auth", "oauth", "authn" and "Authentication", but not "author".
_AUTH_SEGMENT_RE = re.compile(r"auth[nz]?$|authorization|authenticat")
# Longer names are treated as values, not judged.
_MAX_NAME_LENGTH = 256


def is_credential_name(name: str) -> bool:
    """Whether a header, query, form or JSON field name looks like a credential."""
    if len(name) > _MAX_NAME_LENGTH:
        # A "name" this long is a value (a base64 blob posted as a form body,
        # whose "+" the form parser has already turned into spaces).
        return False
    segments = [segment.lower() for segment in _SEGMENT_RE.findall(name)]
    compact = "".join(segments)
    # An ordinary word is cut out only where it lines up with the name's own
    # segment boundaries: "sortKey" and "max_tokens" go quiet, but "common_key"
    # (not "monkey"), "presignedUrl" (not "resign") and "login_by_password"
    # (not "bypass") still count.
    bounds = [0]
    for segment in segments:
        bounds.append(bounds[-1] + len(segment))
    masked = list(compact)
    for word in _ORDINARY_WORDS:
        start = compact.find(word)
        while start != -1:
            end = start + len(word)
            if start in bounds and end in bounds:
                masked[start:end] = "|" * len(word)
            start = compact.find(word, start + 1)
    if _COMPACT_RE.search("".join(masked)):
        return True
    left = [s for s, start in zip(segments, bounds) if masked[start] != "|"]
    if any(s in _WHOLE_SEGMENTS or _AUTH_SEGMENT_RE.search(s) for s in left):
        return True
    words = [s for s in left if not s.isdigit()]
    return bool(words) and words[-1] in _LAST_SEGMENTS
