"""Shared local file handling and validated image results for model tools."""

import base64
import io
import json
import math
from asyncio import CancelledError, get_running_loop, shield, to_thread
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from threading import Event

from . import apply_patch
from .environment_selection import EnvironmentUnavailableError, TurnEnvironment
from .model_info import InputModality
from .tool_name import ToolName
from .tool_types import (
    CustomToolPayload, PatchOperationPayload, RespondToModel,
    ToolBinding, ToolFailureKind, ToolInvocation, ToolSpecification, function_arguments,
)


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


def local_environment(invocation: ToolInvocation, environment_id: object) -> TurnEnvironment:
    if environment_id is not None and not isinstance(environment_id, str):
        raise RespondToModel("environment_id must be a string or null")
    try:
        environment = invocation.step.environments.resolve_tool_environment(environment_id)
    except (KeyError, EnvironmentUnavailableError) as error:
        raise RespondToModel(str(error)) from error
    if environment.environment.is_remote():
        raise RespondToModel(
            "The selected environment does not support local file access", ToolFailureKind.RESTRICTION_UNAVAILABLE,
        )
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


def patch_tool(multi_environment: bool) -> ToolBinding:
    parameters = file_parameters(
        "patch", "Patch starting with *** Begin Patch and ending with *** End Patch. Use *** Add File: path, "
        "*** Delete File: path, or *** Update File: path. For updates, use @@ context and lines prefixed "
        "with space, +, or -. Use *** Move to: path to rename and *** End of File to anchor at file end.",
        environment=multi_environment,
    )
    return ToolBinding(
        specification=ToolSpecification(
            name=apply_patch.TOOL_NAME, description="Apply a verified Codex-style patch to local files.",
            parameters=parameters, freeform_grammar=apply_patch.patch_grammar(multi_environment),
            strict_parameters=True,
        ),
        execute=_apply_patch,
        validates_before_admission=True,
        settles_on_stop=True,
    )


def view_image_tool(*, multi_environment: bool, original_detail: bool, unified_image_budget: bool) -> ToolBinding:
    parameters = file_parameters(
        "path", "Absolute path or a path relative to the selected execution environment's working directory",
        environment=multi_environment,
        extra={"detail": {"type": "string", "enum": ["high", "original"]}}
        if original_detail or unified_image_budget else None,
    )
    return ToolBinding(
        specification=ToolSpecification(
            name=ToolName(name="view_image"), description="Read a local image and attach it to the model's context.",
            parameters=parameters, strict_parameters=True,
        ),
        execute=partial(_view_image, original_detail=original_detail, unified_image_budget=unified_image_budget),
        validates_before_admission=True,
    )


async def _apply_patch(invocation: ToolInvocation) -> dict:
    payload = invocation.call.payload
    try:
        if isinstance(payload, PatchOperationPayload):
            patch = apply_patch.parse_patch_operation(payload.operation)
            environment = local_environment(invocation, None)
            workspace_roots = tuple(map(Path, environment.config.workspace_roots or (environment.selection.cwd,)))
        else:
            values = (
                {"patch": payload.input} if isinstance(payload, CustomToolPayload)
                else function_arguments(invocation, ("patch", "environment_id"))
            )
            text = values.get("patch")
            if not isinstance(text, str) or not text:
                raise RespondToModel("apply_patch requires a nonempty patch string")
            patch = apply_patch.parse_patch(text)
            environment_id = values.get("environment_id")
            if environment_id is not None and patch.environment_id not in (None, environment_id):
                raise RespondToModel("Patch and function arguments disagree on the environment ID")
            environment = local_environment(invocation, environment_id if environment_id is not None else patch.environment_id)
            workspace_roots = None
        cwd = environment.selection.cwd
        await invocation.admit(environment.selection.environment_id, str(cwd), {
            "patch": asdict(patch), "workspace_roots": list(map(str, workspace_roots or ())),
        })
        cancelled = invocation.stop_event if invocation.stop_event is not None else Event()
        task = get_running_loop().run_in_executor(None, partial(
            apply_patch.apply_patch, patch, Path(cwd),
            cancelled=cancelled, workspace_roots=workspace_roots,
        ))
        # Once writes begin, wait for their result so the transcript accounts for committed changes.
        while True:
            try:
                return await shield(task)
            except CancelledError:
                cancelled.set()
                if task.cancelled():
                    raise
    except (ValueError, OSError) as error:
        kind = ToolFailureKind.FAILED if isinstance(error, OSError) else ToolFailureKind.INVALID_ARGUMENTS
        raise RespondToModel(str(error), kind) from error


async def _view_image(
    invocation: ToolInvocation, *, original_detail: bool, unified_image_budget: bool,
) -> ImageToolResult:
    if InputModality.IMAGE not in (invocation.step.model_info.input_modalities or ()):
        raise RespondToModel("The selected model does not support image inputs")
    values = function_arguments(invocation, ("path", "detail", "environment_id"))
    detail = values.get("detail")
    if detail not in (None, "high", "original"):
        raise RespondToModel("view_image.detail must be high or original")
    path = values.get("path")
    if not isinstance(path, str) or not path.strip():
        raise RespondToModel("view_image requires a nonempty file path")
    environment = local_environment(invocation, values.get("environment_id"))
    original = unified_image_budget if detail is None else original_detail and detail == "original"
    image_path = Path(environment.selection.cwd) / path
    await invocation.admit(environment.selection.environment_id, str(environment.selection.cwd), {
        "path": str(image_path), "detail": "original" if original else "high",
    })
    try:
        return await to_thread(load_image, image_path, original=original)
    except (OSError, ValueError) as error:
        raise RespondToModel(str(error)) from error
