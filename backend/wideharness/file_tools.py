"""Shared local file handling and validated image results for model tools."""

import base64
import io
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

from .environment_selection import EnvironmentUnavailableError, TurnEnvironment
from .tool_context import FunctionToolPayload, RespondToModel, ToolInvocation


@dataclass(frozen=True, slots=True)
class ImageToolResult:
    path: str
    mime_type: str
    data: str = field(repr=False)
    detail: str
    width: int
    height: int
    source_width: int
    source_height: int

    @property
    def data_url(self) -> str:
        return f"data:{self.mime_type};base64,{self.data}"


def function_arguments(invocation: ToolInvocation) -> dict:
    if not isinstance(invocation.payload, FunctionToolPayload):
        raise RespondToModel("Expected JSON function arguments")
    try:
        values = json.loads(invocation.payload.arguments)
    except ValueError as error:
        raise RespondToModel(f"Invalid JSON arguments: {error}") from error
    if not isinstance(values, dict):
        raise RespondToModel("Expected a JSON object")
    return values


def local_environment(invocation: ToolInvocation, environment_id: object) -> TurnEnvironment:
    if environment_id is not None and not isinstance(environment_id, str):
        raise RespondToModel("environment_id must be a string or null")
    try:
        environment = invocation.step_context.environments.resolve_tool_environment(environment_id)
    except (KeyError, EnvironmentUnavailableError) as error:
        raise RespondToModel(str(error)) from error
    if environment.environment.is_remote():
        raise RespondToModel("The selected environment does not support local file access")
    return environment


def file_parameters(name: str, description: str, *, environment: bool, extra: dict | None = None) -> str:
    properties = {name: {"type": "string", "description": description}, **(extra or {})}
    if environment:
        properties["environment_id"] = {"type": "string", "description": "Execution environment ID"}
    return json.dumps({"type": "object", "properties": properties, "required": [name], "additionalProperties": False})


_MAX_SOURCE_BYTES = 20 * 1024 * 1024
_MAX_SOURCE_PIXELS = 40_000_000
_MAX_OUTPUT_BYTES = 5 * 1024 * 1024


def _image_dimensions(width: int, height: int, original: bool) -> tuple[int, int]:
    edge, budget = (6000, 10_000) if original else (2048, 2500)
    upper = min(1.0, edge / max(width, height))

    def scaled(scale: float) -> tuple[int, int]:
        return max(1, round(width * scale)), max(1, round(height * scale))

    def fits(dimensions: tuple[int, int]) -> bool:
        return math.ceil(dimensions[0] / 32) * math.ceil(dimensions[1] / 32) <= budget

    if fits(dimensions := scaled(upper)):
        return dimensions
    # Cover the rounded dimensions with 32px patches. An area-only estimate can exceed the budget.
    lower = 0.0
    for _ in range(32):
        middle = (lower + upper) / 2
        if fits(scaled(middle)):
            lower = middle
        else:
            upper = middle
    return scaled(lower)


def load_image(path: Path, *, original: bool) -> ImageToolResult:
    try:
        from PIL import Image, ImageOps
    except ImportError as error:
        raise RespondToModel("view_image requires Termux's python-pillow package") from error

    if not path.is_file() or path.stat().st_size > _MAX_SOURCE_BYTES:
        raise RespondToModel("Expected a supported local image file of at most 20 MiB")
    try:
        with path.open("rb") as file:
            raw = file.read(_MAX_SOURCE_BYTES + 1)
        if len(raw) > _MAX_SOURCE_BYTES:
            raise RespondToModel("Image exceeds the 20 MiB input limit")
        with Image.open(io.BytesIO(raw)) as opened:
            if opened.width * opened.height > _MAX_SOURCE_PIXELS:
                raise RespondToModel("Image exceeds the decoder pixel limit")
            # Fully decode and normalize orientation before saving the prompt image.
            image = ImageOps.exif_transpose(opened)
            image.load()
            source_width, source_height = image.size
            dimensions = _image_dimensions(source_width, source_height, original)
            if dimensions != image.size:
                image = image.resize(dimensions, Image.Resampling.LANCZOS)
            has_alpha = "A" in image.getbands() or "transparency" in image.info
            image = image.convert("RGBA" if has_alpha else "RGB")
            image.info.clear()
            stream = io.BytesIO()
            image.save(stream, "PNG", optimize=True)
            image_format = "png"
            if stream.tell() > _MAX_OUTPUT_BYTES:
                stream = io.BytesIO()
                image.save(stream, "WEBP", quality=85, lossless=has_alpha)
                image_format = "webp"
            if stream.tell() > _MAX_OUTPUT_BYTES:
                raise RespondToModel("Prepared image exceeds the 5 MiB output limit")
            return ImageToolResult(
                str(path), f"image/{image_format}", base64.b64encode(stream.getbuffer()).decode("ascii"),
                "original" if original else "high", image.width, image.height, source_width, source_height,
            )
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        raise RespondToModel(f"Unable to decode image {path}: {error}") from error
