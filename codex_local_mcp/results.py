"""Versioned MCP result envelopes and response size limits."""

import json

from .security import BridgeError, exception_code

RESULT_BUDGET = 8 * 1024 * 1024
FRAME_LIMIT = 32 * 1024 * 1024
REQUEST_PAGE_BUDGET = 1024 * 1024
DETAIL_CHARS = 65536
RESULT_VERSION = 1


def result_envelope(value, **identity):
    return {**value, **identity, "result_version": RESULT_VERSION, "ok": True}


def error_envelope(error):
    if not isinstance(error, BridgeError):
        error = BridgeError(str(error), code=exception_code(error))
    return {"result_version": RESULT_VERSION, "ok": False, "error": error.as_dict()}


def json_text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def encoded_size(value):
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def catalog_bytes(value):
    """The UTF-8 representation shared by tools/list accounting and stdio."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class CatalogResult(dict):
    """Mark the sole kind of reply serialized with compact separators."""

    def __init__(self, value, budget, *, modern=False):
        super().__init__(value)
        if len(catalog_bytes(self)) > budget:
            label = "Modern MCP" if modern else "MCP"
            raise BridgeError(f"{label} tool catalog exceeds {budget} bytes", code="result_too_large")


def _text_block(value):
    return {"type": "text", "text": json.dumps(value, ensure_ascii=False)}


def tool_result(value, *, structured=True):
    result = {"content": [_text_block(value)], "isError": False}
    if structured:
        result["structuredContent"] = value
    return result


def _body_size(value):
    # The unescaped text fallback is the exact JSON of structuredContent.
    body = tool_result(value, structured=False)["content"][0]["text"]
    return len(body.encode("utf-8")) + encoded_size(body)


# The wrappers add a fixed number of bytes. Use the same null payload on
# both sides to measure the adjustment for the full frame and its newline.
_FRAME_OVERHEAD = encoded_size({"jsonrpc": "2.0", "id": 0, "result": tool_result(None)}) + 1 - _body_size(None)


def result_size(value):
    return _FRAME_OVERHEAD + _body_size(value)


_EMPTY_LIST_BYTES = result_size([])


def appended_size(value, *, first):
    """Exact increase in result_size when appending one entry to an array."""
    # Subtract the fixed envelope and brackets. Each later entry has a
    # comma and space in both structuredContent and the JSON text fallback.
    return result_size([value]) - _EMPTY_LIST_BYTES + (0 if first else 4)


def bounded_result(value, budget=RESULT_BUDGET):
    if result_size(value) <= budget:
        return value
    original = encoded_size(value)
    for maximum in (16384, 4096, 1024, 256, 64):
        omitted = []
        def shorten(item, path=""):
            if isinstance(item, str) and len(item) > maximum:
                omitted.append(path)
                return item[:maximum]
            if isinstance(item, list):
                count = max(1, maximum // 128)
                if len(item) > count:
                    omitted.append(path)
                return [shorten(v, f"{path}/{i}") for i, v in enumerate(item[:count])]
            if isinstance(item, dict):
                pairs = list(item.items())
                if len(pairs) > 200:
                    omitted.append(path)
                return {k: shorten(v, path + "/" + k) for k, v in pairs[:200]}
            return item
        result = shorten(value)
        if not isinstance(result, dict):
            result = {"data": result}
        result.update(truncated=True, truncated_fields=omitted[:100],
                      truncated_fields_more=len(omitted) > 100, original_bytes=original)
        if result_size(result) <= budget:
            return result
    raise BridgeError("Result exceeds the response budget; request a smaller page", code='result_too_large')
