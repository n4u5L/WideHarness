"""Optional request features and explicit rejection by compatible endpoints."""

import re
from enum import Enum

from ._sse import JsonObject, ModelAPIError


class ToolCapability(Enum):
    STRICT = "strict"
    VALIDATED = "validated"
    OUTPUT_SCHEMA = "output_schema"
    CUSTOM = "custom"
    NATIVE_PATCH = "apply_patch"
    NATIVE_SHELL = "shell"
    IMAGE_RESULT = "image_result"
    ORIGINAL_DETAIL = "original"


_UNSUPPORTED = re.compile(
    r"unsupported|not supported|unknown (?:field|parameter|name)|cannot find field|unrecognized|not permitted|"
    r"not allowed|unexpected (?:field|parameter)|supported values|expected (?:one of|a string)|"
    r"invalid (?:value|type|enum)|valid (?:literal|enum|value)|must be (?:a string|one of)|"
    r"extra (?:inputs|fields)|only (?:supports|the function|function tools)|"
    r"不支持|未知字段|未知参数|无法识别",
)
_UNSUPPORTED_CODES = frozenset({
    "unsupported_value", "unsupported_parameter", "unknown_parameter",
    "extra_forbidden", "value_error.extra", "union_tag_invalid", "literal_error",
})


def _referenced_item(payload: JsonObject, field: str, param: str) -> JsonObject:
    values = payload.get(field)
    match = re.search(rf"\b{field}(?:\[(\d+)\]|\.(\d+))", param)
    if isinstance(values, list) and match is not None:
        index = int(match[1] or match[2])
        if index < len(values) and isinstance(values[index], dict):
            return values[index]
    return {}


def rejected_capability(
    error: ModelAPIError, payload: JsonObject, used: set[ToolCapability],
) -> ToolCapability | None:
    """Recognize optional request features rejected before the response stream started."""
    if error.status not in (400, 422):
        return None
    issues = ((error.code or "", error.param or "", str(error)), *error.validation_issues)
    for code, param, message in issues:
        message = message.lower()
        if code in _UNSUPPORTED_CODES or _UNSUPPORTED.search(message) is not None:
            if (feature := _identify(payload, used, param.lower(), message)) is not None:
                return feature
    return None


def _identify(payload: JsonObject, used: set[ToolCapability], param: str, message: str) -> ToolCapability | None:
    location = f"{param} {message}"
    for feature, terms in (
        (ToolCapability.OUTPUT_SCHEMA, r"output_schema|outputschema|response_json_schema|responsejsonschema"),
        (ToolCapability.VALIDATED, r"\bvalidated\b|functioncallingconfig|function_calling_config|toolconfig|tool_config"),
        (ToolCapability.STRICT, r"\bstrict\b"),
        (ToolCapability.ORIGINAL_DETAIL, r"\boriginal\b"),
    ):
        if feature in used and re.search(terms, location):
            return feature

    tool = _referenced_item(payload, "tools", location)
    item = _referenced_item(payload, "input", location)
    for feature, types in (
        (ToolCapability.NATIVE_PATCH, ("apply_patch", "apply_patch_call", "apply_patch_call_output")),
        (ToolCapability.NATIVE_SHELL, ("shell", "shell_call", "shell_call_output")),
        (ToolCapability.CUSTOM, ("custom", "custom_tool_call", "custom_tool_call_output")),
    ):
        # The rejected discriminant may be in the message or in tools[n].type/input[n].type.
        if feature in used and (
            tool.get("type") in types or item.get("type") in types
            or any(re.search(rf"\b{kind}\b", message) for kind in types)
        ):
            return feature
    if ToolCapability.IMAGE_RESULT in used and (
        (item.get("type") in ("function_call_output", "custom_tool_call_output") and isinstance(item.get("output"), list))
        or ("function_call_output" in message and ("array" in message or "input_image" in message))
        or re.search(r"function_?response.*\bparts\b|\bparts\b.*function_?response", location) is not None
    ):
        return ToolCapability.IMAGE_RESULT
    return None
