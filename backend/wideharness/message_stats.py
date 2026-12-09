"""Derive one display snapshot from ordered, durable response boundaries."""

from dataclasses import asdict, dataclass

from .model_client import ModelResponseEnd, ResponseStatus, SamplingUsage


def _sum_known(first: int | None, second: int | None) -> int | None:
    return first + second if first is not None and second is not None else None


@dataclass(slots=True)
class MessageStats:
    revision: int = 0
    steps: int = 0
    last: SamplingUsage | None = None
    total: SamplingUsage | None = None
    output_window_ns: int | None = None
    timed_output_tokens: int | None = None
    first_text_ns: int | None = None
    has_text: bool = False

    def apply(self, seq: int, result: ModelResponseEnd, *, legacy_has_text: bool = False) -> None:
        if seq <= self.revision or result.status is not ResponseStatus.COMPLETED:
            return
        self.revision = seq
        self.steps += 1
        self.last = usage = result.usage
        if self.steps == 1:
            self.total = usage
        elif self.total is not None and usage is not None:
            total = self.total
            self.total = SamplingUsage(
                input_tokens=_sum_known(total.input_tokens, usage.input_tokens),
                output_tokens=_sum_known(total.output_tokens, usage.output_tokens),
                cached_tokens=_sum_known(total.cached_tokens, usage.cached_tokens),
            )
        else:
            self.total = None
        window = result.output_window_ns
        tokens = result.timed_output_tokens
        if tokens is not None and tokens > 0 and window is not None and window > 0:
            self.output_window_ns = (self.output_window_ns or 0) + window
            self.timed_output_tokens = (self.timed_output_tokens or 0) + tokens
        has_text = result.has_text if result.has_text is not None else legacy_has_text
        if has_text and not self.has_text:
            self.has_text = True
            self.first_text_ns = result.first_text_ns

    def snapshot(self) -> dict | None:
        if not self.steps:
            return None
        return {
            "revision": self.revision, "steps": self.steps,
            "last": asdict(self.last) if self.last is not None else None,
            "total": asdict(self.total) if self.total is not None else None,
            "timed_output_tokens": self.timed_output_tokens, "output_window_ns": self.output_window_ns,
            "first_text_ns": self.first_text_ns,
        }
