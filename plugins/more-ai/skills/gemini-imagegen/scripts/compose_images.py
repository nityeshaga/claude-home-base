#!/usr/bin/env python3
"""
Compose multiple images into a new image using Gemini API.

Usage:
    python3 compose_images.py "instruction" output.png image1.png [image2.png ...]

Examples:
    python3 compose_images.py "Create a group photo of these people" group.png person1.png person2.png
    python3 compose_images.py "Put the cat from the first image on the couch from the second" result.png cat.png couch.png
    python3 compose_images.py "Apply the art style from the first image to the scene in the second" styled.png style.png photo.png

Note: Supports up to 14 reference images.

Environment:
    GEMINI_API_KEY or OPENROUTER_API_KEY (see --provider)
"""

import argparse
import os
import sys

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


def compose_images(
    instruction: str,
    output_path: str,
    image_paths: list[str],
    model: str = "gemini-nano-banana-3",
    aspect_ratio: str | None = None,
    image_size: str | None = None,
    provider: str | None = None,
) -> str | None:
    """Compose multiple images based on instructions.

    Args:
        instruction: Text description of how to combine images
        output_path: Path to save the result
        image_paths: List of input image paths (up to 14)
        model: Gemini model to use
        aspect_ratio: Output aspect ratio
        image_size: Output resolution

    Returns:
        Any text response from the model, or None
    """
    if len(image_paths) > 14:
        raise ValueError("Maximum 14 reference images supported")

    if len(image_paths) < 1:
        raise ValueError("At least one image is required")

    # Verify all images exist
    for path in image_paths:
        if not os.path.exists(path):
            raise FileNotFoundError(f"Image not found: {path}")

    if resolve_provider(provider) == "openrouter":
        _, text = openrouter.generate(
            instruction, output_path, model=model, image_paths=tuple(image_paths),
            aspect_ratio=aspect_ratio, image_size=image_size,
        )
        return text

    api_key = get_api_key()
    client = genai.Client(api_key=api_key, http_options=HTTP_OPTIONS)

    # Load images
    images = [Image.open(path) for path in image_paths]

    # Build contents: instruction first, then images
    contents = [instruction] + images

    # Build config
    config_kwargs = {"response_modalities": ["TEXT", "IMAGE"]}

    image_config_kwargs = {}
    if aspect_ratio:
        image_config_kwargs["aspect_ratio"] = aspect_ratio
    if image_size:
        image_config_kwargs["image_size"] = image_size

    if image_config_kwargs:
        config_kwargs["image_config"] = types.ImageConfig(**image_config_kwargs)

    config = types.GenerateContentConfig(**config_kwargs)

    response = client.models.generate_content(
        model=model,
        contents=contents,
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
        raise RuntimeError("No image was generated.")

    return text_response


def main():
    parser = argparse.ArgumentParser(
        description="Compose multiple images using Gemini API",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__
    )
    parser.add_argument("instruction", help="Composition instruction")
    parser.add_argument("output", help="Output file path")
    parser.add_argument("images", nargs="+", help="Input images (up to 14)")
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
        "--provider",
        default="auto",
        choices=PROVIDERS,
        help="'google' or 'openrouter'. auto (default) uses GEMINI_API_KEY if set, else OPENROUTER_API_KEY"
    )

    args = parser.parse_args()

    try:
        text = compose_images(
            instruction=args.instruction,
            output_path=args.output,
            image_paths=args.images,
            model=args.model,
            aspect_ratio=args.aspect,
            image_size=args.size,
            provider=args.provider,
        )

        print(f"Composed image saved to: {args.output}")
        if text:
            print(f"Model response: {text}")

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
