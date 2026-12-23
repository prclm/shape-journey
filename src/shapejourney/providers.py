from __future__ import annotations

import base64
import binascii
import io
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Protocol

from PIL import Image, ImageOps

_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_MAX_IMAGE_PIXELS = 50_000_000


class ImageProvider(Protocol):
    def generate(self, prompt: str, count: int) -> list[Image.Image]: ...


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
    def __init__(self, base_url: str, api_key: str, model: str) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("LITELLM_BASE_URL must start with http:// or https://")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model

    def generate(self, prompt: str, count: int) -> list[Image.Image]:
        data = _post_json(self.base_url, self.api_key, "/images/generations", {
            "model": self.model,
            "prompt": prompt,
            "n": count,
            "size": "1024x1024",
        })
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
