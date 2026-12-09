"""Encode typed model history as SQLite row payloads."""

from dataclasses import asdict
from pathlib import Path
from typing import Any, assert_never

from .exec_process import CapturedStream
from .file_tools import ImageToolResult
from .model_adapters._common import NativeItem
from .model_client import (
    AssistantMessage, AssistantPhase, ConversationItem, ModelContinuation,
    ModelResponseEnd, ResponseStatus, SamplingUsage, ToolCallFailure, ToolFailureKind,
    ToolOutput, TurnInterrupted, UserMessage,
)
from .process_manager import ExecCommandToolOutput, ShellBatchOutput, ShellCommandResult
from .session import ModelSelection
from .tool_name import ToolName
from .tool_types import (
    CustomToolPayload, FunctionToolPayload, PatchOperationPayload, ShellBatchPayload, ToolCall, ToolSearchPayload,
)


_PAYLOAD_TYPES = {
    "function": FunctionToolPayload,
    "custom": CustomToolPayload,
    "patch_operation": PatchOperationPayload,
    "shell_batch": ShellBatchPayload,
    "search": ToolSearchPayload,
}
_PAYLOAD_NAMES = {cls: name for name, cls in _PAYLOAD_TYPES.items()}


def _encode_state(state: object) -> object:
    if isinstance(state, NativeItem):
        return ["native", asdict(state)]
    return ["json", state] if state is not None else None


def _decode_state(state: Any) -> object:
    if state is None:
        return None
    kind, data = state
    if kind == "native":
        return NativeItem(data["protocol"], ModelSelection(**data["model"]), data["value"], data.get("origin"))
    return data


def _encode_result(result: object) -> list:
    if isinstance(result, ImageToolResult):
        return ["image", asdict(result)]
    if isinstance(result, ToolCallFailure):
        return ["failure", {"message": result.message, "kind": result.kind.value}]
    if isinstance(result, ExecCommandToolOutput):
        return ["exec", {**asdict(result), "tool_cwd": str(result.tool_cwd)}]
    if isinstance(result, ShellBatchOutput):
        return ["shell_batch", asdict(result)]
    return ["json", result]


def _decode_result(result: list) -> object:
    kind, data = result
    if kind == "image":
        return ImageToolResult(**data)
    if kind == "failure":
        return ToolCallFailure(data["message"], ToolFailureKind(data["kind"]))
    if kind == "exec":
        return ExecCommandToolOutput(**{
            **data, "raw_output": CapturedStream(**data["raw_output"]),
            "stderr": CapturedStream(**data["stderr"]) if data.get("stderr") is not None else None,
            "tool_cwd": Path(data["tool_cwd"]),
        })
    if kind == "shell_batch":
        return ShellBatchOutput(
            tuple(ShellCommandResult(**item) for item in data["commands"]),
            not_started=data.get("not_started", 0), error=data.get("error"),
        )
    return data


def encode_item(item: ConversationItem) -> tuple[str, dict[str, Any]]:
    match item:
        case UserMessage(text=text, image_paths=paths):
            return "user", {"text": text, "image_paths": paths} if paths else {"text": text}
        case AssistantMessage():
            return "assistant", {
                "text": item.text, "phase": item.phase.value, "message_id": item.message_id,
                "continuation_state": _encode_state(item.continuation_state),
            }
        case ModelContinuation(state=state):
            return "continuation", {"state": _encode_state(state)}
        case ModelResponseEnd():
            return "response_end", {
                "model_selection": asdict(item.model_selection), "status": item.status.value,
                "end_turn": item.end_turn, "usage": asdict(item.usage) if item.usage else None,
                "continuation_state": _encode_state(item.continuation_state),
                "first_text_ns": item.first_text_ns, "output_window_ns": item.output_window_ns,
                "timed_output_tokens": item.timed_output_tokens,
                "has_text": item.has_text,
            }
        case ToolCall() | ToolOutput():
            fields = {
                "tool_name": asdict(item.tool_name), "call_id": item.call_id,
                "delivery_id": item.delivery_id,
            }
            if isinstance(item, ToolOutput):
                return "tool_output", {**fields, "result": _encode_result(item.result)}
            return "tool_call", {
                **fields, "payload": [_PAYLOAD_NAMES[type(item.payload)], asdict(item.payload)],
                "plaintext_arguments": item.plaintext_arguments, "native_call": _encode_state(item.native_call),
                "continuation_state": _encode_state(item.continuation_state),
            }
        case TurnInterrupted(message=message):
            return "interrupted", {"message": message}
    assert_never(item)


def decode_item(kind: str, data: dict[str, Any]) -> ConversationItem:
    match kind:
        case "user":
            return UserMessage(**{**data, "image_paths": tuple(data.get("image_paths", ()))})
        case "assistant":
            return AssistantMessage(**{
                **data, "phase": AssistantPhase(data["phase"]),
                "continuation_state": _decode_state(data["continuation_state"]),
            })
        case "continuation":
            return ModelContinuation(_decode_state(data["state"]))
        case "response_end":
            return ModelResponseEnd(**{
                **data, "model_selection": ModelSelection(**data["model_selection"]),
                "status": ResponseStatus(data["status"]),
                "usage": SamplingUsage(**data["usage"]) if data.get("usage") is not None else None,
                "continuation_state": _decode_state(data["continuation_state"]),
            })
        case "tool_call" | "tool_output":
            fields = {**data, "tool_name": ToolName(**data["tool_name"])}
            if kind == "tool_output":
                return ToolOutput(**{**fields, "result": _decode_result(data["result"])})
            payload_kind, payload = data["payload"]
            return ToolCall(**{
                **fields, "payload": _PAYLOAD_TYPES[payload_kind](**payload),
                "native_call": _decode_state(data["native_call"]),
                "continuation_state": _decode_state(data["continuation_state"]),
            })
        case "interrupted":
            return TurnInterrupted(**data)
    raise ValueError(f"unknown stored conversation item type: {kind}")
