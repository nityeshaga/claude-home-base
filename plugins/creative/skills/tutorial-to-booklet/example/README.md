# The worked example

These three files made the first booklet: one chapter of an illustrated economics course, with five games, two quizzes and a clickable map. They are written against that one page's markup, and its source is not included, so they will not run here. Read them for the pattern, then write your own `capture.py`, `build.py` and `book.css` in the new work folder.

They expect to sit beside `src/` (the tutorial), and write `shots/<fmt>/` and `out/`.

```bash
python3 capture.py a5 740 && python3 capture.py a4 920   # frames, at each format's printed width
NONOTES=1 python3 build.py a5 && NONOTES=1 python3 build.py a4
```

## capture.py

- `CSS`: fixes the playable's width, hides the speech line, the buttons and the slider tracks, and stops all motion.
- `HELP`: small functions injected into the page (`setv` sets a slider and fires its input event, `clk` clicks, `say` reads the game's current line). Game-specific helpers follow, such as `lockMin` and `fill`, which play a sensible strategy so a path is reproducible.
- `shot(name, element_id, label)`: screenshots one playable and records its label and words in `meta.json`.
- The quiz, the cases and the map are not photographed. Their text and SVG are read out of the page into `meta.json`.

## build.py

- `P`: every size that differs between A5 and A4, in one place. These are good starting values.
- `PAPER`: the captions as rewritten for paper, one `(move, result)` pair per frame. The assert checks each rewritten result still begins like the game's real line, so a caption cannot drift onto the wrong frame after a recapture.
- `plate()`: a run of frames, each with its numbered move above and result below.
- `tokyo()`, `cases()`: pen quizzes, with the answers in a block that starts a new page.
- `mapblock()`: the diagram turned sideways on its own page, a blank-label copy, then the key.
- The main loop copies each `<section>` from the source, keeps its colour kind as a class, and swaps each playable for its paper version.
- `render()` runs twice. Pass one leaves `@@n@@` markers at headings; their pages are read back with pypdf and pass two prints the contents page.

## book.css

`{{name}}` slots are filled from `P`. The block under `/* colour */` at the end is the tint-and-band scheme that `scripts/bleed.py` then carries to the page edges; it replaced the all-white first version.
