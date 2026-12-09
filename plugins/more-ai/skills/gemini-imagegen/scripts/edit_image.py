#!/usr/bin/env python3
"""
Edit existing images using Gemini API.

Usage:
    python3 edit_image.py input.png "edit instruction" output.png [options]

Examples:
    python3 edit_image.py photo.png "Add a rainbow in the sky" edited.png
    python3 edit_image.py room.jpg "Change the sofa to red leather" room_edited.jpg
    python3 edit_image.py portrait.png "Make it look like a Van Gogh painting" artistic.png --model gemini-3-pro-image

Environment:
    GEMINI_API_KEY or OPENROUTER_API_KEY (see --provider)
"""

import argparse
import os
import sys
from typing import Optional

from PIL import Image
from google import genai
from google.genai import types

import openrouter
from openrouter import PROVIDERS, resolve_provider


# v1beta carries transparency, layers and 8K. Layer splits and 8K can take minutes.
HTTP_OPTIONS = types.HttpOptions(api_version="v1beta", timeout=600_000)

API_KEY_ERROR = """
GEMINI_API_KEY environment variable not set.

To configure your API key in Claude Desktop:
1. Get your Gemini API key from https://aistudio.google.com/apikey
2. In Claude Desktop, click the gear icon next to the "Local" dropdown
3. In the "Environment variables" dialog, add:
   GEMINI_API_KEY=your_api_key_here
4. Click "Save changes"
"""


def get_api_key() -> str:
    """Get the Gemini API key from environment, with helpful error if missing."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print(API_KEY_ERROR, file=sys.stderr)
        sys.exit(1)
    return api_key


def edit_image(
    input_path: str,
    instruction: str,
    output_path: str,
    model: str = "gemini-nano-banana-3",
    aspect_ratio: Optional[str] = None,
    image_size: Optional[str] = None,
    background: Optional[str] = None,
    thinking: Optional[str] = None,
    provider: Optional[str] = None,
) -> tuple[list[str], Optional[str]]:
    """Edit an existing image based on text instructions.

    Args:
        input_path: Path to the input image
        instruction: Text description of edits to make
        output_path: Path to save the edited image
        model: Gemini model to use
        aspect_ratio: Output aspect ratio
        image_size: Output resolution
        background: auto, transparent or opaque
        thinking: minimal, medium or high

    Returns:
        (paths of the saved images, any text response from the model).
        A layer split returns several images: the first is saved to output_path,
        the rest to output_1.png, output_2.png and so on, in the order returned.
    """
    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Input image not found: {input_path}")

    if resolve_provider(provider) == "openrouter":
        return openrouter.generate(
            instruction, output_path, model=model, image_paths=(input_path,),
            aspect_ratio=aspect_ratio, image_size=image_size,
            background=background, thinking=thinking,
        )

    api_key = get_api_key()

    client = genai.Client(api_key=api_key, http_options=HTTP_OPTIONS)

    # Load input image
    input_image = Image.open(input_path)

    # Build config
    config_kwargs = {"response_modalities": ["TEXT", "IMAGE"]}

    image_config_kwargs = {}
    if aspect_ratio:
        image_config_kwargs["aspect_ratio"] = aspect_ratio
    if image_size:
        image_config_kwargs["image_size"] = image_size
    if background:
        image_config_kwargs["background"] = background.upper()

    if image_config_kwargs:
        config_kwargs["image_config"] = types.ImageConfig(**image_config_kwargs)

    if thinking:
        config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=thinking)

    config = types.GenerateContentConfig(**config_kwargs)

    response = client.models.generate_content(
        model=model,
        contents=[instruction, input_image],
        config=config,
    )

    text_response = None
    saved = []
    stem, ext = os.path.splitext(output_path)

    for part in response.parts:
        if part.text is not None:
            text_response = part.text
        elif part.inline_data is not None:
            path = output_path if not saved else f"{stem}_{len(saved)}{ext}"
            part.as_image().save(path)
            saved.append(path)

    if not saved:
        raise RuntimeError("No image was generated. Check your instruction and try again.")

    return saved, text_response


def main():
    parser = argparse.ArgumentParser(
        description="Edit images using Gemini API",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__
    )
    parser.add_argument("input", help="Input image path")
    parser.add_argument("instruction", help="Edit instruction")
    parser.add_argument("output", help="Output file path")
    parser.add_argument(
        "--model", "-m",
        default="gemini-nano-banana-3",
        choices=["gemini-nano-banana-3", "gemini-3-pro-image"],
        help="Model to use (default: gemini-nano-banana-3)"
    )
    parser.add_argument(
        "--aspect", "-a",
        choices=["1:1", "1:4", "1:8", "2:3", "3:2", "3:4", "4:1", "4:3", "4:5", "5:4", "8:1", "9:16", "16:9", "21:9"],
        help="Output aspect ratio"
    )
    parser.add_argument(
        "--size", "-s",
        choices=["1K", "2K", "4K", "8K"],
        help="Output resolution (default 1K; 8K is Nano Banana 3 only)"
    )
    parser.add_argument(
        "--background", "-b",
        choices=["auto", "transparent", "opaque"],
        help="Background. transparent returns an RGBA PNG; save to a .png path"
    )
    parser.add_argument(
        "--thinking", "-t",
        choices=["minimal", "medium", "high"],
        help="How much the model plans first. Use high for layer splits of dense images"
    )

    parser.add_argument(
        "--provider",
        default="auto",
        choices=PROVIDERS,
        help="'google' or 'openrouter'. auto (default) uses GEMINI_API_KEY if set, else OPENROUTER_API_KEY"
    )

    args = parser.parse_args()

    try:
        saved, text = edit_image(
            input_path=args.input,
            instruction=args.instruction,
            output_path=args.output,
            model=args.model,
            aspect_ratio=args.aspect,
            image_size=args.size,
            background=args.background,
            thinking=args.thinking,
            provider=args.provider,
        )

        for path in saved:
            print(f"Edited image saved to: {path}")
        if text:
            print(f"Model response: {text}")

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
