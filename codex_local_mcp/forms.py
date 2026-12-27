"""One non-credential form policy for native requests and every review route.

The generic tool validator accepts nested schemas and open objects. Human input
is narrower. Check every field (including unused optionals) before exposing it,
then validate only the declared scalar answers. No errors quote supplied values.
"""

import math
import re
import unicodedata
from urllib.parse import unquote

from .contract import NATIVE_FORM_REQUESTS
from .results import encoded_size, json_text
from .security import BridgeError, redact

KINDS = tuple(NATIVE_FORM_REQUESTS.values())
NATIVE = "Use native Codex or the provider's authentication or payment flow"
SENSITIVE = f"Secret answers are not accepted by the bridge. {NATIVE}"
UNSUPPORTED = f"This form is unsupported by the bridge. {NATIVE}"
CHANGED = f"The native form changed. {NATIVE}"
MAX_BYTES = 256 * 1024
MAX_FIELDS = 128
MAX_CHOICES = 256
_SCOPE = {"threadId", "turnId", "itemId", "isBlocking"}
_LABELS = {"title", "description"}
_GENERAL = _LABELS | {"type", "default"}
_STRINGS = _GENERAL | {"minLength", "maxLength", "format", "enum"}
_NUMBERS = _GENERAL | {"minimum", "maximum"}
_FORMATS = ("date", "date-time", "email", "uri")

# Fold case, width, punctuation and word separators identically for field names,
# instructions, titles and descriptions. Token usage is a common non-secret input.
_CREDENTIAL = re.compile(
    r"password|passwd|passphrase|passcode|passkey|secret|credential|apikey|accesskey|privatekey|signingkey|"
    r"sessionkey|authkey|accountkey|sshkey|authorization|bearer|cookie|sessionid|recoveryphrase|"
    r"seedphrase|recoverycode|onetimecode|authcode|securitycode|verificationcode|mfacode|2facode|"
    r"accesstoken|refreshtoken|authtoken|sessiontoken|apitoken|"
    r"(?:bank|login|account|card|security)(?:pin|pwd|otp|cvv|cvc)|pincode|totp|"
    r"payment|creditcard|debitcard|cardnumber|cardholder|cardexpiry|bankaccount|routingnumber|"
    r"socialsecurity|密码|密碼|密钥|金鑰|私钥|令牌|验证码|银行卡|信用卡"
)
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SHORT = re.compile(r"\b(?:pwd|otp|pin|cvv2?|cvc2?|iban|ssn)\b", re.I)
_USAGE = re.compile(r"tokens?(?:budget|count|limit|usage|cost|length|remaining)|(?:max(?:imum)?|total|numberof|countof|howmany)tokens?")
_CREDENTIAL_URL = re.compile(r"://[^/\s@]+@")
_QUERY = re.compile(r"[?&#;](?:auth|code|key|sig|signature|jwt|x-amz-signature)=", re.I)
_SEGMENT = re.compile(r"[^:=?&#;,{}\n]+")


def _credential_name(text):
    compact = re.sub(r"[\W_]+", "", text.casefold())
    return (_CREDENTIAL.search(compact) or _SHORT.search(_CAMEL.sub(" ", text).replace("_", " "))
            or "token" in _USAGE.sub("", compact))


def _sensitive(value, *, answer=False):
    text = unicodedata.normalize("NFKC", unquote(value))
    if redact(text) != text or _CREDENTIAL_URL.search(text) or _QUERY.search(text):
        return True
    if not answer:
        return _credential_name(text)
    # Free text can discuss credentials. Refuse recognizable assignments,
    # including URL parameters, without putting their values into an error.
    if "=" in text or ":" in text:
        return any(part.end() < len(text) and text[part.end()] in ":=" and _credential_name(part.group())
                   for part in _SEGMENT.finditer(text))
    return False


def _bounded(value):
    try:
        return encoded_size(value) <= MAX_BYTES
    except (ValueError, TypeError, RecursionError):
        return False


def _number(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


def _matches(value, field):
    kind = field["type"]
    if kind == "boolean":
        return type(value) is bool
    if kind in ("number", "integer"):
        return (_number(value) and (kind == "number" or type(value) is int)
                and field.get("minimum", value) <= value <= field.get("maximum", value))
    return (kind == "string" and isinstance(value, str)
            and field.get("minLength", 0) <= len(value) <= field.get("maxLength", MAX_BYTES)
            and ("enum" not in field or value in field["enum"]))


def _labels(value):
    return all(isinstance(value[key], str) for key in _LABELS & value.keys())


def _field(field):
    if not isinstance(field, dict) or not _labels(field):
        return False
    kind = field.get("type")
    if kind == "string":
        low, high = field.get("minLength", 0), field.get("maxLength", MAX_BYTES)
        if (field.keys() - _STRINGS or type(low) is not int or type(high) is not int or not 0 <= low <= high
                or "format" in field and field["format"] not in _FORMATS):
            return False
        if "enum" in field:
            choices = field["enum"]
            if (not isinstance(choices, list) or not 1 <= len(choices) <= MAX_CHOICES
                    or not all(_matches(choice, field) for choice in choices) or len(set(choices)) != len(choices)):
                return False
    elif kind in ("integer", "number"):
        if (field.keys() - _NUMBERS or any(not _number(field[key]) for key in ("minimum", "maximum") if key in field)
                or field.get("minimum", -math.inf) > field.get("maximum", math.inf)):
            return False
    elif kind != "boolean" or field.keys() - _GENERAL:
        return False
    return "default" not in field or _matches(field["default"], field)


def _schema(schema):
    if (not isinstance(schema, dict) or schema.get("type") != "object" or not _labels(schema)
            or schema.keys() - _LABELS - {"type", "properties", "additionalProperties", "required", "$schema"}
            or schema.get("additionalProperties", False) is not False
            or "$schema" in schema and schema["$schema"] != "https://json-schema.org/draft/2020-12/schema"):
        return False
    fields, required = schema.get("properties"), schema.get("required", [])
    return (isinstance(fields, dict) and 1 <= len(fields) <= MAX_FIELDS
            and all(isinstance(key, str) and key.strip() and _field(field) for key, field in fields.items())
            and isinstance(required, list) and all(isinstance(key, str) and key in fields for key in required)
            and len(required) == len(set(required)))


def _questions(questions):
    if not isinstance(questions, list) or not 1 <= len(questions) <= MAX_FIELDS:
        return False
    seen = set()
    for question in questions:
        if (not isinstance(question, dict) or question.keys() - {"id", "header", "question", "options", "isSecret", "isOther"}
                or any(not isinstance(question.get(k), str) or not question[k].strip() for k in ("id", "question"))
                or not isinstance(question.get("header", ""), str) or question["id"] in seen
                or type(question.get("isOther", False)) is not bool or question.get("isSecret", False) is not False):
            return False
        seen.add(question["id"])
        choices = question.get("options")
        if choices is not None and (not isinstance(choices, list) or len(choices) > MAX_CHOICES or any(
                not isinstance(choice, dict) or choice.keys() - {"label", "description"}
                or not isinstance(choice.get("label"), str) or not choice["label"].strip()
                or not isinstance(choice.get("description", ""), str) for choice in choices)):
            return False
    return True


def _marked(value):
    if isinstance(value, str):
        return _sensitive(value)
    if isinstance(value, list):
        return any(_marked(item) for item in value)
    if isinstance(value, dict):
        return any(_sensitive(key) or _marked(item) for key, item in value.items())
    return False


def _valid_scope(key, value):
    if key == "isBlocking":
        return type(value) is bool
    if key == "turnId" and value is None:
        return True
    return isinstance(value, str) and value.strip() and _bounded(value) and not _sensitive(value, answer=True)


def _classify(kind, params):
    if not isinstance(params, dict) or not _bounded(params):
        return UNSUPPORTED
    if any(not _valid_scope(key, params[key]) for key in _SCOPE & params.keys()):
        return UNSUPPORTED
    if kind == "user_input":
        questions = params.get("questions")
        if isinstance(questions, list) and any(isinstance(q, dict) and q.get("isSecret") is True for q in questions):
            return SENSITIVE
        # A native auto-resolution hint never extends bridge review authority.
        delay = params.get("autoResolutionMs")
        if (params.keys() - _SCOPE - {"questions", "autoResolutionMs"} or not _questions(questions)
                or delay is not None and (type(delay) is not int or not 0 <= delay < 2**64)):
            return UNSUPPORTED
        # isSecret is a protocol marker. Inspect labels and options, not its name.
        if any(_marked({k: v for k, v in q.items() if k != "isSecret"}) for q in questions):
            return SENSITIVE
    else:
        if (params.keys() - _SCOPE - {"mode", "requestedSchema", "serverName", "message", "_meta", "environmentId"}
                or params.get("environmentId") not in (None, "local")
                or params.get("mode") not in ("form", "openai/form") or params.get("_meta") not in (None, {})
                or not isinstance(params.get("message", ""), str) or not isinstance(params.get("serverName", ""), str)
                or not _schema(params.get("requestedSchema"))):
            return UNSUPPORTED
        if _marked(params["requestedSchema"]) or _sensitive(params.get("message", "")) or _sensitive(params.get("serverName", "")):
            return SENSITIVE
    return None


def limitation(request, live=None):
    """Neither a sanitized stored request nor a changed callback can confer authority."""
    kind = request.get("kind")
    if kind not in KINDS:
        return None
    if request.get("review_warning") in (SENSITIVE, UNSUPPORTED, CHANGED):
        return request["review_warning"]
    recorded = request.get("params")
    if reason := _classify(kind, recorded):
        return reason
    if live is not None:
        # Equality alone conflates true with 1 and false with 0 in Python.
        if reason := _classify(kind, live):
            return reason
        if live != recorded:
            return CHANGED
    return None


def public(request, live=None):
    reason = limitation(request, live)
    if not reason:
        return request
    params = request.get("params")
    scope = {k: v for k, v in params.items() if k in _SCOPE and _valid_scope(k, v)} if isinstance(params, dict) else {}
    return {**request, "params": scope, "review_warning": reason, "content_redacted": True,
            **({"preview": json_text(scope)[:512]} if "preview" in request else {}),
            "redaction_count": request.get("redaction_count") or 1}


def public_summary(summary):
    if summary.get("kind") in KINDS:
        # A legacy preview can lack the rest of the schema. Don't assume
        # the omitted fields would have passed review or load the full row.
        if "params" not in summary:
            if "preview" not in summary:
                return summary
            return {**summary, "preview": "", "preview_truncated": True}
        return public(summary)
    return summary


def public_receipt_object(record):
    """JSON decode hook for nested, pre-policy task and plan acknowledgements."""
    if "pending_requests" in record:
        # Touch only the freshly decoded inbox. Old snapshots can contain a
        # list, an individual request or a keyed page. Never rewrite the receipt.
        pending = [record["pending_requests"]]
        while pending:
            entry = pending.pop()
            if isinstance(entry, list):
                pending.extend(entry)
            elif isinstance(entry, dict):
                if entry.get("kind") in KINDS:
                    entry.update(public_summary(entry))
                elif "kind" not in entry:
                    pending.extend(entry.values())
    return record


def public_event(method, data):
    if method == "bridge/request" and isinstance(data, dict):
        return public(data)
    if method in NATIVE_FORM_REQUESTS:
        # Older releases could store these callbacks as raw notifications.
        return public({"kind": NATIVE_FORM_REQUESTS[method], "params": data})["params"]
    return data


def require_supported(request, live=None):
    if reason := limitation(request, live):
        raise BridgeError(reason, code="invalid_response", next_steps=[NATIVE])


def validate_content(content, schema):
    """Validate a submitted client answer against an already supported form."""
    fields = schema["properties"]
    if (not isinstance(content, dict) or not _bounded(content) or content.keys() - fields.keys()
            or set(schema.get("required", ())) - content.keys()
            or any(not _matches(value, fields[key]) or isinstance(value, str) and _sensitive(value, answer=True)
                   for key, value in content.items())):
        raise BridgeError("Invalid or sensitive form content. Check the requested fields or use native Codex",
                          code="invalid_arguments")


def validate_response(request, params, response):
    if request["kind"] == "elicitation":
        if response.keys() - {"action", "content"} or response.get("action") not in ("accept", "decline", "cancel"):
            raise BridgeError("Elicitation requires accept, decline, or cancel", code="invalid_response")
        if response["action"] != "accept":
            return {"action": response["action"], "content": None}
        require_supported(request, params)
        validate_content(response.get("content"), params["requestedSchema"])
        return {"action": "accept", "content": dict(response["content"])}

    require_supported(request, params)
    answers = response.get("answers")
    if (set(response) != {"answers"} or not isinstance(answers, dict) or not _bounded(answers)
            or set(answers) != {q["id"] for q in params["questions"]}):
        raise BridgeError("Answer every question id exactly once", code="invalid_response")
    result = {}
    for key, item in answers.items():
        if (not isinstance(item, dict) or set(item) != {"answers"} or not isinstance(item["answers"], list)
                or not 1 <= len(item["answers"]) <= MAX_CHOICES
                or any(not isinstance(s, str) or _sensitive(s, answer=True) for s in item["answers"])):
            raise BridgeError("Each question requires nonsecret text answers", code="invalid_response")
        result[key] = {"answers": list(item["answers"])}
    return {"answers": result}
