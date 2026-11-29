"""Type-indexed attachments for one backend-owned scope."""

from collections.abc import Callable
from typing import TypeVar, cast


T = TypeVar("T")


class ExtensionData:
    """Store one shared reference per concrete type in a scope.

    The backend event loop owns mutations. Use a distinct wrapper type when
    two attachments would otherwise have the same type. None represents an
    absent attachment.
    """

    __slots__ = ("_level_id", "_entries")

    def __init__(self, level_id: str) -> None:
        if not isinstance(level_id, str):
            raise TypeError("level_id must be a string")
        if not level_id.strip():
            raise ValueError("level_id must not be blank")
        self._level_id = level_id
        self._entries: dict[type[object], object] = {}

    @property
    def level_id(self) -> str:
        return self._level_id

    def get(self, value_type: type[T]) -> T | None:
        """Return the reference stored under this exact type."""
        if not isinstance(value_type, type):
            raise TypeError("value_type must be a concrete Python type")
        return cast(T | None, self._entries.get(value_type))

    def insert(self, value: T) -> T | None:
        """Store a reference and return the previous value for its type."""
        if value is None:
            raise TypeError("None is reserved for absent extension data")
        value_type = type(value)
        previous = self.get(value_type)
        self._entries[value_type] = value
        return previous

    def get_or_init(self, value_type: type[T], initialize: Callable[[], T]) -> T:
        """Initialize absent data synchronously on the owning event loop."""
        existing = self.get(value_type)
        if existing is not None:
            return existing

        value = initialize()
        if value is None or type(value) is not value_type:
            raise TypeError("initializer must return a value of the requested type")
        return cast(T, self._entries.setdefault(value_type, value))

    def remove(self, value_type: type[T]) -> T | None:
        """Remove and return the reference stored under this exact type."""
        if not isinstance(value_type, type):
            raise TypeError("value_type must be a concrete Python type")
        return cast(T | None, self._entries.pop(value_type, None))
