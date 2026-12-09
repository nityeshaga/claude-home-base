#!/usr/bin/env python3
"""
Generate images from text prompts using Gemini API.

Usage:
    python3 generate_image.py "prompt" output.png [--model MODEL] [--aspect RATIO] [--size SIZE]

Examples:
    python3 generate_image.py "A cat in space" cat.png
    python3 generate_image.py "A logo for Acme Corp" logo.png --model gemini-3-pro-image --aspect 1:1
    python3 generate_image.py "Epic landscape" landscape.png --aspect 16:9 --size 2K
    python3 generate_image.py "Sticker of a smiling sun" sun.png --background transparent

Environment:
    GEMINI_API_KEY or OPENROUTER_API_KEY (see --provider)
"""

import argparse
import os
import sys
from typing import Optional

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


def generate_image(
    prompt: str,
    output_path: str,
    model: str = "gemini-nano-banana-3",
    aspect_ratio: Optional[str] = None,
    image_size: Optional[str] = None,
    background: Optional[str] = None,
    provider: Optional[str] = None,
) -> Optional[str]:
    """Generate an image from a text prompt.

    Args:
        prompt: Text description of the image to generate
        output_path: Path to save the generated image
        model: Gemini model to use
        aspect_ratio: Aspect ratio (1:1, 16:9, 9:16, etc.)
        image_size: Resolution (1K, 2K, 4K, 8K)
        background: auto, transparent or opaque

    Returns:
        Any text response from the model, or None
    """
    if resolve_provider(provider) == "openrouter":
        _, text = openrouter.generate(
            prompt, output_path, model=model, aspect_ratio=aspect_ratio,
            image_size=image_size, background=background,
        )
        return text

    api_key = get_api_key()
    client = genai.Client(api_key=api_key, http_options=HTTP_OPTIONS)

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

    config = types.GenerateContentConfig(**config_kwargs)

    response = client.models.generate_content(
        model=model,
        contents=[prompt],
        config=config,
    )

    text_response = None
    image_saved = False

    for part in response.parts:
        if part.text is not None:
            text_response = part.text
        elif part.inline_data is not None:
            image = part.as_image()
            image.save(output_path)
            image_saved = True

    if not image_saved:
        raise RuntimeError("No image was generated. Check your prompt and try again.")

    return text_response


def main():
    parser = argparse.ArgumentParser(
        description="Generate images from text prompts using Gemini API",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__
    )
    parser.add_argument("prompt", help="Text prompt describing the image")
    parser.add_argument("output", help="Output file path (e.g., output.png)")
    parser.add_argument(
        "--model", "-m",
        default="gemini-nano-banana-3",
        choices=["gemini-nano-banana-3", "gemini-3-pro-image"],
        help="Model to use (default: gemini-nano-banana-3)"
    )
    parser.add_argument(
        "--aspect", "-a",
        choices=["1:1", "1:4", "1:8", "2:3", "3:2", "3:4", "4:1", "4:3", "4:5", "5:4", "8:1", "9:16", "16:9", "21:9"],
        help="Aspect ratio"
    )
    parser.add_argument(
        "--size", "-s",
        choices=["1K", "2K", "4K", "8K"],
        help="Image resolution (default 1K; 8K is Nano Banana 3 only)"
    )
    parser.add_argument(
        "--background", "-b",
        choices=["auto", "transparent", "opaque"],
        help="Background. transparent returns an RGBA PNG; save to a .png path"
    )

    parser.add_argument(
        "--provider",
        default="auto",
        choices=PROVIDERS,
        help="'google' or 'openrouter'. auto (default) uses GEMINI_API_KEY if set, else OPENROUTER_API_KEY"
    )

    args = parser.parse_args()

    try:
        text = generate_image(
            prompt=args.prompt,
            output_path=args.output,
            model=args.model,
            aspect_ratio=args.aspect,
            image_size=args.size,
            background=args.background,
            provider=args.provider,
        )

        print(f"Image saved to: {args.output}")
        if text:
            print(f"Model response: {text}")

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
