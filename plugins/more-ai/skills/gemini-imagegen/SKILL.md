---
name: gemini-imagegen
description: Generate and edit images using Google's Nano Banana 3, with a Gemini or OpenRouter key. Use this skill when creating images from text prompts, editing existing images, applying style transfers, generating logos with text, creating stickers, product mockups, or any image generation/manipulation task. Supports text-to-image, image editing, transparent backgrounds, splitting a flat image into layers, multi-turn refinement, and composition from multiple reference images.
---

# Gemini Image Generation (Nano Banana 3)

Generate and edit images using Google's Gemini API. The default model is Nano Banana 3 (`gemini-nano-banana-3`, released December 8, 2026). It has no free tier: the API key's project needs billing or prepaid credit.

## Providers

The generate, edit and compose scripts run on either key:

| `--provider` | Key | Notes |
|---|---|---|
| `google` | `GEMINI_API_KEY` | Google's API directly |
| `openrouter` | `OPENROUTER_API_KEY` | Same model and price through OpenRouter |
| `auto` (default) | whichever is set | Google when both are set |

If Google returns `402 ... credits are depleted`, rerun the same command with `--provider openrouter`. `multi_turn_chat.py` is Google-only.

## Before You Start

1. Check if `GEMINI_API_KEY` or `OPENROUTER_API_KEY` is set in the environment. If neither is present, ask the user to configure one:
   - Get a Gemini API key from https://aistudio.google.com/apikey
   - In Claude Desktop, click the gear icon next to the "Local" dropdown
   - Add `GEMINI_API_KEY=your_key_here` in the Environment variables dialog
   - Click "Save changes"

2. Use the venv Python for all script invocations. The scripts require Python 3.10+ with `google-genai` and `Pillow`:

```bash
SCRIPTS_DIR="${CLAUDE_PLUGIN_ROOT}/skills/gemini-imagegen/scripts"
PYTHON="${SCRIPTS_DIR}/.venv/bin/python3"
```

If the venv doesn't exist yet, create it:
```bash
python3.12 -m venv "${SCRIPTS_DIR}/.venv"
"${SCRIPTS_DIR}/.venv/bin/pip" install -U "google-genai>=3.8" Pillow
```

If a script fails on an unknown `background` field, the venv predates Nano Banana 3: rerun the `pip install -U` line.

## Scripts

Use these scripts for all image generation tasks. Always invoke with `$PYTHON` (the venv python from above):

### generate_image.py - Create images from text
**Use when:** User wants to create a new image from a text description

```bash
$PYTHON "${SCRIPTS_DIR}/generate_image.py" "prompt" output.png [--model MODEL] [--aspect RATIO] [--size SIZE] [--background BACKGROUND] [--provider PROVIDER]

# Transparent background (RGBA PNG)
$PYTHON "${SCRIPTS_DIR}/generate_image.py" "Sticker of a smiling sun" sun.png --background transparent
```

### edit_image.py - Modify existing images
**Use when:** User wants to edit or transform an existing image

```bash
$PYTHON "${SCRIPTS_DIR}/edit_image.py" input.png "instruction" output.png [--model MODEL] [--aspect RATIO] [--size SIZE] [--background BACKGROUND] [--thinking LEVEL] [--provider PROVIDER]

# Cut one object out onto a transparent background
$PYTHON "${SCRIPTS_DIR}/edit_image.py" desk.png "Segment and extract only the mug onto a transparent background. Keep its original position on the canvas." mug.png --background transparent

# Split a flat image into layers
$PYTHON "${SCRIPTS_DIR}/edit_image.py" poster.png "Decompose this image into 4 separate full-canvas registered layers: (1) the inpainted background with everything else removed, (2) the coffee cup, (3) the headline text, (4) the schedule table. Do not re-centre, enlarge or crop any layer." layer.png --aspect 1:1 --thinking high
```

### Layer splits

A layer split is an edit whose instruction lists each layer, 3 to 6 per request. The images come back in stacking order and are saved as `layer.png` (the background, with the foreground painted out), then `layer_1.png`, `layer_2.png` and so on, each a full-canvas transparent PNG.

- Save to a `.png` path, pass `--aspect` to match the source, and use `--thinking high` for dense images.
- Leave `--background` unset. `transparent` would make the background layer transparent too.
- A split can take several minutes.
- The layers are pictures, not editable text. To change the words on a layer, regenerate that layer or render the text yourself.
- The background layer is redrawn across the whole frame, so check it against the source before relying on it.
- A layer can come back resized or moved despite the instruction. Stack the layers over the background and compare with the source before using them; rerun if one is off.

### compose_images.py - Combine multiple images
**Use when:** User wants to merge elements from multiple images (up to 14)

```bash
$PYTHON "${SCRIPTS_DIR}/compose_images.py" "instruction" output.png image1.png [image2.png ...] [--model MODEL] [--aspect RATIO] [--size SIZE] [--provider PROVIDER]
```

### multi_turn_chat.py - Iterative refinement
**Use when:** User wants to refine an image through multiple rounds of feedback

```bash
$PYTHON "${SCRIPTS_DIR}/multi_turn_chat.py" [--model MODEL] [--output-dir DIR]
```

## Script Options

| Option | Values |
|--------|--------|
| `--model` | `gemini-nano-banana-3` (default), `gemini-3-pro-image` (Nano Banana Pro, fallback) |
| `--aspect` | 1:1, 1:4, 1:8, 2:3, 3:2, 3:4, 4:1, 4:3, 4:5, 5:4, 8:1, 9:16, 16:9, 21:9 |
| `--size` | 1K (default), 2K, 4K, 8K (Nano Banana 3 only) |
| `--background` | `auto`, `transparent` (RGBA PNG), `opaque`. Nano Banana 3 only. generate and edit |
| `--thinking` | `minimal`, `medium`, `high`. Edit only |
| `--provider` | `auto` (default), `google`, `openrouter`. generate, edit and compose |

**Model selection:** Use `gemini-nano-banana-3`. Fall back to `gemini-3-pro-image` only if a result is unsatisfactory; it has no transparency, layers or 8K.

Cost per image on Nano Banana 3: about $0.034 at 1K, $0.05 at 2K, $0.11 at 4K, $0.34 at 8K.

### remove_bg.py - Remove image backgrounds
**Use when:** User wants to remove the background from an image (uses macOS Shortcuts)

```bash
$PYTHON "${SCRIPTS_DIR}/remove_bg.py" input.jpg [output.png]
```

If no output path is given, saves to `input_nobg.png` in the same folder. Requires a one-time setup of a macOS Shortcut named "Remove Background" — the script will print setup instructions if the shortcut is missing.

## Prompting Tips

Write prompts like Midjourney experts - be detailed and specific:

- **Photorealistic:** Include camera details (lens, lighting, angle, mood)
  > "A photorealistic close-up portrait, 85mm lens, soft golden hour light, shallow depth of field"
- **Stylized art:** Specify style, outlines, shading explicitly
  > "A kawaii-style sticker of a happy red panda, bold outlines, cel-shading, white background"
- **Text in images:** Put the exact words in quotes, be explicit about font and placement
  > "Logo with text 'Daily Grind' in clean sans-serif, black and white, coffee bean motif"
- **Product mockups:** Describe lighting setup and surface
  > "Studio-lit product photo on polished concrete, three-point softbox setup, 45-degree angle"
- **Exact colours:** Give hex codes in the prompt
  > "Change only the mug to solid #E4572E. Keep everything else the same."
- **Transparent output:** Use `--background transparent` and do not describe a background (no "white background", no "checkerboard") in the prompt
