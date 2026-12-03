"""Run the Termux backend over the hosting app's private pipes."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import struct
import sys
from collections.abc import Iterator
from typing import Any


MAX_FRAME = 16 * 1024 * 1024


def _read_frame() -> dict[str, Any] | None:
    source = sys.stdin.buffer
    header = source.read(4)
    if not header:
        return None
    if len(header) != 4:
        raise EOFError("incomplete command header")
    (size,) = struct.unpack(">I", header)
    if not 0 < size <= MAX_FRAME:
        raise ValueError("invalid command length")
    payload = source.read(size)
    if len(payload) != size:
        raise EOFError("incomplete command payload")
    message = json.loads(payload)
    if not isinstance(message, dict):
        raise ValueError("command must be an object")
    return message


def _write_frame(message: dict[str, Any]) -> None:
    payload = json.dumps(message, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_FRAME:
        raise ValueError("backend event exceeds the pipe frame limit")
    sys.stdout.buffer.write(struct.pack(">I", len(payload)))
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()


async def _run() -> None:
    try:
        from .termux_backend import TermuxBackend, TurnSubmissionError

        backend = TermuxBackend()
    except ModuleNotFoundError as error:
        _write_frame({"fatal": f"聊天后端缺少 Python 模块：{error.name}"})
        return
    except Exception as error:
        _write_frame({"fatal": str(error)})
        return

    output_lock = asyncio.Lock()

    async def send(message: dict[str, Any]) -> None:
        async with output_lock:
            await asyncio.to_thread(_write_frame, message)

    async def send_rows(request_id: str, rows: Iterator[dict[str, Any]]) -> None:
        batch = []
        size = 0
        for row in rows:
            row_size = len(json.dumps(row, ensure_ascii=True, separators=(",", ":")))
            if batch and (len(batch) == 64 or size + row_size > 256 * 1024):
                await send({"reply_to": request_id, "rows": batch})
                batch = []
                size = 0
            batch.append(row)
            size += row_size
        if batch:
            await send({"reply_to": request_id, "rows": batch})

    async def forward_events() -> None:
        try:
            while True:
                await send(await backend.events.get())
        except (EOFError, OSError):
            return
        except ValueError as error:
            await send({"fatal": str(error)})

    await send({"ready": True})
    events = asyncio.create_task(forward_events())
    try:
        while (command := await asyncio.to_thread(_read_frame)) is not None:
            request_id = command["id"]
            thread_id = command.get("thread_id")
            try:
                match command["operation"]:
                    case "submit_turn":
                        receipt = backend.submit_turn(
                            thread_id=thread_id, turn_id=command["turn_id"], text=command["text"],
                            connection_id=command["connection_id"], model_id=command["model_id"],
                            protocol=command["protocol"],
                            api_key=command.get("api_key"),
                            base_url=command.get("base_url"),
                            headers=command.get("headers"),
                            reasoning_level=command.get("reasoning_level"),
                            display=command.get("message"), title=command.get("title", ""),
                            chat_reasoning_level=command.get("chat_reasoning_level"),
                            workspace_id=command.get("workspace_id"),
                            input_modalities=command.get("input_modalities"),
                            context_window_tokens=command.get("context_window_tokens"),
                            max_input_tokens=command.get("max_input_tokens"),
                            max_output_tokens=command.get("max_output_tokens"),
                            auto_compact_token_limit=command.get("auto_compact_token_limit"),
                            model_capabilities=command.get("model_capabilities"),
                        )
                        await send({"reply_to": request_id, "rows": [receipt]})
                    case "turn_status":
                        state = backend.turn_status(thread_id=thread_id, turn_id=command["turn_id"])
                        await send({"reply_to": request_id, "rows": [state]})
                    case "cancel_turn":
                        backend.cancel_turn(thread_id=thread_id, turn_id=command["turn_id"])
                    case "resolve_tool_approval":
                        backend.resolve_tool_approval(
                            thread_id=thread_id, turn_id=command["turn_id"],
                            approval_id=command["approval_id"], approved=command["approved"],
                        )
                    case "queue_turn_input":
                        queued = await backend.queue_turn_input(
                            thread_id=thread_id, turn_id=command["turn_id"], text=command["text"],
                            display=command.get("message"),
                        )
                        await send({"reply_to": request_id, "rows": [{"queued": queued}]})
                    case "list_conversations":
                        await send_rows(request_id, backend.list_conversations())
                    case "list_workspaces":
                        await send_rows(request_id, backend.list_workspaces())
                    case "save_workspace":
                        backend.save_workspace(command["workspace_id"], command["name"])
                    case "delete_workspace":
                        backend.delete_workspace(command["workspace_id"])
                    case "move_conversation":
                        backend.move_conversation(thread_id, command.get("workspace_id"))
                    case "read_conversation":
                        await send_rows(request_id, backend.read_conversation(thread_id))
                    case "find_messages":
                        await send_rows(request_id, backend.find_messages(command.get("query")))
                    case "save_message":
                        backend.save_message(
                            thread_id, command["message"], command["text"], command.get("title", ""),
                            command.get("workspace_id"),
                        )
                    case "update_conversation":
                        backend.update_conversation(thread_id, command["title"], command["pinned"], command.get("reasoning_level"))
                    case "set_favorite":
                        backend.set_favorite(thread_id, command["message_id"], command["favorite"])
                    case "delete_message":
                        backend.delete_message(thread_id, command["message_id"])
                    case "delete_conversation":
                        await backend.delete_conversation(thread_id)
                    case "fork_conversation":
                        backend.fork_conversation(thread_id, command["fork_id"], command["message_id"])
                    case _:
                        raise ValueError("unknown backend operation")
            except TurnSubmissionError as error:
                await send({"reply_to": request_id, "error": str(error), "code": error.code})
            except (TypeError, ValueError, KeyError) as error:
                await send({"reply_to": request_id, "error": str(error)})
            except sqlite3.Error as error:
                await send({"reply_to": request_id, "error": f"对话数据库错误：{error}"})
            else:
                await send({"reply_to": request_id})
    finally:
        await backend.close()
        await events


if __name__ == "__main__":
    asyncio.run(_run())
