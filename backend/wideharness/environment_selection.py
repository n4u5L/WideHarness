"""Ordered execution-environment bindings captured for a turn."""

from __future__ import annotations

from asyncio import FIRST_COMPLETED, Event, Future, Task, create_task, gather, wait
from collections.abc import Awaitable, Iterator
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import PurePosixPath
from typing import Protocol, runtime_checkable


@runtime_checkable
class Environment(Protocol):
    """An executor binding retained by a turn."""

    def is_remote(self) -> bool: ...


def _validate_workspace_roots(workspace_roots: tuple[PurePosixPath, ...]) -> None:
    if not isinstance(workspace_roots, tuple):
        raise TypeError("workspace_roots must be a tuple")
    for root in workspace_roots:
        if not isinstance(root, PurePosixPath):
            raise TypeError("workspace roots must be POSIX paths")
        if not root.is_absolute():
            raise ValueError("workspace roots must be absolute")


class UnresolvedEnvironmentConfig(Enum):
    FROM_THREAD = "from_thread"
    PENDING = "pending"


@dataclass(frozen=True, slots=True, kw_only=True)
class EnvironmentConfig:
    """The resolved workspace and command settings for an attachment."""

    workspace_roots: tuple[PurePosixPath, ...] = ()
    allow_login_shell: bool = True

    def __post_init__(self) -> None:
        _validate_workspace_roots(self.workspace_roots)
        if not isinstance(self.allow_login_shell, bool):
            raise TypeError("allow_login_shell must be a boolean")


@dataclass(frozen=True, slots=True, kw_only=True)
class FailedEnvironmentConfig:
    error: str

    def __post_init__(self) -> None:
        if not isinstance(self.error, str):
            raise TypeError("error must be a string")


EnvironmentConfigResult = EnvironmentConfig | FailedEnvironmentConfig
EnvironmentConfigState = UnresolvedEnvironmentConfig | EnvironmentConfigResult


@dataclass(frozen=True, slots=True, kw_only=True)
class TurnEnvironmentSelection:
    """An executor ID and the paths selected for it."""

    environment_id: str
    cwd: PurePosixPath
    workspace_roots: tuple[PurePosixPath, ...] = ()
    config: EnvironmentConfigState = UnresolvedEnvironmentConfig.FROM_THREAD

    def __post_init__(self) -> None:
        if not isinstance(self.environment_id, str):
            raise TypeError("environment_id must be a string")
        if not self.environment_id.strip():
            raise ValueError("environment_id must not be blank")
        if not isinstance(self.cwd, PurePosixPath):
            raise TypeError("cwd must be a POSIX path")
        if not self.cwd.is_absolute():
            raise ValueError("cwd must be absolute")
        _validate_workspace_roots(self.workspace_roots)
        if not isinstance(self.config, EnvironmentConfigState):
            raise TypeError("config must be an environment configuration state")

    def has_same_workspace(self, other: TurnEnvironmentSelection) -> bool:
        return (
            self.environment_id == other.environment_id
            and self.cwd == other.cwd
            and self.workspace_roots == other.workspace_roots
        )


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class TurnEnvironmentRequest:
    """A selection and the executor prerequisites supplied by its owner.

    Pending owner configuration uses a writable Future so the thread can
    also complete it when a new configuration is installed.
    """

    selection: TurnEnvironmentSelection
    environment: Environment = field(repr=False)
    connection_ready: Future[None] | None = field(default=None, repr=False)
    owner_configuration: Future[EnvironmentConfigResult] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.selection, TurnEnvironmentSelection):
            raise TypeError("selection must be a TurnEnvironmentSelection")
        if not isinstance(self.environment, Environment):
            raise TypeError("environment must implement Environment")
        for name, future in (
            ("connection_ready", self.connection_ready),
            ("owner_configuration", self.owner_configuration),
        ):
            if future is not None and not isinstance(future, Future):
                raise TypeError(f"{name} must be an asyncio Future or None")
        if isinstance(self.owner_configuration, Task):
            raise TypeError("owner_configuration must be a writable Future")
        pending_configuration = self.selection.config is UnresolvedEnvironmentConfig.PENDING
        if pending_configuration != (self.owner_configuration is not None):
            raise ValueError("owner_configuration belongs to a pending configuration")


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class EnvironmentAttachment:
    """One continuous selection of an executor."""

    environment: Environment = field(repr=False)
    detached: Event = field(default_factory=Event, init=False, repr=False)


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class TurnEnvironment:
    """A ready environment with its captured configuration and binding."""

    selection: TurnEnvironmentSelection
    attachment: EnvironmentAttachment
    config: EnvironmentConfig

    @property
    def environment(self) -> Environment:
        return self.attachment.environment


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class StartingTurnEnvironment:
    """An attachment waiting for its executor or its owner's configuration."""

    request: TurnEnvironmentRequest
    attachment: EnvironmentAttachment

    @property
    def selection(self) -> TurnEnvironmentSelection:
        return self.request.selection

    def _prerequisites(self) -> tuple[Future[None] | Future[EnvironmentConfigResult], ...]:
        return tuple(
            future
            for future in (self.request.connection_ready, self.request.owner_configuration)
            if future is not None
        )

    def refresh_readiness(self) -> TurnEnvironmentState:
        selection = self.selection
        config = selection.config
        if isinstance(config, FailedEnvironmentConfig):
            return FailedTurnEnvironment(selection=selection, error=config.error)
        if self.attachment.detached.is_set():
            return FailedTurnEnvironment(selection=selection, error="environment was detached")

        prerequisites = self._prerequisites()
        for future in prerequisites:
            if future.cancelled():
                return FailedTurnEnvironment(
                    selection=selection, error="environment startup was cancelled"
                )
            if future.done() and (error := future.exception()) is not None:
                return FailedTurnEnvironment(
                    selection=selection, error=str(error) or type(error).__name__
                )
        owner_configuration = self.request.owner_configuration
        if owner_configuration is not None and owner_configuration.done():
            config = owner_configuration.result()
            if isinstance(config, FailedEnvironmentConfig):
                return FailedTurnEnvironment(selection=selection, error=config.error)
            if not isinstance(config, EnvironmentConfig):
                return FailedTurnEnvironment(
                    selection=selection, error="owner did not supply an environment configuration"
                )
            selection = replace(selection, config=config)

        if any(not future.done() for future in prerequisites):
            return self
        if config is UnresolvedEnvironmentConfig.FROM_THREAD:
            config = EnvironmentConfig(workspace_roots=selection.workspace_roots)

        assert isinstance(config, EnvironmentConfig)
        return TurnEnvironment(selection=selection, attachment=self.attachment, config=config)

    async def wait_until_ready(self) -> None:
        """Wait for the captured attachment while leaving shared startup work intact."""
        detached = create_task(self.attachment.detached.wait())
        try:
            while True:
                state = self.refresh_readiness()
                if isinstance(state, TurnEnvironment):
                    return
                if isinstance(state, FailedTurnEnvironment):
                    raise EnvironmentUnavailableError(state.error)
                pending = tuple(future for future in self._prerequisites() if not future.done())
                await wait((*pending, detached), return_when=FIRST_COMPLETED)
        finally:
            detached.cancel()
            await gather(detached, return_exceptions=True)


@dataclass(frozen=True, slots=True, kw_only=True)
class FailedTurnEnvironment:
    """A selected environment whose startup failed."""

    selection: TurnEnvironmentSelection
    error: str


TurnEnvironmentState = TurnEnvironment | StartingTurnEnvironment | FailedTurnEnvironment


class EnvironmentUnavailableError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True, kw_only=True)
class TurnEnvironmentSnapshot:
    """The selected environments in order, across all readiness states."""

    environments: tuple[TurnEnvironmentState, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.environments, tuple):
            raise TypeError("environments must be a tuple")
        environment_ids: set[str] = set()
        for entry in self.environments:
            if not isinstance(entry, TurnEnvironmentState):
                raise TypeError("environments must contain turn environment states")
            if not isinstance(entry.selection, TurnEnvironmentSelection):
                raise TypeError("each state must have a TurnEnvironmentSelection")
            environment_id = entry.selection.environment_id
            if environment_id in environment_ids:
                raise ValueError(f"duplicate turn environment ID {environment_id!r}")
            environment_ids.add(environment_id)

    def refresh_readiness(self) -> TurnEnvironmentSnapshot:
        """Read completed startup results without changing the selection."""
        return TurnEnvironmentSnapshot(
            environments=tuple(
                entry.refresh_readiness() if isinstance(entry, StartingTurnEnvironment) else entry
                for entry in self.environments
            )
        )

    def retain_startup(self) -> TurnEnvironmentSnapshot:
        """Keep a turn's in-progress startup independent of thread detachment."""
        return TurnEnvironmentSnapshot(environments=tuple(
            replace(entry, attachment=EnvironmentAttachment(environment=entry.attachment.environment))
            if isinstance(entry, StartingTurnEnvironment) else entry
            for entry in self.environments
        ))

    def turn_environments(self) -> Iterator[TurnEnvironment]:
        return (entry for entry in self.environments if isinstance(entry, TurnEnvironment))

    def starting(self) -> Iterator[StartingTurnEnvironment]:
        return (entry for entry in self.environments if isinstance(entry, StartingTurnEnvironment))

    def primary(self) -> TurnEnvironment | None:
        return next(self.turn_environments(), None)

    def local(self) -> TurnEnvironment | None:
        return next(
            (entry for entry in self.turn_environments() if not entry.environment.is_remote()),
            None,
        )

    def primary_workspace_roots(self) -> tuple[PurePosixPath, ...]:
        if self.environments:
            return self.environments[0].selection.workspace_roots
        return ()

    def all_selections(self) -> tuple[TurnEnvironmentSelection, ...]:
        return tuple(entry.selection for entry in self.environments)

    def ready_environment_handles(self) -> dict[str, Environment]:
        return {
            entry.selection.environment_id: entry.environment for entry in self.turn_environments()
        }

    def captured_environments(self) -> dict[str, Environment | None]:
        return {
            entry.selection.environment_id: (
                entry.environment if isinstance(entry, TurnEnvironment) else None
            )
            for entry in self.environments
            if not isinstance(entry, FailedTurnEnvironment)
        }

    def resolve_tool_environment(self, environment_id: str | None = None) -> TurnEnvironment:
        if environment_id is None:
            primary = self.primary()
            if primary is not None:
                return primary
            raise EnvironmentUnavailableError("no usable execution environment is available")
        for entry in self.environments:
            if entry.selection.environment_id == environment_id:
                if isinstance(entry, TurnEnvironment):
                    return entry
                raise EnvironmentUnavailableError(f"environment {environment_id!r} is unavailable")
        raise KeyError(f"unknown turn environment ID {environment_id!r}")


class ThreadEnvironments:
    """Own configured and active attachments on the backend event loop."""

    def __init__(self, *, initial_active: TurnEnvironmentSnapshot | None = None) -> None:
        # The owned views keep the original requests. Capture promotes their
        # states without changing the attachments or consuming startup work.
        self._configured = TurnEnvironmentSnapshot()
        self._active = initial_active if initial_active is not None else TurnEnvironmentSnapshot()

    def set_thread_defaults(self, requests: tuple[TurnEnvironmentRequest, ...]) -> None:
        """Install defaults for future turns without completing an older turn's startup."""
        configured = self._bind(TurnEnvironmentSnapshot(), requests)
        self._configured = self._active = configured

    def set_next_step_selections(self, requests: tuple[TurnEnvironmentRequest, ...]) -> None:
        """Replace future selections while a captured step retains its startup work."""
        self._active = self._bind(self._active, requests)

    def update_configured_selections(self, requests: tuple[TurnEnvironmentRequest, ...]) -> None:
        previous = self._configured
        self._configured = self._bind(previous, requests)
        self._finish_update(previous, self._configured)

    def activate_selections(self, requests: tuple[TurnEnvironmentRequest, ...] | None = None) -> None:
        if requests is None:
            requests = tuple(entry.request for entry in self._configured.starting())
        previous = self._active
        self._active = self._bind(previous, requests)
        self._finish_update(previous, self._active)

    def configured_snapshot_now(self) -> TurnEnvironmentSnapshot:
        return self._configured

    def snapshot_now(self) -> TurnEnvironmentSnapshot:
        return self._active.refresh_readiness()

    def snapshot(self, *, wait_for_startup: bool = False) -> Awaitable[TurnEnvironmentSnapshot]:
        """Capture immediately, then optionally wait on that captured selection."""
        return self.resolve_snapshot(self.snapshot_now(), wait_for_startup=wait_for_startup)

    async def resolve_snapshot(
        self, snapshot: TurnEnvironmentSnapshot, *, wait_for_startup: bool = False
    ) -> TurnEnvironmentSnapshot:
        if wait_for_startup:
            for entry in snapshot.starting():
                if entry.selection.config is UnresolvedEnvironmentConfig.PENDING:
                    continue
                try:
                    await entry.wait_until_ready()
                except EnvironmentUnavailableError:
                    # Keep the failure in the resulting snapshot.
                    pass
        return snapshot.refresh_readiness()

    @staticmethod
    def _bind(
        previous: TurnEnvironmentSnapshot, requests: tuple[TurnEnvironmentRequest, ...]
    ) -> TurnEnvironmentSnapshot:
        if not isinstance(requests, tuple):
            raise TypeError("environment requests must be a tuple")
        attachments = {
            entry.selection.environment_id: entry.attachment
            for entry in previous.environments
            if isinstance(entry, (TurnEnvironment, StartingTurnEnvironment))
        }
        bound: list[StartingTurnEnvironment] = []
        for request in requests:
            if not isinstance(request, TurnEnvironmentRequest):
                raise TypeError("each request must be a TurnEnvironmentRequest")
            attachment = attachments.get(request.selection.environment_id)
            if attachment is None or attachment.environment is not request.environment:
                attachment = EnvironmentAttachment(environment=request.environment)
            bound.append(StartingTurnEnvironment(request=request, attachment=attachment))
        return TurnEnvironmentSnapshot(environments=tuple(bound))

    def _finish_update(
        self, previous: TurnEnvironmentSnapshot, current: TurnEnvironmentSnapshot
    ) -> None:
        retained = {entry.attachment: entry for entry in current.starting()}
        retained_configurations = {
            entry.request.owner_configuration
            for snapshot in (self._configured, self._active)
            for entry in snapshot.starting()
        }
        for old in previous.starting():
            new = retained.get(old.attachment)
            if new is None:
                old.attachment.detached.set()
                continue

            completion = old.request.owner_configuration
            if completion is None or completion.done():
                continue
            if old.selection.has_same_workspace(new.selection):
                config = new.selection.config
                if config is UnresolvedEnvironmentConfig.FROM_THREAD:
                    config = EnvironmentConfig(workspace_roots=new.selection.workspace_roots)
                if isinstance(config, EnvironmentConfigResult):
                    # Publish only after installing the new list.
                    completion.set_result(config)
                    continue
            if completion not in retained_configurations:
                completion.set_result(FailedEnvironmentConfig(error="environment configuration was replaced"))
