from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import os
import sqlite3
import warnings

from PIL import Image, ImageCms, ImageOps, UnidentifiedImageError

from .providers import ImageProvider, ReferenceCapability, ReferenceImageProvider


class ReferenceError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ReferenceLimits:
    upload_bytes: int
    max_side_pixels: int
    max_pixels: int
    normalized_bytes: int
    session_references: int
    generation_references: int
    session_image_bytes: int
    instance_image_bytes: int
    provider_request_bytes: int

    @classmethod
    def from_environment(cls) -> ReferenceLimits:
        names = {
            "upload_bytes": ("SHAPEJOURNEY_REFERENCE_UPLOAD_MAX_BYTES", 1_048_576),
            "max_side_pixels": ("SHAPEJOURNEY_REFERENCE_MAX_SIDE_PIXELS", 4_096),
            "max_pixels": ("SHAPEJOURNEY_REFERENCE_MAX_PIXELS", 16_000_000),
            "normalized_bytes": ("SHAPEJOURNEY_REFERENCE_NORMALIZED_MAX_BYTES", 4_194_304),
            "session_references": ("SHAPEJOURNEY_SESSION_REFERENCE_MAX_COUNT", 8),
            "generation_references": ("SHAPEJOURNEY_GENERATION_REFERENCE_MAX_COUNT", 4),
            "session_image_bytes": ("SHAPEJOURNEY_SESSION_REFERENCE_MAX_BYTES", 33_554_432),
            "instance_image_bytes": ("SHAPEJOURNEY_INSTANCE_REFERENCE_MAX_BYTES", 1_073_741_824),
            "provider_request_bytes": ("SHAPEJOURNEY_PROVIDER_REQUEST_MAX_BYTES", 20_971_520),
        }
        values = {}
        for field, (name, default) in names.items():
            raw = os.environ.get(name, str(default))
            if not raw.isascii() or not raw.isdecimal() or int(raw) <= 0:
                raise ValueError(f"{name} must be a positive integer.")
            values[field] = int(raw)
        if values["session_references"] > 256:
            raise ValueError("SHAPEJOURNEY_SESSION_REFERENCE_MAX_COUNT must not exceed 256.")
        if Image.MAX_IMAGE_PIXELS is not None and values["max_pixels"] > Image.MAX_IMAGE_PIXELS:
            raise ValueError("SHAPEJOURNEY_REFERENCE_MAX_PIXELS exceeds Pillow's safe decoding limit.")
        if values["generation_references"] > values["session_references"]:
            raise ValueError("The generation reference limit cannot exceed the session reference limit.")
        return cls(**values)

    def snapshot(self) -> dict[str, object]:
        return {
            "upload_bytes": self.upload_bytes,
            "formats": ["image/png", "image/jpeg"],
            "max_side_pixels": self.max_side_pixels,
            "max_pixels": self.max_pixels,
            "normalized_bytes": self.normalized_bytes,
            "session_references": self.session_references,
            "generation_references": self.generation_references,
            "session_image_bytes": self.session_image_bytes,
            "instance_image_bytes": self.instance_image_bytes,
            "provider_request_bytes": self.provider_request_bytes,
        }


@dataclass(frozen=True)
class NormalizedImage:
    content: bytes
    width: int
    height: int
    digest: str


def normalize_image(content: bytes, content_type: str, limits: ReferenceLimits) -> NormalizedImage:
    formats = {"image/png": "PNG", "image/jpeg": "JPEG"}
    if content_type not in formats:
        raise ReferenceError(415, "unsupported_reference_media_type", "Use image/png or image/jpeg.")
    if len(content) > limits.upload_bytes:
        raise ReferenceError(413, "request_too_large", "The upload exceeds the configured byte limit.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(content)) as verified:
                if verified.format != formats[content_type]:
                    raise ReferenceError(415, "unsupported_reference_media_type", "The media type does not match the image.")
                width, height = verified.size
                if (
                    width <= 0 or height <= 0
                    or width > limits.max_side_pixels or height > limits.max_side_pixels
                    or width * height > limits.max_pixels
                ):
                    raise ReferenceError(422, "invalid_reference_image", "Image dimensions exceed the configured limit.")
                verified.verify()
            with Image.open(BytesIO(content)) as image:
                if getattr(image, "n_frames", 1) != 1:
                    raise ReferenceError(422, "invalid_reference_image", "Animated images are not supported.")
                image.load()
                image = ImageOps.exif_transpose(image)
                profile = image.info.get("icc_profile")
                if profile:
                    source = ImageCms.ImageCmsProfile(BytesIO(profile))
                    target = ImageCms.createProfile("sRGB")
                    mode = "RGBA" if "A" in image.getbands() else "RGB"
                    image = ImageCms.profileToProfile(image, source, target, outputMode=mode)
                else:
                    image = image.convert("RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB")
                clean = Image.new(image.mode, image.size)
                clean.paste(image)
                output = BytesIO()
                clean.save(output, format="PNG")
                normalized = output.getvalue()
                width, height = clean.size
    except ReferenceError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError,
            Image.DecompressionBombWarning, ImageCms.PyCMSError) as exc:
        raise ReferenceError(422, "invalid_reference_image", "The image could not be safely decoded.") from exc
    if len(normalized) > limits.normalized_bytes:
        raise ReferenceError(413, "reference_too_large", "The normalized image exceeds the configured byte limit.")
    return NormalizedImage(normalized, width, height, sha256(normalized).hexdigest())


def reference_snapshot(connection: sqlite3.Connection, reference_id: str) -> dict[str, object] | None:
    row = connection.execute(
        """
        SELECT r.id, r.session_id, i.sha256, i.width, i.height, i.size_bytes, s.session_version
        FROM session_references r
        LEFT JOIN reference_images i ON i.sha256 = r.image_sha256
        JOIN sessions s ON s.id = r.session_id
        WHERE r.id = ?
        """,
        (reference_id,),
    ).fetchone()
    if row is None:
        return None
    if row["sha256"] is None:
        raise ReferenceError(410, "reference_image_corrupt", "The reference image is missing.")
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "image": {
            "media_type": "image/png",
            "width": row["width"],
            "height": row["height"],
            "size_bytes": row["size_bytes"],
            "sha256": f'sha256:{row["sha256"]}',
        },
        "session_version": row["session_version"],
    }


def check_reference_quota(
    connection: sqlite3.Connection, session_id: str, digest: str, size: int, limits: ReferenceLimits,
) -> None:
    count = connection.execute(
        "SELECT COUNT(*) FROM session_references WHERE session_id = ?", (session_id,),
    ).fetchone()[0]
    if count >= limits.session_references:
        raise ReferenceError(409, "reference_quota_exceeded", "The session reference count limit was reached.")
    session_images = connection.execute(
        """
        SELECT i.sha256, i.size_bytes FROM reference_images i
        WHERE i.sha256 IN (
            SELECT image_sha256 FROM session_references WHERE session_id = ?
            UNION
            SELECT gr.image_sha256 FROM generation_references gr
            JOIN generations g ON g.id = gr.generation_id WHERE g.session_id = ?
        )
        """,
        (session_id, session_id),
    ).fetchall()
    session_size = sum(row["size_bytes"] for row in session_images)
    new_to_session = all(row["sha256"] != digest for row in session_images)
    if new_to_session:
        session_size += size
    if new_to_session and session_size > limits.session_image_bytes:
        raise ReferenceError(409, "reference_quota_exceeded", "The session image storage limit was reached.")
    instance_size = connection.execute(
        "SELECT COALESCE(SUM(size_bytes), 0) FROM reference_images",
    ).fetchone()[0]
    new_to_instance = connection.execute(
        "SELECT 1 FROM reference_images WHERE sha256 = ?", (digest,),
    ).fetchone() is None
    if new_to_instance:
        instance_size += size
    if new_to_instance and instance_size > limits.instance_image_bytes:
        raise ReferenceError(409, "reference_quota_exceeded", "The instance image storage limit was reached.")


def remove_unreferenced_images(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        DELETE FROM reference_images
        WHERE NOT EXISTS (
            SELECT 1 FROM session_references r WHERE r.image_sha256 = reference_images.sha256
        ) AND NOT EXISTS (
            SELECT 1 FROM generation_references g WHERE g.image_sha256 = reference_images.sha256
        )
        """,
    )


def reference_capability(
    provider: ImageProvider | None,
    limits: ReferenceLimits,
    observed: ReferenceCapability | None = None,
) -> dict[str, object]:
    state = "unknown"
    reason = "provider_route_not_verified"
    capability = None
    if isinstance(provider, ReferenceImageProvider):
        capability = observed if observed is not None else provider.reference_capability()
        if not isinstance(capability, ReferenceCapability):
            raise ValueError("The provider returned an invalid reference capability.")
        if capability.state not in {"supported", "unsupported", "unknown"} or not capability.reason:
            raise ValueError("The provider returned an invalid reference capability state.")
        if capability.verification not in {"verified", "unverified"}:
            raise ValueError("The provider returned an invalid reference verification state.")
        state, reason = capability.state, capability.reason
    result: dict[str, object] = {
        "state": state,
        "reason": reason,
        "verification": capability.verification if capability is not None else "unverified",
        "max_references": None,
        "max_candidates": None,
        "formats": None,
        "max_image_bytes": None,
        "max_side_pixels": None,
        "max_pixels": None,
        "max_request_bytes": None,
    }
    if state == "supported":
        assert capability is not None
        values = (
            capability.max_references, capability.max_candidates, capability.max_image_bytes,
            capability.max_side_pixels, capability.max_pixels, capability.max_request_bytes,
        )
        if not capability.route_id or any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in values):
            raise ValueError("The supported provider must supply a route identity and positive limits.")
        result.update({
            "max_references": min(limits.generation_references, capability.max_references),
            "max_candidates": min(3, capability.max_candidates),
            "formats": ["image/png"],
            "max_image_bytes": min(limits.normalized_bytes, capability.max_image_bytes),
            "max_side_pixels": min(limits.max_side_pixels, capability.max_side_pixels),
            "max_pixels": min(limits.max_pixels, capability.max_pixels),
            "max_request_bytes": min(limits.provider_request_bytes, capability.max_request_bytes),
        })
    return result


def refinement_vision_capability(
    limits: ReferenceLimits,
) -> dict[str, object]:
    """Return the refinement vision capability based on configured limits.
    
    Refinement vision is separate from image generation and uses the same underlying
    reference image infrastructure. The capability reflects the configured limits
    for session references used in refinement.
    """
    result: dict[str, object] = {
        "contract": "refinement-vision-v1",
        "state": "supported",
        "reason": "configured_limits_available",
        "max_references": limits.session_references,
        "max_image_bytes": limits.normalized_bytes,
        "max_side_pixels": limits.max_side_pixels,
        "max_pixels": limits.max_pixels,
        "max_request_bytes": limits.provider_request_bytes,
        "formats": ["image/png", "image/jpeg"],
    }
    return result


def prepare_reference_request(
    provider: ImageProvider | None,
    limits: ReferenceLimits,
    prompt: str,
    count: int,
    images: list[sqlite3.Row],
    instruction: str | None,
    expected_route: str | None = None,
) -> tuple[bytes, str]:
    observed = provider.reference_capability() if isinstance(provider, ReferenceImageProvider) else None
    capability = reference_capability(provider, limits, observed)
    state = capability["state"]
    if state != "supported":
        raise ReferenceError(409, f"reference_capability_{state}", "The provider does not have verified reference support.")
    if not isinstance(provider, ReferenceImageProvider):
        raise RuntimeError("Supported reference capability requires a reference provider.")
    if not isinstance(observed, ReferenceCapability):
        raise ValueError("The provider returned an invalid reference capability.")
    route_id = observed.route_id
    if expected_route is not None and route_id != expected_route:
        raise ReferenceError(409, "reference_route_changed", "The provider route changed before handoff.")
    max_references = capability["max_references"]
    max_candidates = capability["max_candidates"]
    max_image_bytes = capability["max_image_bytes"]
    max_side_pixels = capability["max_side_pixels"]
    max_pixels = capability["max_pixels"]
    max_request_bytes = capability["max_request_bytes"]
    assert isinstance(max_references, int)
    assert isinstance(max_candidates, int)
    assert isinstance(max_image_bytes, int)
    assert isinstance(max_side_pixels, int)
    assert isinstance(max_pixels, int)
    assert isinstance(max_request_bytes, int)
    if len(images) > max_references or count > max_candidates:
        raise ReferenceError(422, "provider_reference_limit_exceeded", "The provider reference or candidate limit was exceeded.")
    contents = []
    for image in images:
        content = image["content"]
        if len(content) != image["size_bytes"] or sha256(content).hexdigest() != image["sha256"]:
            raise ReferenceError(410, "reference_image_corrupt", "A reference image failed its integrity check.")
        if (
            len(content) > max_image_bytes
            or image["width"] > max_side_pixels or image["height"] > max_side_pixels
            or image["width"] * image["height"] > max_pixels
        ):
            raise ReferenceError(422, "provider_reference_limit_exceeded", "A reference exceeds the provider's image limits.")
        contents.append(content)
    if sum(map(len, contents)) > max_request_bytes:
        raise ReferenceError(413, "provider_request_too_large", "The reference images exceed the provider request limit.")
    try:
        request = provider.prepare_reference_request(prompt, count, contents, instruction)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ReferenceError(503, "reference_preflight_failed", "The provider request could not be prepared safely.") from exc
    if not isinstance(request, bytes):
        raise TypeError("The reference provider must prepare bytes.")
    if provider.reference_capability() != observed:
        raise ReferenceError(409, "reference_route_changed", "The provider capability changed while preparing the request.")
    if len(request) > max_request_bytes:
        raise ReferenceError(413, "provider_request_too_large", "The encoded provider request exceeds its byte limit.")
    return request, route_id
