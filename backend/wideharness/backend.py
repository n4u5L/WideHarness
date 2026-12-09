"""Own model connections, conversations and executor bindings on one event loop."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import sqlite3
import traceback
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from threading import current_thread
from typing import Any, BinaryIO
from uuid import uuid4

import httpx

from .action_admission import ActionReview
from .compaction import ContextBudgetError, ImageInputError
from .environment_selection import Environment, EnvironmentConfig, TurnEnvironmentRequest, TurnEnvironmentSelection
from .file_tools import ImageToolResult
from .message_stats import MessageStats
from .model_adapters import ModelAPIError, ModelProtocol, create_model_client
from .model_adapters._common import DefaultModelHttpClient, ModelAdapter, call_arguments, result_data
from .model_client import (
    AssistantMessage, AssistantTextDelta, AssistantTextUpdate, ConversationItem, ModelResponseEnd,
    ResponseStatus, RetryableSamplingError, ToolOutput, UserMessage,
)
from .model_info import InputModality, ModelInfo, ReasoningEffortPreset, ReasoningLevel, ResponsesPatchMode
from .session import ModelSelection, Session
from .thread_manager import ThreadManager
from .thread_store import ThreadStore
from .tool_policy import ToolPolicy
from .sampling import SamplingProtocolError
from .tool_execution import ToolDispatchError
from .tool_types import ToolCall, ToolEffectUnknown
from .turn import NoTurnResult, UnfinishedToolActions, run_turn
from .turn_context import TurnContext

_LOG = logging.getLogger(__name__)


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _diagnostic_trace(error: BaseException) -> str:
    """Keep frame locations and cause types without exception text, source or locals."""
    chain: list[str] = []
    seen_ids: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen_ids:
        seen_ids.add(id(current))
        frames = [
            f"  {Path(frame.f_code.co_filename).name}:{line} in {frame.f_code.co_name}"
            for frame, line in traceback.walk_tb(current.__traceback__)
        ]
        chain.append("\n".join((type(current).__qualname__, *frames)))
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return "\nCaused by: ".join(chain)


class _EventReader:
    """Read the backend's events on the owner loop."""

    def __init__(self, require_owner: Callable[[], None], sink: Callable[[dict[str, Any]], None] | None) -> None:
        self._require_owner = require_owner
        self._sink = sink
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._finished = False

    async def get(self) -> dict[str, Any]:
        self._require_owner()
        return self._read(await self._queue.get())

    def get_nowait(self) -> dict[str, Any]:
        self._require_owner()
        return self._read(self._queue.get_nowait())

    def qsize(self) -> int:
        self._require_owner()
        return self._queue.qsize() - int(self._finished)

    def empty(self) -> bool:
        return self.qsize() == 0

    def _read(self, item: dict[str, Any] | None) -> dict[str, Any]:
        if item is None:
            self._queue.put_nowait(None)
            raise EOFError("backend event stream is closed")
        return item

    def _publish(self, item: dict[str, Any]) -> None:
        if self._sink is None:
            self._queue.put_nowait(item)
        else:
            try:
                self._sink(item)
            except Exception:
                _LOG.exception("Backend event sink failed")

    def _finish(self) -> None:
        self._finished = True
        self._queue.put_nowait(None)


@dataclass(slots=True, kw_only=True)
class _RunningTurn:
    turn_id: str
    selection: ModelSelection
    admitted: asyncio.Future[bool]
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] = field(init=False)
    cleanup: asyncio.Task[None] | None = None
    accepts_images: bool = False
    stats: dict[str, MessageStats] = field(default_factory=dict)
    responses: int = 0


@dataclass(frozen=True, slots=True, kw_only=True)
class _TurnInput:
    text: str
    reasoning_level: str | None = None
    display: dict[str, Any] | None = None
    title: str = ""
    chat_reasoning_level: str | None = None
    workspace_id: str | None = None
    input_modalities: list[str] | None = None
    context_window_tokens: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    auto_compact_token_limit: int | None = None
    model_capabilities: dict[str, Any] | None = None

    def model_info(self, model_id: str, protocol: str) -> ModelInfo:
        if self.input_modalities is not None and not isinstance(self.input_modalities, list):
            raise TypeError("input_modalities must be a list")
        if self.model_capabilities is not None and not isinstance(self.model_capabilities, dict):
            raise TypeError("model_capabilities must be an object")
        options = dict(self.model_capabilities or {})
        allowed = {
            "supports_tool_calls", "supports_parallel_tool_calls", "supports_reasoning",
            "supports_encrypted_reasoning", "supports_image_detail_original", "supports_native_shell",
            "supports_strict_tool_schemas", "supports_tool_output_schema", "responses_patch_mode",
            "reasoning_efforts", "default_reasoning_effort",
        }
        if options.keys() - allowed:
            raise ValueError("unknown model capability")
        patch_mode = ResponsesPatchMode(options.pop("responses_patch_mode", "function"))
        efforts = options.pop("reasoning_efforts", None)
        if efforts is not None and not isinstance(efforts, list):
            raise TypeError("reasoning_efforts must be a list")
        return ModelInfo(
            model_id=model_id,
            supports_apply_patch=(options.get("supports_tool_calls") is True
                                  and (protocol != "responses" or patch_mode is not ResponsesPatchMode.DISABLED)),
            responses_patch_mode=patch_mode,
            input_modalities=(None if self.input_modalities is None
                              else frozenset(map(InputModality, self.input_modalities))),
            context_window_tokens=self.context_window_tokens, max_input_tokens=self.max_input_tokens,
            max_output_tokens=self.max_output_tokens, auto_compact_token_limit=self.auto_compact_token_limit,
            reasoning_efforts=(None if efforts is None else tuple(ReasoningEffortPreset(effort=effort) for effort in efforts)),
            **options,
        )

    def fingerprint(self, model: tuple[str, ...] = ()) -> str:
        data = json.dumps((model, asdict(self)), sort_keys=True, ensure_ascii=True, allow_nan=False)
        return hashlib.sha256(data.encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True, kw_only=True)
class _TurnSubmission:
    turn_id: str
    selection: ModelSelection
    client: ModelAdapter
    input: _TurnInput
    message: UserMessage
    fingerprint: str
    chat_model: ModelSelection | None
    model_display_name: str | None


class TurnSubmissionError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Backend:
    """Keep runtime state on one loop. Other loops use request().

    If constructed before a loop starts, the backend binds at its first
    operation on a running loop in the constructing thread.
    """

    def __init__(
        self, *, executor: Environment, environment_id: str, default_cwd: Path,
        database_path: Path, database_lock: BinaryIO, allow_login_shell: bool = True,
        approval_available: bool = False, event_sink: Callable[[dict[str, Any]], None] | None = None,
        report_turn_cleanup: bool = False,
        image_directory: Path | None = None,
    ) -> None:
        self._executor = executor
        self._environment_id = environment_id
        self._default_cwd = default_cwd
        self._allow_login_shell = allow_login_shell
        self._owner_thread = current_thread()
        self._owner_loop = _running_loop()
        self._events = _EventReader(self._require_owner, event_sink)
        self._report_turn_cleanup = report_turn_cleanup
        self._clients: dict[str, ModelAdapter] = {}
        self._submitted_clients: dict[str, ModelAdapter] = {}
        self._model_http_client = DefaultModelHttpClient()
        self._database_lock = database_lock
        try:
            self._store = ThreadStore(database_path, image_directory=image_directory)
            try:
                self._replay_secret = self._store.native_replay_secret()
                self._store.interrupt_queued_follow_ups()
                self._threads = ThreadManager(self._store, self._review_tool if approval_available else None)
            except BaseException:
                self._store.close()
                raise
        except BaseException:
            self._database_lock.close()
            raise
        self._approvals: dict[str, tuple[ActionReview, asyncio.Future[bool]]] = {}
        self._running: dict[str, _RunningTurn] = {}
        self._follow_ups: dict[str, deque[_TurnSubmission]] = {}
        self._pending_settlements: dict[str, tuple[str, dict[str, Any]]] = {}
        self._deleting: dict[str, asyncio.Task[None]] = {}
        self._closing: asyncio.Task[None] | None = None
        self._operations: dict[str, Callable[..., Any]] = {
            "configure_connection": self.configure_connection,
            "start_thread": self.start_thread,
            "select_model": self.select_model,
            "start_turn": self.start_turn,
            "submit_turn": self.submit_turn,
            "submit_input": self.submit_input,
            "submit_follow_up": self.submit_follow_up,
            "list_active_turns": self.list_active_turns,
            "turn_status": self.turn_status,
            "steer_turn": self.steer_turn,
            "queue_turn_input": self.queue_turn_input,
            "cancel_turn": self.cancel_turn,
            "resolve_tool_approval": self.resolve_tool_approval,
            "next_event": self._events.get,
            "list_pending_approvals": self.list_pending_approvals,
            "list_conversations": self.list_conversations,
            "list_workspaces": self.list_workspaces,
            "read_conversation": self.read_conversation,
            "find_messages": self.find_messages,
            "save_workspace": self.save_workspace,
            "delete_workspace": self.delete_workspace,
            "move_conversation": self.move_conversation,
            "save_message": self.save_message,
            "update_conversation": self.update_conversation,
            "set_favorite": self.set_favorite,
            "delete_message": self.delete_message,
            "delete_conversation": self.delete_conversation,
            "fork_conversation": self.fork_conversation,
            "close": self.close,
        }

    @property
    def events(self) -> _EventReader:
        return self._events

    async def request(self, operation: str, /, **params: Any) -> Any:
        """Execute a backend operation on its owner loop and wait for its reply.

        Use next_event to consume one event. It raises EOFError once shutdown
        has finished and the final events have been read.
        """
        caller = asyncio.get_running_loop()
        owner = self._owner_loop
        if owner is None:
            self._require_owner()
            owner = caller
        if owner is caller:
            return await self._dispatch(operation, params)
        if not owner.is_running():
            raise RuntimeError("the backend owner loop is not running")
        command = self._dispatch(operation, params)
        try:
            reply = asyncio.run_coroutine_threadsafe(command, owner)
        except RuntimeError:
            command.close()
            raise
        return await asyncio.wrap_future(reply)

    async def _dispatch(self, operation: str, params: dict[str, Any]) -> Any:
        result = self.call(operation, **params)
        if inspect.isawaitable(result):
            return await result
        if isinstance(result, Iterator):
            return list(result)
        return result

    def call(self, operation: str, /, **params: Any) -> Any:
        """Dispatch on the owner loop, returning row iterators without collecting them."""
        self._require_owner()
        handler = self._operations.get(operation)
        if handler is None:
            raise ValueError("unknown backend operation")
        return handler(**params)

    def configure_connection(
        self, *, connection_id: str, protocol: ModelProtocol | str, api_key: str | None = None,
        base_url: str | None = None, instructions: str | None = None,
        max_output_tokens: int | None = None, http_client: httpx.AsyncClient | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Register one connection. The caller owns any supplied HTTP client."""
        self._require_open()
        client = create_model_client(
            protocol, connection_id=connection_id, api_key=api_key, base_url=base_url,
            instructions=instructions, max_output_tokens=max_output_tokens, http_client=http_client,
            default_http_client=self._model_http_client, replay_secret=self._replay_secret, headers=headers,
        )
        previous = self._clients.get(connection_id)
        if not isinstance(previous, ModelAdapter) or not previous.same_configuration(client):
            self._clients[connection_id] = client

    def start_thread(
        self, *, thread_id: str, connection_id: str, model_id: str,
        cwd: str | None = None, shell_tools: bool = True, reuse: bool = False,
        tool_policy: ToolPolicy | None = None,
    ) -> None:
        self._require_open()
        self._start_thread(thread_id, self._selection(connection_id, model_id), cwd, shell_tools, reuse, tool_policy)

    def _start_thread(
        self, thread_id: str, selection: ModelSelection, cwd: str | None, shell_tools: bool, reuse: bool,
        tool_policy: ToolPolicy | None = None,
    ) -> Session:
        if thread_id in self._deleting:
            raise ValueError("thread removal is in progress")
        try:
            session = self._threads.get_thread(thread_id)
        except KeyError:
            pass
        else:
            if not reuse:
                raise ValueError(f"thread {thread_id!r} is already registered")
            if cwd is not None and Path(cwd).expanduser().resolve() != session.working_directory:
                raise ValueError("the live thread already has a working directory")
            if tool_policy is not None and session.tool_policy != tool_policy:
                raise ValueError("the live thread already has a startup tool policy")
            session.select_model(selection)
            return session
        stored = self._store.thread(thread_id)
        if stored is not None:
            self._recover_thread(thread_id)
            if cwd is None:
                cwd = stored["cwd"]
            if stored["shell_tools"] is not None:
                shell_tools = bool(stored["shell_tools"])
            if stored["tool_policy"] is not None:
                found_policy = ToolPolicy.from_data(json.loads(stored["tool_policy"]))
                if tool_policy is not None and tool_policy != found_policy:
                    raise ValueError("the stored thread already has a startup tool policy")
                tool_policy = found_policy
        path = self._default_cwd if cwd is None else Path(cwd).expanduser()
        if not path.is_absolute() or not path.is_dir():
            raise TurnSubmissionError("directory_unavailable", "cwd must be an existing absolute directory")
        if not isinstance(shell_tools, bool):
            raise ValueError("shell_tools must be a boolean")
        if tool_policy is not None and not isinstance(tool_policy, ToolPolicy):
            raise TypeError("tool_policy must be a ToolPolicy")
        if not shell_tools:
            tool_policy = replace(tool_policy or ToolPolicy(), allowed_tools=frozenset())
        workdir = path.resolve()
        session = self._threads.start_thread(
            thread_id=thread_id, working_directory=workdir, selected_model=selection,
            tool_policy=tool_policy,
            on_conversation_item=partial(self._publish_item, thread_id),
            on_response_end=partial(self._publish_response_end, thread_id),
            on_assistant_text=partial(self._publish_assistant_text, thread_id),
        )
        session.select_environments((TurnEnvironmentRequest(
            selection=TurnEnvironmentSelection(
                environment_id=self._environment_id, cwd=workdir, workspace_roots=(workdir,),
                config=EnvironmentConfig(workspace_roots=(workdir,), allow_login_shell=self._allow_login_shell),
            ),
            environment=self._executor,
        ),))
        return session

    def select_model(self, *, thread_id: str, connection_id: str, model_id: str) -> None:
        self._require_open()
        self._submission_client(thread_id, connection_id)
        self._thread(thread_id).select_model(ModelSelection(connection_id=connection_id, model_id=model_id))

    def start_turn(
        self, *, thread_id: str, turn_id: str, **options: Any,
    ) -> dict[str, Any]:
        self._require_open()
        submission = _TurnInput(**options)
        fingerprint = submission.fingerprint()
        if (receipt := self._check_submission(thread_id, turn_id, fingerprint)) is not None:
            return receipt
        session = self._thread(thread_id)
        selection = session.selected_model
        if selection is None:
            raise ValueError("select a model before starting a turn")
        return self._start_turn(
            session, selection, self._submission_client(thread_id, selection.connection_id),
            turn_id, submission, fingerprint, self._user_input(submission, turn_id),
        )

    def submit_turn(
        self, *, thread_id: str, turn_id: str, **options: Any,
    ) -> dict[str, Any]:
        """Submit a turn with an explicit connection without changing an active turn."""
        self._require_open()
        self._validate_submission(thread_id, turn_id)
        submission = self._prepare_submission(thread_id=thread_id, turn_id=turn_id, **options)
        if (receipt := self._check_submission(thread_id, turn_id, submission.fingerprint)) is not None:
            return receipt
        return self._start_submission(thread_id, submission)

    def _prepare_submission(
        self, *, thread_id: str, turn_id: str, connection_id: str, model_id: str,
        protocol: ModelProtocol | str | None = None,
        api_key: str | None = None, base_url: str | None = None,
        headers: dict[str, str] | None = None, model_display_name: str | None = None,
        chat_model_selection: dict[str, str] | None = None, **options: Any,
    ) -> _TurnSubmission:
        submission = _TurnInput(**options)
        selection = ModelSelection(connection_id=connection_id, model_id=model_id)
        chat_model = ModelSelection(**chat_model_selection) if chat_model_selection is not None else None
        if model_display_name is not None and not isinstance(model_display_name, str):
            raise TypeError("model_display_name must be a string")
        if protocol is None:
            if any(value is not None for value in (api_key, base_url, headers)):
                raise ValueError("inline connection settings require a protocol")
            client = self._submission_client(thread_id, connection_id)
        else:
            client = create_model_client(
                protocol, connection_id=connection_id, api_key=api_key, base_url=base_url,
                default_http_client=self._model_http_client, replay_secret=self._replay_secret, headers=headers,
            )
            previous = self._submitted_clients.get(thread_id)
            if previous is not None and previous.connection_id == connection_id and previous.same_configuration(client):
                client = previous
        return _TurnSubmission(
            turn_id=turn_id, selection=selection, client=client, input=submission,
            message=self._user_input(submission, turn_id),
            fingerprint=submission.fingerprint((model_id, client.replay_origin)),
            chat_model=chat_model, model_display_name=model_display_name,
        )

    def _start_submission(
        self, thread_id: str, submission: _TurnSubmission, *, from_queue: bool = False,
    ) -> dict[str, Any]:
        selection = submission.selection
        created = False
        try:
            session = self._threads.get_thread(thread_id)
        except KeyError:
            session = self._start_thread(thread_id, selection, None, True, False)
            created = True
        try:
            receipt = self._start_turn(
                session, selection, submission.client, submission.turn_id, submission.input, submission.fingerprint,
                submission.message,
                chat_model=submission.chat_model, model_display_name=submission.model_display_name,
                from_queue=from_queue,
            )
        except BaseException:
            if created:
                self._threads.remove_thread(thread_id)
            raise
        self._submitted_clients[thread_id] = submission.client
        session.select_model(selection)
        return receipt

    def _check_submission(self, thread_id: str, turn_id: str, fingerprint: str) -> dict[str, Any] | None:
        self._validate_submission(thread_id, turn_id)
        previous = self._store.turn(thread_id, turn_id)
        if previous is not None:
            if previous[0] != fingerprint:
                raise TurnSubmissionError("submission_conflict", "turn ID was already used for another submission")
            return {**self.turn_status(thread_id=thread_id, turn_id=turn_id), "replayed": True}
        if thread_id in self._running or thread_id in self._follow_ups:
            raise TurnSubmissionError("thread_busy", "thread already has an active turn")
        if self._store.follow_up(thread_id, turn_id) is not None:
            raise TurnSubmissionError("submission_conflict", "turn ID was already used for a follow-up")
        if not self._retry_settlement(thread_id):
            raise TurnSubmissionError("conversation_storage", "上一轮的数据库结算尚未确认")
        return None

    def _start_turn(
        self, session: Session, selection: ModelSelection, client: ModelAdapter,
        turn_id: str, submission: _TurnInput, fingerprint: str, user_input: UserMessage, *,
        chat_model: ModelSelection | None = None, model_display_name: str | None = None, from_queue: bool = False,
    ) -> dict[str, Any]:
        thread_id = session.thread_id
        if not session.working_directory.is_dir():
            raise TurnSubmissionError("directory_unavailable", "cwd must be an existing absolute directory")
        input_modalities = submission.input_modalities
        reasoning_level = submission.reasoning_level
        model = submission.model_info(selection.model_id, client.protocol)
        turn = TurnContext(
            thread_id=thread_id, session_id=session.session_id, sub_id=turn_id,
            working_directory=session.working_directory, model_selection=selection, model_info=model,
            initial_environments=session.capture_environments(),
            reasoning_level=ReasoningLevel(reasoning_level) if reasoning_level is not None else None,
        )
        loop = asyncio.get_running_loop()
        accepts_images = InputModality.IMAGE in (model.input_modalities or ())
        if user_input.image_paths and not accepts_images:
            raise ValueError("当前模型不支持图片")
        self._store.begin_turn(
            thread_id, turn_id, user_input=user_input, display=user_input.display, title=submission.title,
            chat_model_selection=asdict(chat_model or selection),
            reasoning_level=submission.chat_reasoning_level, workspace_id=submission.workspace_id, context={
                "submission": fingerprint,
                "input_message_id": user_input.message_id,
                "session_id": turn.session_id, "cwd": str(turn.working_directory),
                "model_selection": asdict(selection), "protocol": getattr(client, "protocol", None),
                "model_display_name": model_display_name,
                "reasoning_level": reasoning_level,
                "shell_tools": session.tool_policy.allowed_tools != frozenset(),
                "tool_policy": session.tool_policy.as_data(),
                "input_modalities": input_modalities,
                "supports_image_detail_original": model.supports_image_detail_original,
            }, follow_up=from_queue,
        )
        running = _RunningTurn(
            turn_id=turn_id, selection=selection, admitted=loop.create_future(), accepts_images=accepts_images,
        )
        self._running[thread_id] = running
        running.task = loop.create_task(self._run(
            session, turn, user_input, running, client,
        ))
        return {"thread_id": thread_id, "turn_id": turn_id, "state": "running",
                "message_id": user_input.message_id, "replayed": False}

    def _validate_submission(self, thread_id: str, turn_id: str) -> None:
        for name, value in (("thread_id", thread_id), ("turn_id", turn_id)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a nonempty string")
        if thread_id in self._deleting:
            raise ValueError("thread removal is in progress")

    def _user_input(self, submission: _TurnInput, turn_id: str) -> UserMessage:
        if not isinstance(submission.text, str):
            raise ValueError("text must be a string")
        display = submission.display
        if display is not None and not isinstance(display, dict):
            raise TypeError("message must be an object")
        message_id = display.get("id") if display is not None else uuid4().hex
        if not isinstance(message_id, str) or not message_id.strip() or message_id == turn_id:
            raise ValueError("invalid user message ID")
        if display is not None and display.get("role") != "user":
            raise ValueError("the submitted message must have the user role")
        return self._store.user_message(submission.text, message_id, display)

    def submit_input(self, *, thread_id: str, turn_id: str, **options: Any) -> dict[str, Any]:
        """Start, append, or queue input using a caller-generated ID scoped to the thread.

        An append receipt identifies the active turn in turn_id and preserves the
        caller's ID in submission_id. Use the latter to look up delivery in turn_status.
        Omit protocol to use a connection registered with configure_connection.
        """
        self._require_open()
        self._validate_submission(thread_id, turn_id)
        submission = self._prepare_submission(thread_id=thread_id, turn_id=turn_id, **options)
        replay = self._replay_follow_up(thread_id, submission, submission.fingerprint)
        if replay is not None:
            return replay
        running = self._running.get(thread_id)
        if (running is None and thread_id not in self._follow_ups) or self._store.turn(thread_id, turn_id) is not None:
            if (receipt := self._check_submission(thread_id, turn_id, submission.fingerprint)) is not None:
                return receipt
            return self._start_submission(thread_id, submission)
        return self._route_follow_up(thread_id, submission, submission.fingerprint, running)

    async def submit_follow_up(
        self, *, thread_id: str, turn_id: str, expected_turn_id: str, **options: Any,
    ) -> dict[str, Any]:
        """Append to the observed turn, or reserve a new turn in the thread's FIFO."""
        self._require_open()
        self._validate_submission(thread_id, turn_id)
        if not isinstance(expected_turn_id, str) or not expected_turn_id.strip() or turn_id == expected_turn_id:
            raise ValueError("the follow-up needs a distinct target turn ID")
        submission = self._prepare_submission(thread_id=thread_id, turn_id=turn_id, **options)
        if submission.message.message_id == expected_turn_id:
            raise ValueError("invalid user message ID")
        fingerprint = hashlib.sha256(f"{submission.fingerprint}:{expected_turn_id}".encode()).hexdigest()
        running = self._running.get(thread_id)
        if self._store.turn(thread_id, expected_turn_id) is None:
            raise ValueError("unknown target turn on this thread")
        target = running if running is not None and running.turn_id == expected_turn_id else None
        if target is not None and not target.admitted.done() and not target.cancel.is_set():
            await asyncio.shield(target.admitted)
            self._require_open()
            self._validate_submission(thread_id, turn_id)
        replay = self._replay_follow_up(thread_id, submission, fingerprint)
        return replay if replay is not None else self._route_follow_up(thread_id, submission, fingerprint, target)

    def _replay_follow_up(
        self, thread_id: str, submission: _TurnSubmission, fingerprint: str,
    ) -> dict[str, Any] | None:
        turn_id = submission.turn_id
        message = submission.message
        message_id = message.message_id if message.display is not None else None
        previous = self._store.follow_up(thread_id, turn_id, message_id)
        if previous is None:
            return None
        if previous["id"] != turn_id or previous["fingerprint"] != fingerprint:
            raise TurnSubmissionError("submission_conflict", "follow-up ID was already used for another submission")
        if previous["state"] == "appended" and thread_id not in self._running:
            return {**self.turn_status(thread_id=thread_id, turn_id=turn_id), "replayed": True}
        return {**self._follow_up_status(previous), "replayed": True}

    def _route_follow_up(
        self, thread_id: str, submission: _TurnSubmission, fingerprint: str, running: _RunningTurn | None,
    ) -> dict[str, Any]:
        turn_id = submission.turn_id
        message = submission.message
        if (running is not None and self._running.get(thread_id) is running
                and thread_id not in self._follow_ups and not running.cancel.is_set()
                and running.admitted.done() and running.admitted.result()):
            session = self._thread(thread_id)
            if session.accepts_turn_input(running.turn_id):
                if message.image_paths and not running.accepts_images:
                    raise ValueError("当前模型不支持图片")
                session.steer_turn(running.turn_id, message, follow_up=(turn_id, fingerprint))
                return {"thread_id": thread_id, "turn_id": running.turn_id, "submission_id": turn_id,
                        "message_id": message.message_id, "state": "appended"}

        model = submission.input.model_info(submission.selection.model_id, submission.client.protocol)
        if submission.input.reasoning_level is not None:
            ReasoningLevel(submission.input.reasoning_level)
        if message.image_paths and InputModality.IMAGE not in (model.input_modalities or ()):
            raise ValueError("当前模型不支持图片")
        self._store.queue_follow_up(thread_id, turn_id, message, fingerprint)
        self._follow_ups.setdefault(thread_id, deque()).append(submission)
        self._dispatch_follow_up(thread_id)
        receipt = self._store.follow_up(thread_id, turn_id)
        assert receipt is not None
        return self._follow_up_status(receipt)

    def _follow_up_status(self, row: sqlite3.Row) -> dict[str, Any]:
        state = row["state"]
        result = {"thread_id": row["thread_id"], "turn_id": row["target_turn_id"], "state": state,
                  "submission_id": row["id"], "message_id": row["message_id"]}
        if row["reason"] is not None:
            result["reason"] = row["reason"]
        if state in ("failed", "not_applied", "interrupted") and row["text"] is not None:
            result["input"] = {"message_id": row["message_id"], "text": row["text"],
                               "display": json.loads(row["display"]) if row["display"] is not None else None}
        if state == "failed":
            result.update(event="turn_failed", error=row["reason"])
        if state == "interrupted":
            result["event"] = "turn_cancelled"
        if state == "started":
            turn = self._store.turn(row["thread_id"], row["target_turn_id"])
            if turn is not None and turn[1] is not None:
                result.update(turn[1])
        return result

    def _dispatch_follow_up(self, thread_id: str) -> None:
        pending = self._follow_ups.get(thread_id)
        if not pending or thread_id in self._running or thread_id in self._deleting or self._closing is not None:
            return
        submission = pending[0]
        failure = None
        try:
            if not self._retry_settlement(thread_id):
                raise TurnSubmissionError("conversation_storage", "上一轮的数据库结算尚未确认")
            self._start_submission(thread_id, submission, from_queue=True)
        except (TypeError, ValueError, OSError, sqlite3.Error) as error:
            failure = (error.code if isinstance(error, TurnSubmissionError) else
                       "conversation_storage" if isinstance(error, sqlite3.Error) else "follow_up_rejected")
            try:
                self._store.finish_queued_input(thread_id, submission.turn_id, state="failed", reason=failure)
            except sqlite3.Error:
                _LOG.warning("Could not settle queued input %r", submission.turn_id)
                asyncio.get_running_loop().call_later(1, self._dispatch_follow_up, thread_id)
                return
        pending.popleft()
        if not pending:
            del self._follow_ups[thread_id]
        elif thread_id not in self._running:
            asyncio.get_running_loop().call_soon(self._dispatch_follow_up, thread_id)
        if failure is not None:
            self._publish_waiting_outcome("turn_failed", thread_id, submission.turn_id, error=failure)

    def list_active_turns(self, *, thread_id: str | None = None) -> Iterator[dict[str, Any]]:
        """Return an owner-loop snapshot of running and queued work, in queue order."""
        self._require_open()
        rows = []
        for key, running in self._running.items():
            if thread_id is None or thread_id == key:
                rows.append({"thread_id": key, "turn_id": running.turn_id, "state": "running",
                             "model_selection": asdict(running.selection), "cancelling": running.cancel.is_set()})
        for key, pending in self._follow_ups.items():
            if thread_id is None or thread_id == key:
                for submission in pending:
                    rows.append({"thread_id": key, "turn_id": submission.turn_id, "state": "queued",
                                 "model_selection": asdict(submission.selection),
                                 "message_id": submission.message.message_id})
        yield from rows

    def turn_status(self, *, thread_id: str, turn_id: str, message_id: str | None = None) -> dict[str, Any]:
        self._require_open()
        record = self._store.turn(thread_id, turn_id)
        follow_up = self._store.follow_up(thread_id, turn_id) if record is None else None
        if record is None and follow_up is None and message_id is None:
            raise ValueError("unknown turn ID on this thread")
        running = self._running.get(thread_id)
        outcome = record[1] if record is not None else None
        if running is None and (outcome is None or message_id is not None):
            self._recover_thread(thread_id)
            if record is not None and outcome is None:
                _, outcome = self._store.turn(thread_id, turn_id)
            elif follow_up is not None and follow_up["state"] == "appended":
                follow_up = self._store.follow_up(thread_id, turn_id)
        if follow_up is not None:
            status = self._follow_up_status(follow_up)
        elif outcome is None and (running is None or record is None):
            status = self._settlement_unknown(thread_id, turn_id)
        else:
            state = "running" if outcome is None else {
                "turn_completed": "succeeded", "turn_failed": "failed", "turn_cancelled": "interrupted",
            }[outcome["event"]]
            status = {"thread_id": thread_id, "turn_id": turn_id, "state": state, **(outcome or {})}
            if (initial_message := self._store.turn_input_message(thread_id, turn_id)) is not None:
                status["message_id"] = initial_message
        if message_id is not None:
            delivery = self._store.input_delivery(thread_id, message_id)
            if delivery is None:
                delivery = "unknown" if running is not None and running.turn_id == turn_id else "missing"
            status["input_delivery"] = delivery
        return status

    async def steer_turn(self, *, thread_id: str, turn_id: str, text: str) -> None:
        if not await self.queue_turn_input(thread_id=thread_id, turn_id=turn_id, text=text):
            raise ValueError("turn is no longer accepting input")

    async def queue_turn_input(
        self, *, thread_id: str, turn_id: str, text: str, display: dict[str, Any] | None = None,
    ) -> bool:
        self._require_open()
        if not isinstance(text, str):
            raise ValueError("text must be a string")
        if display is not None and not isinstance(display, dict):
            raise TypeError("message must be an object")
        message_id = display.get("id") if display is not None else uuid4().hex
        if not isinstance(message_id, str) or not message_id or message_id == turn_id:
            raise ValueError("invalid user message ID")
        if display is not None and display.get("role") != "user":
            raise ValueError("the appended message must have the user role")
        running = self._running.get(thread_id)
        if running is None or running.turn_id != turn_id:
            return False
        admitted = await asyncio.shield(running.admitted)
        if not admitted or running.cancel.is_set() or running.task.done():
            return False
        message = self._store.user_message(text, message_id, display)
        if message.image_paths and not running.accepts_images:
            raise ValueError("当前模型不支持图片")
        return self._thread(thread_id).steer_turn(turn_id, message)

    def cancel_turn(self, *, thread_id: str, turn_id: str) -> dict[str, Any]:
        self._require_open()
        running = self._running.get(thread_id)
        if running is not None and running.turn_id == turn_id:
            record = self._store.turn(thread_id, turn_id)
            if record is not None and record[1] is None:
                self._interrupt(self._thread(thread_id), running)
        elif pending := self._follow_ups.get(thread_id):
            for submission in pending:
                if submission.turn_id == turn_id:
                    self._store.finish_queued_input(thread_id, turn_id, state="interrupted", reason="cancelled")
                    pending.remove(submission)
                    if not pending:
                        del self._follow_ups[thread_id]
                    self._publish_waiting_outcome("turn_cancelled", thread_id, turn_id)
                    self._dispatch_follow_up(thread_id)
                    break
        return self.turn_status(thread_id=thread_id, turn_id=turn_id)

    async def _review_tool(self, action: ActionReview) -> bool:
        running = self._active(action.thread_id, action.turn_id)
        if running.cancel.is_set():
            raise asyncio.CancelledError
        approval_id = uuid4().hex
        decision = asyncio.get_running_loop().create_future()
        self._approvals[approval_id] = action, decision
        details = asdict(action)
        del details["thread_id"], details["turn_id"]
        self._publish("tool_approval_requested", action.thread_id, action.turn_id, approval_id=approval_id, **details)
        try:
            return await decision
        finally:
            del self._approvals[approval_id]

    def resolve_tool_approval(
        self, *, thread_id: str, turn_id: str, approval_id: str, approved: bool,
    ) -> None:
        if type(approved) is not bool:
            raise ValueError("approved must be a boolean")
        running = self._active(thread_id, turn_id)
        pending = self._approvals.get(approval_id)
        if pending is None or running.cancel.is_set():
            raise ValueError("tool approval is no longer pending")
        action, decision = pending
        if (action.thread_id, action.turn_id) != (thread_id, turn_id) or decision.done():
            raise ValueError("tool approval is no longer pending for this turn")
        decision.set_result(approved)

    def list_pending_approvals(self) -> Iterator[dict[str, Any]]:
        self._require_open()
        for approval_id, (action, decision) in tuple(self._approvals.items()):
            running = self._running.get(action.thread_id)
            if running is not None and not running.cancel.is_set() and not decision.done():
                yield {"event": "tool_approval_requested", "approval_id": approval_id, **asdict(action)}

    def list_conversations(self) -> Iterator[dict[str, Any]]:
        self._require_open()
        with self._store.read_snapshot() as snapshot:
            yield from snapshot.threads()

    def list_workspaces(self) -> Iterator[dict[str, Any]]:
        self._require_open()
        with self._store.read_snapshot() as snapshot:
            yield from snapshot.workspaces()

    def save_workspace(self, workspace_id: str, name: str) -> None:
        self._require_open()
        self._store.save_workspace(workspace_id, name)

    def delete_workspace(self, workspace_id: str) -> None:
        self._require_open()
        self._store.delete_workspace(workspace_id)

    def move_conversation(self, thread_id: str, workspace_id: str | None = None) -> None:
        self._require_open()
        self._store.move_thread(thread_id, workspace_id)

    def find_messages(self, query: str | None = None) -> Iterator[dict[str, Any]]:
        self._require_open()
        with self._store.read_snapshot() as snapshot:
            yield from snapshot.find_messages(query)

    def read_conversation(self, thread_id: str) -> Iterator[dict[str, Any]]:
        self._require_open()
        if thread_id not in self._running:
            conflicts = self._recover_thread(thread_id)
            if conflicts:
                yield {"recovery_warning": {"code": "pending_input_conflict", "message_ids": conflicts}}
        with self._store.read_snapshot() as snapshot:
            yield from self._read_history(snapshot, thread_id)

    def _read_history(self, snapshot: ThreadStore, thread_id: str) -> Iterator[dict[str, Any]]:
        for message in snapshot.messages(thread_id):
            yield {"message": {key: message[key] for key in (
                "id", "role", "display", "favorite", "created_at", "model_selection", "model_display_name",
            )}}
            saved = message["display"] is not None
            if saved and message["role"] != "assistant":
                continue
            stats = MessageStats() if message["role"] == "assistant" else None
            has_text = False
            for seq, item in snapshot.display_items(message["seq"], display_saved=saved):
                if isinstance(item, UserMessage):
                    yield {"user_text": item.text}
                elif isinstance(item, ModelResponseEnd):
                    if stats is not None:
                        stats.apply(seq, item, legacy_has_text=has_text)
                    has_text = False
                elif (event := _item_event(thread_id, message["id"], item)) is not None:
                    if isinstance(item, AssistantMessage):
                        has_text |= bool(item.text.strip())
                    yield {"event": event}
            if stats is not None and (generation_stats := stats.snapshot()) is not None:
                yield {"stats": generation_stats}

    def save_message(
        self, thread_id: str, display: dict[str, Any], text: str, title: str = "", workspace_id: str | None = None,
    ) -> None:
        self._require_inactive(thread_id)
        self._store.save_message(thread_id, display, text, title=title, workspace_id=workspace_id)
        self._invalidate_history(thread_id)

    def update_conversation(
        self, thread_id: str, title: str, pinned: bool, reasoning_level: str | None = None,
        model_selection: dict[str, str] | None = None,
    ) -> None:
        self._require_open()
        selection = asdict(ModelSelection(**model_selection)) if model_selection is not None else None
        self._store.update_thread(thread_id, title, pinned, reasoning_level, selection)

    def set_favorite(self, thread_id: str, message_id: str, favorite: bool) -> None:
        self._require_open()
        self._store.set_favorite(thread_id, message_id, favorite)

    def delete_message(self, thread_id: str, message_id: str) -> None:
        self._require_inactive(thread_id)
        self._store.delete_message(thread_id, message_id)
        self._invalidate_history(thread_id)

    def fork_conversation(self, thread_id: str, fork_id: str, message_id: str) -> None:
        self._require_open()
        self._store.fork(thread_id, fork_id, message_id)

    async def delete_conversation(self, thread_id: str) -> None:
        self._require_open()
        task = self._deleting.get(thread_id)
        if task is None:
            task = asyncio.create_task(self._delete_conversation(thread_id))
            self._deleting[thread_id] = task
        await asyncio.shield(task)

    async def _delete_conversation(self, thread_id: str) -> None:
        try:
            running = self._running.get(thread_id)
            if running is not None:
                self._interrupt(self._thread(thread_id), running)
                await running.task
            session = self._threads.remove_thread(thread_id)
            if session is not None:
                await session.unified_exec_manager.terminate_all_processes()
            self._store.delete_thread(thread_id)
            for submission in self._follow_ups.pop(thread_id, ()):
                self._publish_waiting_outcome("turn_cancelled", thread_id, submission.turn_id)
            self._submitted_clients.pop(thread_id, None)
            self._pending_settlements.pop(thread_id, None)
        finally:
            del self._deleting[thread_id]
            self._dispatch_follow_up(thread_id)

    def _require_inactive(self, thread_id: str) -> None:
        self._require_open()
        if thread_id in self._running or thread_id in self._follow_ups or thread_id in self._deleting:
            raise ValueError("请等待当前回复结束后再修改消息")

    def _invalidate_history(self, thread_id: str) -> None:
        try:
            thread = self._threads.get_thread(thread_id)
        except KeyError:
            return
        thread.invalidate_history()

    async def close(self) -> None:
        self._require_owner()
        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
        await asyncio.shield(self._closing)

    def _require_owner(self) -> None:
        caller = _running_loop()
        if self._owner_loop is None:
            if current_thread() is not self._owner_thread:
                raise RuntimeError("start the backend on its owner loop first")
            self._owner_loop = caller
        elif caller is not self._owner_loop:
            raise RuntimeError("call Backend.request() from outside its owner loop")

    def _require_open(self) -> None:
        self._require_owner()
        if self._closing is not None:
            raise ValueError("backend is closing")

    def _thread(self, thread_id: str) -> Session:
        try:
            return self._threads.get_thread(thread_id)
        except KeyError:
            raise ValueError("unknown thread ID") from None

    def _selection(self, connection_id: str, model_id: str) -> ModelSelection:
        if connection_id not in self._clients:
            raise ValueError("unknown connection ID")
        return ModelSelection(connection_id=connection_id, model_id=model_id)

    def _submission_client(self, thread_id: str, connection_id: str) -> ModelAdapter:
        client = self._clients.get(connection_id)
        if client is not None:
            return client
        client = self._submitted_clients.get(thread_id)
        if client is None or client.connection_id != connection_id:
            raise ValueError("unknown connection ID")
        return client

    def _client_for_step(self, connection_id: str) -> ModelAdapter:
        client = self._clients.get(connection_id)
        if client is None:
            raise ModelAPIError(f"no model client configured for connection {connection_id!r}")
        return client

    def _active(self, thread_id: str, turn_id: str) -> _RunningTurn:
        self._require_open()
        running = self._running.get(thread_id)
        if running is None or running.turn_id != turn_id:
            raise ValueError("turn is not active on this thread")
        return running

    async def _close(self) -> None:
        running = tuple(self._running.items())
        for thread_id, turn in running:
            self._interrupt(self._thread(thread_id), turn)
        try:
            await asyncio.gather(*(turn.task for _, turn in running), return_exceptions=True)
            await asyncio.gather(*tuple(self._deleting.values()), return_exceptions=True)
            results = await asyncio.gather(
                *(session.unified_exec_manager.terminate_all_processes() for session in self._threads),
                return_exceptions=True,
            )
            self._store.interrupt_queued_follow_ups(reason="backend_shutdown")
            for thread_id, pending in self._follow_ups.items():
                for submission in pending:
                    self._publish_waiting_outcome("turn_failed", thread_id, submission.turn_id,
                                                  error="backend_shutdown")
            for result in results:
                if isinstance(result, BaseException):
                    raise result
        finally:
            self._clients.clear()
            self._submitted_clients.clear()
            self._follow_ups.clear()
            try:
                await self._model_http_client.aclose()
            finally:
                try:
                    self._store.close()
                finally:
                    self._database_lock.close()
                    self._events._finish()

    async def _run(
        self, session: Session, turn: TurnContext,
        user_input: UserMessage, running: _RunningTurn, client: ModelAdapter,
    ) -> None:
        def client_for_step(connection_id: str) -> ModelAdapter:
            if connection_id == turn.model_selection.connection_id:
                return client
            return self._client_for_step(connection_id)

        try:
            answer = await run_turn(
                session, turn, user_input, client_for_step, cancellation_token=running.cancel,
            )
        except asyncio.CancelledError:
            outcome = {"event": "turn_cancelled"}
        except ModelAPIError as error:
            outcome = {"event": "turn_failed", "error": "model_api", "status": error.status, "code": error.code}
            if error.outcome_unknown:
                outcome["outcome_unknown"] = True
        except RetryableSamplingError:
            outcome = {"event": "turn_failed", "error": "model_transport"}
        except Exception as error:
            match error:
                case SamplingProtocolError():
                    code = "model_protocol"
                case ToolDispatchError():
                    code = "tool_dispatch"
                case ToolEffectUnknown():
                    code = "tool_effect_unknown"
                case ContextBudgetError():
                    code = "context_budget"
                case ImageInputError():
                    code = "image_input"
                case NoTurnResult():
                    code = "no_turn_result"
                case UnfinishedToolActions():
                    code = "pending_tool_actions"
                case sqlite3.Error():
                    code = "conversation_storage"
                case _:
                    code = "internal"
            outcome = {"event": "turn_failed", "error": code}
            if isinstance(error, (ContextBudgetError, ImageInputError, NoTurnResult, UnfinishedToolActions)):
                outcome["reason"] = str(error)
            _LOG.error(
                "Turn failed: error=%s thread_id=%r turn_id=%r\n%s",
                code, turn.thread_id, turn.sub_id, _diagnostic_trace(error),
                extra={"thread_id": turn.thread_id, "turn_id": turn.sub_id, "error_code": code},
            )
        else:
            outcome = {"event": "turn_completed", "text": answer}
        if running.cancel.is_set():
            outcome = {"event": "turn_cancelled"}
        if outcome["event"] != "turn_completed":
            self._schedule_process_cleanup(session, running)
        outcome["response_count"] = running.responses
        try:
            self._settle_turn(turn, outcome)
        finally:
            if not running.admitted.done():
                running.admitted.set_result(False)
            if running.cleanup is not None:
                await asyncio.gather(running.cleanup, return_exceptions=True)
            del self._running[turn.thread_id]
            if self._report_turn_cleanup:
                self._publish("turn_cleanup_finished", turn.thread_id, turn.sub_id)
        self._dispatch_follow_up(turn.thread_id)

    def _interrupt(self, session: Session, turn: _RunningTurn) -> None:
        turn.cancel.set()
        session.action_gate.stop_actions(turn.cancel)
        self._schedule_process_cleanup(session, turn)

    def _schedule_process_cleanup(self, session: Session, turn: _RunningTurn) -> None:
        manager = session.unified_exec_manager
        if turn.cleanup is not None or not manager.has_live_actions(turn.cancel):
            return
        turn.cleanup = asyncio.create_task(manager.terminate_turn_processes(turn.cancel))
        unsettled = asyncio.Event()
        unsettled.set()
        session.action_gate.track(turn.cleanup, unsettled)

    def _settle_turn(self, turn: TurnContext, outcome: dict[str, Any]) -> None:
        thread_id, turn_id = turn.thread_id, turn.sub_id
        confirmed = self._persist_outcome(thread_id, turn_id, outcome)
        if confirmed is None:
            self._pending_settlements[thread_id] = (turn_id, outcome)
            self._events._publish(self._settlement_unknown(thread_id, turn_id))
        else:
            self._events._publish({"thread_id": thread_id, "turn_id": turn_id, **confirmed})

    def _persist_outcome(self, thread_id: str, turn_id: str, outcome: dict[str, Any]) -> dict[str, Any] | None:
        try:
            if self._store.finish_turn(thread_id, turn_id, outcome):
                return outcome
        except sqlite3.Error:
            _LOG.error("Failed to settle turn %r in SQLite", turn_id)
        try:
            record = self._store.turn(thread_id, turn_id)
        except sqlite3.Error:
            return None
        return record[1] if record is not None else None

    def _retry_settlement(self, thread_id: str) -> bool:
        pending = self._pending_settlements.get(thread_id)
        if pending is None:
            return True
        turn_id, outcome = pending
        try:
            record = self._store.turn(thread_id, turn_id)
        except sqlite3.Error:
            return False
        if record is None or (record[1] is None and self._persist_outcome(thread_id, turn_id, outcome) is None):
            return False
        del self._pending_settlements[thread_id]
        return True

    def _recover_thread(self, thread_id: str) -> list[str]:
        if not self._retry_settlement(thread_id):
            return []
        return self._store.recover_thread(thread_id)

    @staticmethod
    def _settlement_unknown(thread_id: str, turn_id: str) -> dict[str, Any]:
        return {"thread_id": thread_id, "turn_id": turn_id, "state": "unknown",
                "event": "turn_settlement_unknown", "error": "conversation_storage"}

    def _publish(self, event: str, thread_id: str, turn_id: str, **fields: Any) -> None:
        self._events._publish({
            "event": event, "thread_id": thread_id, "turn_id": turn_id, **fields,
        })

    def _publish_waiting_outcome(self, event: str, thread_id: str, turn_id: str, **fields: Any) -> None:
        self._publish(event, thread_id, turn_id, **fields)
        if self._report_turn_cleanup:
            self._publish("turn_cleanup_finished", thread_id, turn_id)

    def _publish_assistant_text(self, thread_id: str, update: AssistantTextUpdate, assistant_id: str) -> None:
        running = self._running[thread_id]
        if running.cancel.is_set():
            return
        turn_id = running.turn_id
        if isinstance(update, AssistantTextDelta):
            self._publish("assistant_text_delta", thread_id, turn_id,
                          message_id=update.message_id, text=update.text, assistant_id=assistant_id)
        else:
            self._publish("assistant_text_reset", thread_id, turn_id,
                          message_id=update.message_id, assistant_id=assistant_id)

    def _publish_item(self, thread_id: str, item: ConversationItem, assistant_id: str) -> None:
        running = self._running[thread_id]
        if running.cancel.is_set():
            return
        if isinstance(item, UserMessage):
            if not running.admitted.done():
                running.admitted.set_result(True)
                self._publish("turn_started", thread_id, running.turn_id)
            else:
                self._publish("user_message_appended", thread_id, running.turn_id,
                              message_id=item.message_id, text=item.text, display=item.display)
        elif (event := _item_event(thread_id, running.turn_id, item)) is not None:
            event["assistant_id"] = assistant_id
            self._events._publish(event)

    def _publish_response_end(self, thread_id: str, item: ConversationItem, assistant_id: str, seq: int) -> None:
        assert isinstance(item, ModelResponseEnd)
        running = self._running[thread_id]
        if item.status is ResponseStatus.COMPLETED:
            stats = running.stats.setdefault(assistant_id, MessageStats())
            if seq <= stats.revision:
                return
            stats.apply(seq, item)
            running.responses += 1
        if not running.cancel.is_set():
            self._publish(
                "response_end", thread_id, running.turn_id, assistant_id=assistant_id, status=item.status.value,
                usage=_event_usage(item),
                stats=running.stats[assistant_id].snapshot() if item.status is ResponseStatus.COMPLETED else None,
            )


def _event_usage(item: ModelResponseEnd) -> dict | None:
    usage = item.usage
    return asdict(usage) if usage is not None and usage.input_tokens is not None and usage.output_tokens is not None else None


def _item_event(thread_id: str, turn_id: str, item: ConversationItem) -> dict[str, Any] | None:
    fields = {"thread_id": thread_id, "turn_id": turn_id}
    if isinstance(item, AssistantMessage):
        return {**fields, "event": "assistant_message", "text": item.text,
                "phase": item.phase.value, "message_id": item.message_id}
    if isinstance(item, (ToolCall, ToolOutput)):
        fields.update(call_id=item.call_id, delivery_id=item.delivery_id,
                      name=item.tool_name.name, namespace=item.tool_name.namespace)
        if isinstance(item, ToolOutput):
            event = {**fields, "event": "tool_output", "result": result_data(item)}
            if isinstance(item.result, ImageToolResult):
                event["image_url"] = item.result.data_url
            return event
        return {**fields, "event": "tool_call", "arguments": call_arguments(item)}
    if isinstance(item, ModelResponseEnd):
        return {**fields, "event": "response_end", "status": item.status.value,
                "usage": _event_usage(item)}
    return None
