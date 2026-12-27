"""Check *owned* catalog and guidance schemas without a runtime dependency.

Only the schema is trusted. Never evaluate an incoming output_schema or a
native elicitation schema here. forms owns both admissibility and answers for
external forms and deliberately supports a much smaller, scalar-only language.
"""

import re

from .security import BridgeError


_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool,
          "number": (int, float), "null": type(None)}
_KEYWORDS = frozenset((
    "type", "properties", "required", "additionalProperties", "minProperties", "maxProperties",
    "items", "enum", "default", "description", "title", "minimum", "maximum", "minLength",
    "maxLength", "minItems", "maxItems", "uniqueItems", "pattern", "anyOf", "oneOf", "allOf",
    "const", "not", "if", "then", "else", "propertyNames",
))


def _matches(value, schema):
    try:
        validate(value, schema)
    except BridgeError:
        return False
    return True


def _typed(value, kind):
    if kind in ("integer", "number") and isinstance(value, bool):
        return False
    return kind in _TYPES and isinstance(value, _TYPES[kind])


def _expand(node, root):
    """Resolve only locally emitted definitions and direct scalar parameters."""
    if isinstance(node, dict):
        if "$ref" in node:
            ref = node["$ref"]
            path, _, key = ref.rpartition("/") if isinstance(ref, str) else ("", "", "")
            group = {"#/$defs": "$defs", "#/properties": "properties"}.get(path)
            target = root.get(group, {}).get(key) if group else None
            if (not isinstance(target, dict) or "$ref" in target or node.keys() - {"$ref", "description"}
                    or group == "properties" and target.get("type") not in ("string", "integer")):
                raise BridgeError("Unsupported schema reference", code="invalid_arguments")
            return {**target, "description": node["description"]} if "description" in node else target
        return {k: _expand(v, root) for k, v in node.items() if k != "$defs"}
    if isinstance(node, list):
        return [_expand(v, root) for v in node]
    return node


def validate(value, schema, path="arguments"):
    """Validate a JSON value against the subset emitted by this package."""
    if isinstance(schema, dict) and ("$defs" in schema or any(
            isinstance(field, dict) and "$ref" in field for field in schema.get("properties", {}).values())):
        schema = _expand(schema, schema)
    if schema is True:
        return
    if schema is False:
        raise BridgeError(f"{path}: field does not apply", code="invalid_arguments")
    if not isinstance(schema, dict) or schema.keys() - _KEYWORDS:
        raise BridgeError(f"{path}: unsupported schema", code="invalid_arguments")
    if "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_typed(value, kind) for kind in kinds):
            raise BridgeError(f"{path}: expected {' or '.join(kinds)}", code="invalid_arguments")
    if "const" in schema and (value != schema["const"] or type(value) is not type(schema["const"])):
        raise BridgeError(f"{path}: unexpected constant", code="invalid_arguments")
    if "enum" in schema and not any(type(value) is type(option) and value == option for option in schema["enum"]):
        raise BridgeError(f"{path}: value not in allowed choices", code="invalid_arguments")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for field in schema.get("required", ()):
            if field not in value:
                raise BridgeError(f"{path}: missing required field {field}", code="invalid_arguments")
        if len(value) < schema.get("minProperties", 0) or len(value) > schema.get("maxProperties", len(value)):
            raise BridgeError(f"{path}: wrong number of fields", code="invalid_arguments")
        for key, child in value.items():
            if "propertyNames" in schema:
                validate(key, schema["propertyNames"], path)
            rule = properties.get(key, schema.get("additionalProperties", True))
            if rule is False:
                # Arbitrary caller keys (including cursor map keys) can contain
                # private data. Only identify a field named in this schema.
                suffix = f" {key}" if key in properties else ""
                raise BridgeError(f"{path}: unknown field{suffix}", code="invalid_arguments")
            if rule is not True:
                validate(child, rule, f"{path}.{key}" if key in properties else f"{path}.*")
    if isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)):
            raise BridgeError(f"{path}: array length outside bounds", code="invalid_arguments")
        if "items" in schema:
            for child in value:
                validate(child, schema["items"], path + "[]")
        # Only bounded arrays of string IDs use this keyword.
        if schema.get("uniqueItems") and len(value) != len(set(value)):
            raise BridgeError(f"{path}: use distinct IDs", code="invalid_arguments")
    if isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", len(value)):
            raise BridgeError(f"{path}: string length outside bounds", code="invalid_arguments")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            raise BridgeError(f"{path}: invalid format", code="invalid_arguments")
    if type(value) in (int, float):
        if not schema.get("minimum", value) <= value <= schema.get("maximum", value):
            raise BridgeError(f"{path}: number outside bounds", code="invalid_arguments")
    if "anyOf" in schema and not any(_matches(value, candidate) for candidate in schema["anyOf"]):
        raise BridgeError(f"{path}: no supported anyOf shape", code="invalid_arguments")
    if "oneOf" in schema and sum(_matches(value, candidate) for candidate in schema["oneOf"]) != 1:
        raise BridgeError(f"{path}: choose exactly one alternative", code="invalid_arguments")
    if "not" in schema and _matches(value, schema["not"]):
        raise BridgeError(f"{path}: incompatible fields", code="invalid_arguments")
    for rule in schema.get("allOf", ()):
        validate(value, rule, path)
    if "if" in schema:
        branch = "then" if _matches(value, schema["if"]) else "else"
        if branch in schema:
            validate(value, schema[branch], path)
