from __future__ import annotations

import base64
import binascii
import io
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Protocol, runtime_checkable
import uuid

from PIL import Image, ImageOps

_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_MAX_IMAGE_PIXELS = 50_000_000


class ImageProvider(Protocol):
    def generate(self, prompt: str, count: int) -> list[Image.Image]: ...


@dataclass(frozen=True)
class ReferenceCapability:
    state: str
    reason: str
    route_id: str = ""
    max_references: int = 0
    max_candidates: int = 0
    max_image_bytes: int = 0
    max_side_pixels: int = 0
    max_pixels: int = 0
    max_request_bytes: int = 0
    verification: str = "unverified"


class ProviderRequestRejected(Exception):
    pass


@runtime_checkable
class ReferenceImageProvider(Protocol):
    """Supported routes accept PNG; capability and preparation must not make network calls."""

    def reference_capability(self) -> ReferenceCapability: ...

    def prepare_reference_request(
        self, prompt: str, count: int, images: list[bytes], instruction: str | None,
    ) -> bytes: ...

    def generate_prepared_reference_request(self, request: bytes) -> list[Image.Image]: ...


class FileProvider:
    def __init__(self, path: Path) -> None:
        self.path = path

    def generate(self, prompt: str, count: int) -> list[Image.Image]:
        if count != 1:
            raise ValueError("A local image provides exactly one candidate; use --candidates 1")
        with Image.open(self.path) as image:
            return [_flatten(image)]


def _flatten(image: Image.Image) -> Image.Image:
    image = ImageOps.exif_transpose(image).convert("RGBA")
    background = Image.new("RGBA", image.size, "white")
    return Image.alpha_composite(background, image).convert("RGB")


class LiteLLMProvider:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        *,
        reference_edits_enabled: bool = False,
        reference_max_count: int = 1,
        reference_max_candidates: int = 1,
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("LITELLM_BASE_URL must start with http:// or https://")
        if not 1 <= reference_max_count <= 256 or not 1 <= reference_max_candidates <= 3:
            raise ValueError("LiteLLM reference limits must be positive and within service bounds.")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.reference_edits_enabled = reference_edits_enabled
        self.reference_max_count = reference_max_count
        self.reference_max_candidates = reference_max_candidates

    def generate(self, prompt: str, count: int) -> list[Image.Image]:
        data = _post_json(self.base_url, self.api_key, "/images/generations", {
            "model": self.model,
            "prompt": prompt,
            "n": count,
            "size": "1024x1024",
        })
        return _decode_image_response(data, count)

    def reference_capability(self) -> ReferenceCapability:
        if not self.reference_edits_enabled:
            return ReferenceCapability(state="unknown", reason="provider_route_not_verified")
        identity = json.dumps([
            self.base_url, self.model, self.reference_max_count, self.reference_max_candidates,
        ], separators=(",", ":"), ensure_ascii=True)
        return ReferenceCapability(
            state="supported",
            reason="operator_enabled_unverified",
            route_id=sha256(identity.encode("ascii")).hexdigest(),
            max_references=self.reference_max_count,
            max_candidates=self.reference_max_candidates,
            max_image_bytes=4 * 1024 * 1024,
            max_side_pixels=4096,
            max_pixels=16_000_000,
            max_request_bytes=20 * 1024 * 1024,
            verification="unverified",
        )

    def prepare_reference_request(
        self, prompt: str, count: int, images: list[bytes], instruction: str | None,
    ) -> bytes:
        if not self.reference_edits_enabled:
            raise ValueError("Reference image edits are not enabled for LiteLLM.")
        if not images or len(images) > self.reference_max_count or not 1 <= count <= self.reference_max_candidates:
            raise ValueError("The reference request exceeds the configured LiteLLM limits.")
        if instruction is not None:
            prompt = f"{prompt}\n\nReference instruction:\n{instruction}"
        fields = [
            ("model", self.model),
            ("prompt", prompt),
            ("n", str(count)),
            ("size", "1024x1024"),
        ]
        encoded_fields = [(name, value.encode("utf-8")) for name, value in fields]
        while True:
            boundary = f"shapejourney-{uuid.uuid4().hex}".encode("ascii")
            if all(boundary not in value for _, value in encoded_fields) and all(boundary not in image for image in images):
                break
        parts = []
        for name, value in encoded_fields:
            parts.append(
                b"--" + boundary + b'\r\nContent-Disposition: form-data; name="'
                + name.encode("ascii") + b'"\r\n\r\n' + value + b"\r\n"
            )
        for index, image in enumerate(images):
            parts.append(
                b"--" + boundary + b'\r\nContent-Disposition: form-data; name="image"; filename="reference-'
                + str(index).encode("ascii") + b'.png"\r\nContent-Type: image/png\r\n\r\n'
                + image + b"\r\n"
            )
        return b"".join(parts) + b"--" + boundary + b"--\r\n"

    def generate_prepared_reference_request(self, request: bytes) -> list[Image.Image]:
        if not self.reference_edits_enabled:
            raise ValueError("Reference image edits are not enabled for LiteLLM.")
        boundary = request.split(b"\r\n", 1)[0].removeprefix(b"--")
        if not re.fullmatch(rb"shapejourney-[0-9a-f]{32}", boundary):
            raise ValueError("Invalid prepared LiteLLM multipart request.")
        match = re.search(
            rb"\r\n--" + re.escape(boundary)
            + rb'\r\nContent-Disposition: form-data; name="n"\r\n\r\n([1-3])\r\n',
            request,
        )
        if match is None:
            raise ValueError("The prepared LiteLLM request is missing its candidate count.")
        data = _post_multipart(
            self.base_url, self.api_key, "/images/edits", request, boundary.decode("ascii"),
            self.reference_max_candidates,
        )
        return _decode_image_response(data, int(match.group(1)))


def _decode_image_response(data: object, count: int) -> list[Image.Image]:
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise ValueError("LiteLLM returned an invalid image response")
    if len(data["data"]) != count:
        raise ValueError(f"LiteLLM returned {len(data['data'])} candidates; expected {count}")
    images = []
    for item in data["data"]:
        if not isinstance(item, dict):
            raise ValueError("LiteLLM returned an invalid image candidate")
        if item.get("b64_json"):
            encoded = item["b64_json"]
            if not isinstance(encoded, str):
                raise ValueError("LiteLLM returned invalid base64 image data")
            if len(encoded) > ((_MAX_IMAGE_BYTES + 2) // 3) * 4:
                raise ValueError("LiteLLM image exceeds the 20 MiB limit")
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error) as exc:
                raise ValueError("LiteLLM returned invalid base64 image data") from exc
        elif item.get("url"):
            url = item["url"]
            if not isinstance(url, str):
                raise ValueError("LiteLLM returned an invalid image URL")
            with urllib.request.urlopen(url, timeout=180) as response:
                raw = response.read(_MAX_IMAGE_BYTES + 1)
        else:
            raise ValueError("LiteLLM candidate contains neither b64_json nor url")
        if len(raw) > _MAX_IMAGE_BYTES:
            raise ValueError("LiteLLM image exceeds the 20 MiB limit")
        with Image.open(io.BytesIO(raw)) as image:
            if image.width * image.height > _MAX_IMAGE_PIXELS:
                raise ValueError("LiteLLM image exceeds the 50 megapixel limit")
            images.append(_flatten(image))
    return images


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post_multipart(
    base_url: str, api_key: str, path: str, payload: bytes, boundary: str, max_candidates: int,
) -> object:
    request = urllib.request.Request(
        f"{base_url}{path}",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    max_response = ((_MAX_IMAGE_BYTES + 2) // 3) * 4 * max_candidates + 1024 * 1024
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=180) as response:
            raw = response.read(max_response + 1)
            if len(raw) > max_response:
                raise ValueError("LiteLLM image response exceeds the configured bound.")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        if exc.code in {400, 401, 403, 404, 413, 415, 422}:
            raise ProviderRequestRejected(f"LiteLLM rejected the image edit request (HTTP {exc.code}).") from exc
        raise RuntimeError(f"LiteLLM image edit request failed (HTTP {exc.code}).") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach LiteLLM: {exc.reason}") from exc


def _post_json(base_url: str, api_key: str, path: str, payload: dict) -> object:
    request = urllib.request.Request(
        f"{base_url}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"LiteLLM request to {path} failed (HTTP {exc.code})") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach LiteLLM: {exc.reason}") from exc


class LiteLLMChatProvider:
    def __init__(self, base_url: str, api_key: str, model: str) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("LITELLM_BASE_URL must start with http:// or https://")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model

    def complete(self, system: str, context: dict) -> str:
        data = _post_json(self.base_url, self.api_key, "/chat/completions", {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
            ],
        })
        if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or not data["choices"]:
            raise ValueError("LiteLLM returned an invalid chat response")
        choice = data["choices"][0]
        if not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
            raise ValueError("LiteLLM returned an invalid chat response")
        content = choice["message"].get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("LiteLLM returned empty or non-text chat content")
        return content
