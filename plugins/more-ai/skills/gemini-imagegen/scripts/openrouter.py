"""
Run the Gemini image models through OpenRouter instead of Google's API.

Used by generate_image.py, edit_image.py and compose_images.py when
--provider openrouter is chosen (or when only OPENROUTER_API_KEY is set).

Environment:
    OPENROUTER_API_KEY - Required for this route
"""

import base64
import io
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

from PIL import Image

PROVIDERS = ["auto", "google", "openrouter"]
CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"


def resolve_provider(provider: Optional[str] = None) -> str:
    """'auto' picks Google when GEMINI_API_KEY is set, otherwise OpenRouter."""
    provider = provider or "auto"
    if provider != "auto":
        return provider
    if os.environ.get("GEMINI_API_KEY") or not os.environ.get("OPENROUTER_API_KEY"):
        return "google"
    return "openrouter"


def _data_url(path: str) -> dict:
    mime = mimetypes.guess_type(path)[0] or "image/png"
    data = base64.b64encode(Path(path).read_bytes()).decode()
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}


def _save(image_bytes: bytes, path: str) -> None:
    """Write in the format the path's extension asks for, whatever came back."""
    image = Image.open(io.BytesIO(image_bytes))
    if Path(path).suffix.lower() in (".jpg", ".jpeg") and image.mode != "RGB":
        image = image.convert("RGB")
    image.save(path)


def generate(
    prompt: str,
    output_path: str,
    *,
    model: str,
    image_paths: tuple = (),
    aspect_ratio: Optional[str] = None,
    image_size: Optional[str] = None,
    background: Optional[str] = None,
    thinking: Optional[str] = None,
) -> tuple[list[str], Optional[str]]:
    """Returns (saved paths, any text). Extra images are saved as output_1, output_2, ..."""
    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        print("OPENROUTER_API_KEY environment variable not set.", file=sys.stderr)
        sys.exit(1)

    image_config = {}
    if aspect_ratio:
        image_config["aspect_ratio"] = aspect_ratio
    if image_size:
        image_config["image_size"] = image_size
    if background:
        image_config["background"] = background

    content = [_data_url(p) for p in image_paths] + [{"type": "text", "text": prompt}]
    body = {
        "model": model if "/" in model else f"google/{model}",
        "messages": [{"role": "user", "content": content}],
        "modalities": ["image", "text"],
    }
    if image_config:
        body["image_config"] = image_config
    if thinking:
        body["reasoning"] = {"effort": thinking}

    request = urllib.request.Request(
        CHAT_URL,
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=600) as response:
            result = json.load(response)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"OpenRouter {e.code}: {e.read().decode(errors='replace')[:600]}") from None
    if "error" in result:
        raise RuntimeError(f"OpenRouter: {json.dumps(result['error'])[:600]}")

    message = result["choices"][0]["message"]
    stem, ext = os.path.splitext(output_path)
    saved = []
    for item in message.get("images") or []:
        path = output_path if not saved else f"{stem}_{len(saved)}{ext}"
        _save(base64.b64decode(item["image_url"]["url"].split(",", 1)[1]), path)
        saved.append(path)

    if not saved:
        raise RuntimeError("No image was generated. Check your prompt and try again.")
    return saved, message.get("content") or None
