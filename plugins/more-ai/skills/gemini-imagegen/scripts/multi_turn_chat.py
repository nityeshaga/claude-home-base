#!/usr/bin/env python3
"""
Interactive multi-turn image generation and refinement using Gemini API.

Usage:
    python3 multi_turn_chat.py [--model MODEL] [--output-dir DIR]

This starts an interactive session where you can:
- Generate images from prompts
- Iteratively refine images through conversation
- Load existing images for editing
- Save images at any point

Commands:
    /save [filename]  - Save current image
    /load <path>      - Load an image into the conversation
    /clear            - Start fresh conversation
    /quit             - Exit

Environment:
    GEMINI_API_KEY - Required (set via Claude Desktop environment settings)
"""

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple

from PIL import Image
from google import genai
from google.genai import types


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


class ImageChat:
    """Interactive chat session for image generation and refinement."""

    def __init__(
        self,
        model: str = "gemini-nano-banana-3",
        output_dir: str = ".",
    ):
        api_key = get_api_key()

        self.client = genai.Client(api_key=api_key, http_options=HTTP_OPTIONS)
        self.model = model
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        self.chat = None
        self.current_image = None
        self.image_count = 0

        self._init_chat()

    def _init_chat(self):
        """Initialize or reset the chat session."""
        config = types.GenerateContentConfig(
            response_modalities=["TEXT", "IMAGE"]
        )
        self.chat = self.client.chats.create(
            model=self.model,
            config=config,
        )
        self.current_image = None

    def send_message(self, message: str, image: Optional[Image.Image] = None) -> Tuple[Optional[str], Optional[Image.Image]]:
        """Send a message and optionally an image, return response text and image."""
        contents = []
        if message:
            contents.append(message)
        if image:
            contents.append(image)

        if not contents:
            return None, None

        response = self.chat.send_message(contents)

        text_response = None
        image_response = None

        for part in response.parts:
            if part.text is not None:
                text_response = part.text
            elif part.inline_data is not None:
                image_response = part.as_image()
                self.current_image = image_response

        return text_response, image_response

    def save_image(self, filename: Optional[str] = None) -> Optional[str]:
        """Save the current image to a file."""
        if self.current_image is None:
            return None

        if filename is None:
            self.image_count += 1
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"image_{timestamp}_{self.image_count}.png"

        filepath = self.output_dir / filename
        self.current_image.save(filepath)
        return str(filepath)

    def load_image(self, path: str) -> Image.Image:
        """Load an image from disk."""
        img = Image.open(path)
        self.current_image = img
        return img


def main():
    parser = argparse.ArgumentParser(
        description="Interactive multi-turn image generation",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__
    )
    parser.add_argument(
        "--model", "-m",
        default="gemini-nano-banana-3",
        choices=["gemini-nano-banana-3", "gemini-3-pro-image"],
        help="Model to use"
    )
    parser.add_argument(
        "--output-dir", "-o",
        default=".",
        help="Directory to save images"
    )

    args = parser.parse_args()

    try:
        chat = ImageChat(model=args.model, output_dir=args.output_dir)
    except Exception as e:
        print(f"Error initializing: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"Gemini Image Chat ({args.model})")
    print("Commands: /save [name], /load <path>, /clear, /quit")
    print("-" * 50)

    while True:
        try:
            user_input = input("\nYou: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nGoodbye!")
            break

        if not user_input:
            continue

        # Handle commands
        if user_input.startswith("/"):
            parts = user_input.split(maxsplit=1)
            cmd = parts[0].lower()
            arg = parts[1] if len(parts) > 1 else None

            if cmd == "/quit":
                print("Goodbye!")
                break

            elif cmd == "/clear":
                chat._init_chat()
                print("Conversation cleared.")
                continue

            elif cmd == "/save":
                path = chat.save_image(arg)
                if path:
                    print(f"Image saved to: {path}")
                else:
                    print("No image to save.")
                continue

            elif cmd == "/load":
                if not arg:
                    print("Usage: /load <path>")
                    continue
                try:
                    chat.load_image(arg)
                    print(f"Loaded: {arg}")
                    print("You can now describe edits to make.")
                except Exception as e:
                    print(f"Error loading image: {e}")
                continue

            else:
                print(f"Unknown command: {cmd}")
                continue

        # Send message to model
        try:
            # If we have a loaded image and this is first message, include it
            image_to_send = None
            if chat.current_image and not chat.chat.history:
                image_to_send = chat.current_image

            text, image = chat.send_message(user_input, image_to_send)

            if text:
                print(f"\nGemini: {text}")

            if image:
                # Auto-save
                path = chat.save_image()
                print(f"\n[Image generated: {path}]")

        except Exception as e:
            print(f"\nError: {e}")


if __name__ == "__main__":
    main()
