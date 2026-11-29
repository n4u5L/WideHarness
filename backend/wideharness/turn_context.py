"""Settings captured when a conversation turn starts."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .environment_selection import TurnEnvironmentSnapshot
from .model_info import ModelInfo, ReasoningLevel
from .session import ModelSelection, Session


@dataclass(frozen=True, slots=True, kw_only=True)
class TurnContext:
    """The turn identity and its initial model and environment settings.

    Thread defaults are captured here. Updates targeting this turn are read
    separately when preparing its next sampling step.
    """

    thread_id: str
    session_id: str
    sub_id: str
    working_directory: PurePosixPath
    model_selection: ModelSelection
    model_info: ModelInfo
    initial_environments: TurnEnvironmentSnapshot = field(default_factory=TurnEnvironmentSnapshot)
    reasoning_level: ReasoningLevel | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("thread_id", self.thread_id),
            ("session_id", self.session_id),
            ("sub_id", self.sub_id),
        ):
            if not isinstance(value, str):
                raise TypeError(f"{name} must be a string")
            if not value.strip():
                raise ValueError(f"{name} must not be blank")

        if not isinstance(self.working_directory, PurePosixPath):
            raise TypeError("working_directory must be a POSIX path")
        if not self.working_directory.is_absolute():
            raise ValueError("working_directory must be absolute")
        if not isinstance(self.model_selection, ModelSelection):
            raise TypeError("model_selection must be a ModelSelection")
        if not isinstance(self.model_info, ModelInfo):
            raise TypeError("model_info must be a ModelInfo")
        if self.model_info.model_id != self.model_selection.model_id:
            raise ValueError("model_info must describe the selected model ID")
        if not isinstance(self.initial_environments, TurnEnvironmentSnapshot):
            raise TypeError("initial_environments must be a TurnEnvironmentSnapshot")
        if self.reasoning_level is not None and not isinstance(self.reasoning_level, ReasoningLevel):
            raise TypeError("reasoning_level must be a ReasoningLevel or None")

    @classmethod
    def capture(
        cls,
        *,
        session: Session,
        sub_id: str,
        model_catalog: Mapping[ModelSelection, ModelInfo],
        reasoning_level: ReasoningLevel | None = None,
    ) -> "TurnContext":
        """Capture the session's selection and the matching catalog snapshot.

        The backend event loop calls this synchronously when admitting a turn.
        A model with unknown capabilities can have a minimal ModelInfo entry.
        A missing selection raises ValueError and a missing entry raises KeyError.
        """
        selection = session.selected_model
        if selection is None:
            raise ValueError("select a model before starting a turn")

        return cls(
            thread_id=session.thread_id,
            session_id=session.session_id,
            sub_id=sub_id,
            working_directory=session.working_directory,
            model_selection=selection,
            model_info=model_catalog[selection],
            initial_environments=session.capture_environments(),
            reasoning_level=reasoning_level,
        )
