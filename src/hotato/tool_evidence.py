"""Check recorded calls only. Never invoke a tool or infer an action from speech."""
import json
import math
import re

MAX_BYTES = 2 * 1024 * 1024
MARKER = re.compile(r"[\[<](?:redacted|masked|unknown|unk|inaudible|unintelligible|silence|"
                    r"missing|crosstalk|phone|email|name|address|person|number|pii|card|credit_card|"
                    r"ssn|date|us_ssn|location|iban|ip_address|url|nrp)[^\]>]*[\]>]|\*{3,}", re.I)

FAILED = {"error", "fail", "failed", "timeout", "timed_out",
          "failure", "err", "errored", "unsuccessful", "not_successful",
          "aborted", "invalid", "unauthorized", "unauthorised", "not_authorized",
          "not_authorised", "forbidden", "not_found", "notfound", "not_allowed",
          "not_permitted", "bad_request", "internal_error", "server_error", "exception",
          "insufficient_funds"}
REFUSALS = ("denied", "declined", "refused", "rejected")
OUTCOME_SUFFIXES = "|".join((*REFUSALS, "pending", "cancelled", "canceled"))
NO_ERROR = {"", "none", "null", "no_error", "no_errors", "no_errors_found", "n/a", "na", "ok",
            "success", "successful", "approved", "false"}
# What became of an order, a claim or a card: the right answer of one tool, a failure of another.
OUTCOMES = {*REFUSALS, "cancelled", "canceled", "reversed", "voided", "rolled_back", "revoked",
            "expired", "incomplete", "not_completed", "blocked", "unavailable"}
INVOCATION_FAILURES = OUTCOMES - {"blocked", "unavailable"}
ERROR_FIELDS = ("error", "errors", "error_type", "error.type", "errorType", "error_message",
                "error_code", "errorCode")
FINAL = {"ok", "success", "succeeded", "complete", "completed", "confirmed",
         "booked", "refunded", "paid", "sent", "delivered", "done"}
UNFINISHED = {"pending", "processing", "in_progress", "queued", "awaiting_authorization", "202"}


OUTCOME_FLAGS = OUTCOMES | UNFINISHED
HTTP_CODES = {"http_status", "status_code", "http_status_code", "httpStatus", "statusCode",
              "httpStatusCode", "http.status_code", "http.response.status_code"}
ENVELOPES = ("result", "data", "response", "output", "items", "results")
RECEIPT_FIELDS = HTTP_CODES | {
    *ENVELOPES, *OUTCOME_FLAGS, "hotato.result.unsure", "status", "ok",
    "success", "failed", "is_error", "isError", "state", "approved", "reversal", *ERROR_FIELDS,
}


PAYLOAD_KEYS = {
    "arguments": ("arguments", "gen_ai.tool.call.arguments", "input.value", "ai.toolCall.args",
                  "traceloop.entity.input", "tool_arguments", "lk.function_tool.arguments"),
    "result": ("result", "gen_ai.tool.call.result", "output.value", "ai.toolCall.result",
               "traceloop.entity.output", "tool_response", "lk.function_tool.output", "output"),
}


def need(ok, message):
    if not ok:
        raise ValueError(message)


def _unique(items):
    obj = dict(items)
    need(len(obj) == len(items), "A JSON field was supplied twice.")
    return obj


def _finite(x):
    result = float(x)
    need(math.isfinite(result), "A number must be finite.")
    return result


def loads(text):
    """JSON of at most 2 MiB with ordinary numbers and no field twice, else ValueError."""
    need(isinstance(text, str) and len(text.encode("utf-8", "replace")) <= MAX_BYTES,
         "Use a JSON document of at most 2 MiB.")
    try:
        result = json.loads(text, object_pairs_hook=_unique, parse_float=_finite,
                            parse_constant=_finite)
        json.dumps(result, ensure_ascii=False).encode("utf-8")
        return result
    except (json.JSONDecodeError, RecursionError, UnicodeError) as exc:
        raise ValueError("Use valid UTF-8 JSON with ordinary numbers and double quotes.") from exc


def decode_payload(value):
    """Unwrap one JSON object only. Keep other values distinct from an absent copy."""
    if isinstance(value, str):
        try:
            decoded = loads(value)
        except ValueError:
            return value
        if isinstance(decoded, dict):
            return decoded
    return value


def payload_copies(span, key):
    """A null field does not hide a recorded value in the other location."""
    sources = [s for s in (span, span.get("attributes")) if isinstance(s, dict)]
    copies = [decode_payload(s[k]) for s in sources for k in PAYLOAD_KEYS[key] if s.get(k) is not None]
    if any(s.get(f"hotato.{key}.redacted") for s in sources):
        copies.append(None)  # a known withheld copy, unlike an absent JSON field
    return copies


def export_evidence(span, attrs):
    """Preserve evidence when an exporter flattens or omits top-level fields.
    Never copy private payloads into a format that omitted them.
    """
    from .assert_ import _json_equal, _tool_names

    names = _tool_names(span)
    if names - _tool_names(attrs):
        if len(names) == 1:
            attrs["name"] = next(iter(names))
        else:
            attrs["hotato.tool.conflicting_names"] = sorted(names)
    if invocation_failed(span):
        attrs["failed"] = True
        if set(error_messages(span)).difference(error_messages(attrs)):
            attrs["hotato.error.redacted"] = True
    elif span.get("type") == "tool_call":
        # A contradiction in the invocation metadata invalidates the receipt
        # without proving that the tool errored.
        try:
            item = span_receipt(span)
            if receipt_state(item, {}) == "unsure":
                attrs["hotato.result.unsure"] = True
        except ValueError:
            attrs["hotato.tool.receipt_conflict"] = True
    for flag in ("hotato.content.redacted", "hotato.result.failed"):
        if span.get(flag):
            attrs[flag] = True
    for key in PAYLOAD_KEYS:
        mask = f"hotato.{key}.shared_fields"
        prior = [s[mask] for s in (span, span.get("attributes")) if isinstance(s, dict) and mask in s]
        if prior:
            if not all(isinstance(v, list) and all(isinstance(k, str) for k in v) for v in prior):
                attrs[f"hotato.{key}.redacted"] = True
                continue
            attrs[mask] = sorted(set.intersection(*(set(v) for v in prior)))
        recorded = payload_copies(attrs, key)
        if not recorded:
            continue
        lost = [v for v in payload_copies(span, key) if not any(_json_equal(v, r) for r in recorded)]
        if not lost:
            continue
        # Preserve only agreement, never values from the dropped copy. A
        # hidden failure or malformed object cannot be certified field by field.
        copies = recorded + lost
        if not all(isinstance(v, dict) for v in copies):
            attrs[f"hotato.{key}.redacted"] = True
            continue
        common = set(recorded[0])
        for v in copies[1:]:
            common = {k for k in common if k in v and _json_equal(v[k], recorded[0][k])}
        if mask in attrs:
            common.intersection_update(attrs[mask])
        attrs[mask] = sorted(common)
        if key == "result":
            # A refusal shared by both copies can still be requested by the
            # rule. A refusal only in the omitted copy must not certify success
            # on the shared fields, nor turn into an invocation error.
            shared = {k: recorded[0][k] for k in common}
            outcomes = {receipt_state({"result": v}, shared) for v in lost}
            if "failed" in outcomes:
                attrs["hotato.result.failed"] = True
            elif outcomes & {"unknown", "unsure"}:
                attrs["hotato.result.redacted"] = True


def error_messages(span):
    """Read only error text on the invocation and its result envelopes.
    An empty string represents missing text, not a known regex nonmatch.
    """
    sources = [s for s in (span, span.get("attributes")) if isinstance(s, dict)]
    pending = sources + payload_copies(span, "result")
    while pending:
        obj = pending.pop()
        if isinstance(obj, list):
            pending.extend(obj)
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("hotato.error.redacted"):
            yield ""
        for key in ("error", "errors"):
            value = obj.get(key)
            for error in value if isinstance(value, list) else [value]:
                if isinstance(error, dict):
                    error = error.get("message", "")
                if isinstance(error, str):
                    yield error
        for key in ("error_message", "status.message"):
            if isinstance(obj.get(key), str):
                yield obj[key]
        status = obj.get("status")
        if isinstance(status, dict) and isinstance(status.get("message"), str):
            yield status["message"]
        if isinstance(obj.get("message"), str) and (
                any(obj is s for s in sources) or failed({"result": obj})):
            yield obj["message"]
        pending.extend(obj[k] for k in ENVELOPES if isinstance(obj.get(k), (dict, list)))


def _agree(key, left, right):
    """"ok" and "confirmed", or 200 and "200", say the same."""
    from .assert_ import _json_equal

    if key in ERROR_FIELDS and not _error(left) and not _error(right):
        return True
    if key in HTTP_CODES or key in ("status", "state"):
        codes = [_http_code(v) for v in (left, right)]
        if all(200 <= c < 300 and c != 202 if c else _word(v) in FINAL for c, v in zip(codes, (left, right))):
            return True
        if codes[0] and codes[0] == codes[1]:
            return True
    return _json_equal(left, right)


def span_receipt(span):
    """What a tool span says about its call, beside the arguments and the result."""
    from .otel_voice import _bridge_outcome

    span = _bridge_outcome(span)
    attrs = span.get("attributes", {})
    if not isinstance(attrs, dict):
        raise ValueError("Use an object for span attributes.")
    if span.get("hotato.tool.receipt_conflict") or attrs.get("hotato.tool.receipt_conflict"):
        raise ValueError("A tool span and its attributes disagree.")
    # A span-level "output" is a result copy, not a second, unrequested
    # business outcome. An output nested inside a receipt remains an envelope.
    fields = RECEIPT_FIELDS - {"result", "output"}
    for key in fields & attrs.keys() & span.keys():
        if not _agree(key, span[key], attrs[key]):
            raise ValueError("A tool span and its attributes disagree.")
    item = {k: v for k, v in {**attrs, **span}.items() if k in fields}
    # The outer type identifies the span; the attribute type describes the payload.
    if str(attrs.get("type", "")).strip().casefold() == "error":
        item["error_type"] = "error"
    return item


def _http_code(value):
    """Some trace exporters use a string code or a status line like '403 Forbidden'."""
    if type(value) is int or (type(value) is float and value.is_integer()):
        return value if 100 <= value <= 999 else None
    if isinstance(value, str):
        parts = value.split(None, 2)
        if parts and (parts[0].upper() == "HTTP" or parts[0].upper().startswith("HTTP/")):
            parts = parts[1:]
        if parts and len(parts[0]) == 3 and parts[0].isdecimal():
            return int(parts[0])
    return None


def _word(value):
    """A status in one spelling: 'Not found', 'NOT-FOUND' and 'notFound' are the same."""
    words = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", str(value).strip().rstrip(":.!"))
    return re.sub(r"[\s-]+", "_", words.casefold())


_WENT_WELL = re.compile(r"(?:(?:the|your|request|operation|transaction|payment|call|order|was|is|has|been|"
                        r"completed|processed|finished|executed|approved)_)*success(?:ful|fully)?"
                        r"|(?:http(?:/[\d.]+)?_)?200(?:\.0)?(?:_ok)?")


def _error(value):
    """Does this error field hold an error? Not when it is null, 0, empty, "none" or "OK"."""
    if isinstance(value, (dict, list)):
        return any(_error(v) for v in (value.values() if isinstance(value, dict) else value))
    word = _word(value)
    return (value is not None and value != 0 and word not in NO_ERROR and bool(word.strip("0"))
            and not _WENT_WELL.fullmatch(word))


def _recorded_error(obj):
    return (any(_error(obj[k]) for k in ERROR_FIELDS if k in obj)
            or any(obj.get(k) is True for k in ("failed", "is_error", "isError"))
            or any(obj.get(k) is False for k in ("ok", "success"))
            or any((_http_code(obj[k]) or 0) >= 400 for k in (*HTTP_CODES, "status") if k in obj))


def _says_failed(word, business=False):
    """'payment_failed' too, but not 'never_failed' or a sentence."""
    return word in FAILED or (not business and word in INVOCATION_FAILURES) or _ends_in(word, "failed")


def _ends_in(word, ends):
    return bool(word.count("_") <= 2 and re.search(rf"_(?:{ends})$", word)
                and not re.search(r"(?:^|_)(?:not|never|no|none|nothing|0)_", word))


def invocation_failed(span):
    """A failed invocation is not the same thing as a business refusal."""
    from .otel_voice import _bridge_outcome

    span = _bridge_outcome(span)
    receipts = [v for v in payload_copies(span, "result") if isinstance(v, dict)]
    for obj in (span, span.get("attributes")):
        if isinstance(obj, dict) and failed(obj, business=bool(receipts)):
            return True
    return any(failed({"result": value}) for value in receipts)


def receipt_state(row, expected):
    """What a receipt says beside the fields a tool_result rule asks for.

    "failed": the call reports an error. "unsure": it reports an outcome, such as cancelled
    or pending, that the rule did not ask about. "unknown": there is no result. Else "seen".
    The rows of a list, such as a customer's orders, are data; only an error in them counts."""
    from .assert_ import _json_equal

    unsure = row.get("hotato.result.unsure") is True
    levels = [(row, {"result": expected}, False, 0)]
    while levels:
        obj, expected, listed, depth = levels.pop()
        if depth > 32:
            return "unknown"
        if isinstance(obj, list):
            wanted = expected if isinstance(expected, list) else []
            levels += [(v, wanted[i] if i < len(wanted) else None, True, depth + 1)
                       for i, v in enumerate(obj) if isinstance(v, (dict, list))]
            continue
        expected = expected if isinstance(expected, dict) else {}
        levels += [(obj[k], expected.get(k), listed, depth + 1)
                   for k in ENVELOPES if isinstance(obj.get(k), (dict, list))]
        # A field that the rule asks for, with the value it asks for, is the right answer.
        rest = {k: v for k, v in obj.items()
                if k not in expected or isinstance(v, (dict, list)) or not _json_equal(expected[k], v)}
        if _recorded_error(obj) or _word(rest.get("type", "")) == "error":
            return "failed"
        if listed:
            continue
        words = [_word(rest[k]) for k in ("status", "state") if isinstance(rest.get(k), str)]
        answer = _word(rest["result"]) if isinstance(rest.get("result"), str) else ""
        if (any(_says_failed(w, business=True) for w in words)
                or answer in ("error", "fail", "failed", "failure")):
            return "failed"
        asked = {_word(k) for k, v in expected.items() if v is True}    # "cancelled": true
        if (obj.get("success") is not True and obj.get("ok") is not True) and (
                any(w not in asked and (w in OUTCOME_FLAGS or _ends_in(w, OUTCOME_SUFFIXES))
                    for w in (*words, answer))
                or any(rest.get(k) is True for k in OUTCOME_FLAGS)
                or rest.get("reversal") or rest.get("result") is False
                # 0 and "false" stand for no in some systems and for a count or a name in others.
                or any(k in rest and (rest[k] == 0 or _word(rest[k]) == "false")
                       for k in ("approved", "ok", "success"))
                or rest.get("reversed") == 1 or _word(rest.get("reversed", "")) == "true"
                or any(_http_code(rest.get(k)) == 202 for k in (*HTTP_CODES, "status"))):
            unsure = True
    if "result" in row and row["result"] is None:
        return "unknown"
    return "unsure" if unsure else "seen"


def failed(row, *, business=False):
    """Does the call itself report a failure? With business=True a declined card does not count."""
    levels = [(row, 0)]
    # Inspect result envelopes only. Arguments can contain ordinary business data.
    while levels:
        obj, depth = levels.pop()
        if depth > 32:
            return False
        if isinstance(obj, list):
            levels += [(item, depth + 1) for item in obj if isinstance(item, (dict, list))]
            continue
        levels += [(obj[k], depth + 1) for k in ENVELOPES if isinstance(obj.get(k), (dict, list))]
        # A business outcome (e.g. cancellation) is not a cancelled invocation.
        if depth == 0 and (
                any(_says_failed(_word(obj.get(k, "")), business) for k in ("status", "state"))
                or not business and (any(obj.get(k) is True for k in REFUSALS) or obj.get("approved") is False
                                     or obj.get("reversed") is True or obj.get("reversal"))):
            return True
        if _recorded_error(obj) or str(obj.get("type", "")).strip().casefold() == "error":
            return True
    return False
