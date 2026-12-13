---
name: tutorial-to-booklet
description: Turn an HTML tutorial (a course chapter, an explorable, any illustrated web page with JavaScript playables, quizzes or interactive diagrams) into a properly laid-out book as a print-ready PDF - an A5 folded booklet, a plain A4, or both, whichever the user picks - with each playable captured as a sequence of frames. Use whenever the user wants to print a tutorial or chapter, read it on paper, "make a booklet", "make this a PDF I can print", "turn chapter N into a book", or asks for the next chapter after an earlier booklet. Also use when revising a booklet made this way.
---

# Tutorial to booklet

A web tutorial is built for a screen: it scrolls, its sections change colour, and its best parts are games you play. A booklet is read with a pen in hand and nothing to click. This skill is how to carry the first into the second without losing what made it good.

It comes from one real run, an illustrated economics chapter with nine playables, and every rule below is something its reader said once they held the printed booklet. `example/` has that run's code. Read `example/README.md` before writing your own.

Needs Python with `playwright` (and its Chromium), `beautifulsoup4`, `lxml`, `pypdf` and `Pillow`, plus poppler's `pdftoppm` and `pdftotext`.

## What you deliver

Ask the user which they want before building anything: the A5 booklet, the plain A4, or both. Build only what they pick. If they cannot decide, a screen will not settle size, so offer to make both and show them side by side.

| | A5 booklet | Plain A4 |
|---|---|---|
| Page | 148 × 210 mm, page count padded to a multiple of 4 | 210 × 297 mm |
| What you hold | A4 sheets printed both sides, folded and stapled on the fold | Full sheets, clipped or corner-stapled |
| Body text | about 9.7pt | about 11.4pt |

Plus, for the A5: the print files (sheet fronts and backs) and the table of which pages sit on which sheet.

Building the PDFs never sends anything to a printer. Printing happens only when the user says so, and follows section 8, which was paid for with 13 wasted sheets.

## 1. Set up and read

Work in a fresh folder, with the tutorial copied to `src/` (the HTML, its CSS, JS, fonts and images, so nothing depends on the original staying put). Read the page, its stylesheet and its script in full. List:

- every playable, quiz and interactive diagram, and what each one teaches;
- which sections have coloured or dark backgrounds, and the exact palette and fonts;
- things that only exist on a screen: sticky widgets, progress markers, "swipe" hints, collapsed footers.

Then tell the user the plan in a short table (playable → what it becomes on paper) before building. They do not need to approve each game path; pick the paths that show the lesson and say which you picked.

Do not promise a page count before the first build. The first guess in the original run was 25 to 30 A4 pages and it came to 47; frames take more room than they seem to.

## 2. Capture the playables

Drive each one in a real browser (Playwright, Chromium) to the states that teach something, and save a picture of each state plus the words the game says at that point. `example/capture.py` shows the pattern: inject a stylesheet, set inputs and click through the page's own handlers, screenshot the playable's element, and write a `meta.json` of labels and text.

- **Capture at the width that will be printed** (once for each format, if making both): about 740 CSS px wide for A5 and 920 for A4, at `device_scale_factor=3`. Same pixels shrunk into A5 make the text inside a frame unreadable; at these widths it lands near 7.5pt in A5 and 9pt in A4.
- **Freeze the page**: `transition:none; animation:none` on everything and `reduced_motion="reduce"`, or frames catch things mid-move.
- **Take the controls out of the picture.** Hide buttons, slider tracks and reset links before the screenshot. A drawn button on paper invites a press that cannot happen. Keep the values the controls showed, as plain labels.
- **Hide the game's own speech line** and print its text as type under the frame instead, so it is set in the book's fonts at a readable size.
- **Pick states, not every state.** A slider game is usually 4 to 6 frames: the start, each move that changes the answer, the surprising case. A game with a path (a simulation over years) is one deliberate path that ends where the lesson is; if two endings teach different things, show both.
- **Quizzes and click-to-reveal** do not need pictures. Read the questions, options, right answer and explanation out of the DOM (click through to make the page reveal them) and typeset them as a pen quiz.
- **Diagrams you explore by clicking** (a map with arrows): take the SVG itself, print it large (turned sideways on its own page if it is wide), put the questions before it and the key after. A second copy with the labels blanked, to fill in by pen, is a good use of a page.

Look at the captures as contact sheets before laying anything out.

## 3. Rewrite for paper

This is where the first printed copy failed. Its reader's words: "you are describing, like, 'In the game you could knock…', but that's not useful here. What is the reader supposed to do with that information? … The reader cannot drag it."

The book must read as if it was always a book.

- **No instruction a reader cannot follow.** Drag, press, click, tap, try, start over, slide, hover: all gone, from captions and from body text.
- **No mention that this was once a game or a screen.** No "in the game", no "on screen", no note explaining what the frames are.
- **Each frame gets two lines.** Above it, the move, as a plain statement of what is supposed: "Take 50 per cent instead." "Suppose you wait a year." "Now foreigners tax your crates." Below it, what happened, in the game's own words with any trailing instruction ("Now drag your share to nothing") cut off.
- **A prediction the game asked for** ("what do you think happens?") becomes tick boxes, with the answer in the next frame.
- **Quizzes become pen quizzes**: boxes to tick, answers over the page (`break-before: page`), so they cannot be seen while answering.
- **Leave the author's prose alone otherwise.** Change only lines that break on paper, and keep a list of every change to report.

Then check by machine as well as by eye:

```bash
pdftotext out/<name>-a5.pdf - | grep -n -i -E "drag|click|tap |press |slider|swipe|scroll|hover|button|on screen|in the game|start over|try "
```

Read each hit; "the world's press" is fine, "press the button" is not.

## 4. Lay it out as a book

Invoke the `frontend-design` skill for the layout itself. Use the tutorial's own fonts, palette and illustrations; the booklet should look like the same piece of work. Write one `build.py` that takes `a5` or `a4`, one `book.css` with the sizes as parameters, and render with Chromium's `page.pdf(prefer_css_page_size=True, print_background=True)` after `document.fonts.ready`. `example/build.py` and `example/book.css` are the working pattern, including the starting sizes for both formats.

What a book has that the page did not:

- **A cover** with the title and the hero picture, no page number.
- **Contents with real page numbers.** Render twice: the first pass carries an invisible marker at each heading, read the markers' pages back out of the PDF, and the second pass prints them.
- **Page numbers**, and mirrored margins in the A5 (wider on the inside for the fold; `@page :left` / `:right`).
- **Source notes at the back**, where the web page had a collapsed footer. They are the first thing to cut if the count is just over a sheet boundary; say so and let the user choose.
- **Nothing split that should stay whole**: `break-inside: avoid` on each frame with its two lines, on figures and on quiz rows; `break-after: avoid` on headings.

### Pictures are shown whole

Every picture appears in full: the whole drawing, every edge, nothing trimmed to fill a box. A cut-off picture loses the very thing it was drawn to show. On the first booklets the cover cropped a wide drawing to fill a tall page and cut off the man with the wheelbarrow, its whole point.

- Set a picture's width and let its height follow (`height: auto`). Never give a picture a fixed height or `aspect-ratio`, and never use `object-fit: cover`, `background-size: cover`, an SVG `slice`, `overflow: hidden` around a picture, or a width over 100% that pushes it off the page.
- If a picture does not suit its space, change the layout around it, never the picture: run it full width above or below the text, give it a page of its own, put two side by side at their own shapes. A wide picture on a tall cover goes across the lower part of the page at its own shape, with the title set in the empty space above and the page background matched to the picture's sky, so the two join.
- Home printers cannot print the outer 3 to 5 mm of a sheet, so a picture that runs to the paper's edge is cut on paper even when the PDF looks whole. Keep pictures at least 6 mm inside every outer edge. The edge at the fold is not an outer edge.
- `scripts/check_crops.py` measures how much of every picture reaches the page. It must report nothing for every format before you show the user a proof.

### Colour

The first printed copy was all white to save ink, and its reader missed the colour: the coloured sections "really added variety to the reading experience". So keep the web page's rhythm.

- Each section that was coloured on the web sits on a **light tint** of that colour, with a **solid band** in the full colour behind its heading, title in white.
- **Colour runs to the edge of the page.** A tint that stops at the text block leaves white margins, which "looks weird". Chromium cannot paint the page margin, so lay the tint inside the text area and run `scripts/bleed.py` on the PDF afterwards; its docstring lists the three things the CSS must do for it to find the colour.
- **Keep solid ink to bands and small blocks.** A fully solid page on plain paper goes wavy and shows through, and wavy paper is what jams the second pass. One dark panel inside a page is fine; a dark page is not.
- Do not trade the reading experience for ink without asking. On an ink-tank printer, light tints across half a booklet cost very little. If cost matters, estimate it from the ink price and say that it is an estimate.
- Most home printers cannot print the outer 3 to 5 mm of a sheet, so a thin white frame remains around each spread. Say so once; it is not a bug in the file.

### Length

The A5 goes on sheets of four pages, and a stapled booklet gets hard past about 15 sheets (60 pages). If the first build is long, look at where the space goes before shrinking type: oversized frames, a frame that does not earn its place, headings stranded at the foot of a page. The original went from 62 pages to 54 by tightening the frames alone, with the type untouched.

## 5. Look at every page

```bash
python3 <this skill's folder>/scripts/preview.py out/<name>-a5.pdf /tmp/pv-a5
```

Read every contact sheet, then zoom on the pages that carry frames, the map or diagram, and the quiz answers. Things that went wrong before: a picture with part of it cut off, a heading alone at the bottom of a page, a long word overflowing a narrow column, a stray rule where an empty element still had a border, answers visible on the same spread as their questions. Each fix can move page breaks, so look again after it.

If you are making both, the A4 is not a scaled A5. It has room for side-by-side layouts and wider frames, and its own things break. Check each as carefully as the other, and rebuild one whenever the other changes, so the two proofs never disagree.

## 6. Finish the files

Run the lines for the format you are making.

```bash
S=<this skill's folder>/scripts
python3 $S/check_crops.py book-a5.html --text-width 120 --text-height 183   # must report 0 pictures cut; text area of the A5
python3 $S/check_crops.py book-a4.html --text-width 170 --text-height 254   # and of the A4, if you made it
python3 $S/bleed.py out/<name>-a5.pdf out/<name>-a5-final.pdf --margins 12,15,16,12 --colour green=#e1f3e9/#12a561 ...
python3 $S/bleed.py out/<name>-a4.pdf out/<name>-a4-final.pdf --margins 20,23,20,20 --max-band 45 --colour ...
python3 $S/preview.py out/<name>-a5-final.pdf /tmp/pv-a5      # look again: bleed is a guess from pixels
python3 $S/booklet_sides.py out/<name>-a5-final.pdf out/print  # pads to a multiple of 4, fronts, backs, test-sheet files, sheets.md
python3 $S/size_compare.py out/<name>-a4-final.pdf 5 out/<name>-a5-final.pdf 4 out/size-comparison.png   # only if you made both
```

`bleed.py` judges from rendered pixels, so check its output: a heading band taller than `--max-band` stays at text width (raise it for the A4's larger headings), and a picture that happens to hold a wide strip of a tint colour can be mistaken for a section.

Keep each version the user has seen or printed under its own name (`-v1-printed`, `-v2`) and never overwrite one.

## 7. Hand over

Share the proof (and the size comparison image, if you made both). Give the user:

- a table: pages, sheets of paper, body text size, text size inside the frames;
- where it gets small. In A5 the story text is normal paperback size; the frames and any map labels are the tight part. Say the real point sizes;
- what the stapling needs at this sheet count;
- every wording change, and which lines you wrote yourself (the frame labels), since those deserve the most suspicious read;
- what you did not check (a line-by-line proofread, the tutorial's facts);
- that nothing has printed, and that you can print one sample sheet to hold.

## 8. Printing the booklet

Only when the user asks. `lp` returning success means the printer took the file, not that a page came out, so ask what came out after every job.

If your own notes (a `CLAUDE.md`, a memory file) already describe this printer, follow them over anything here. Otherwise find out three things before risking a whole booklet, because each one has spoiled real sheets:

1. **Does it turn a sideways page to fit?** Many do not, and crop it. The files from `booklet_sides.py` are upright A4 with the rotation done inside the PDF, so send them as they are.
2. **In what order do pages of one job come out?** Some drivers print the last page first (`grep OutputOrder /etc/cups/ppd/<printer>.ppd`). A one-page job has nothing to reverse, so a one-page test tells you nothing about order and can mislead you badly: in the original run a one-page test landed on the last sheet, was read as "the stack feeds backwards", and the hand-reversed backs then put every back on the wrong sheet.
3. **Which sheet of a reloaded pile feeds first, and which way up?**

With no automatic double-sided, the method is: fronts as one job in sheet order 1…N; the user lifts the pile from the output tray without reordering it and reloads it blank side to print, the edge that came out first leading; backs as one job in the same order 1…N. Never reorder the backs by hand to correct for something you inferred.

Prove it before the full run. Print `gate-fronts.pdf`, have the pile flipped and reloaded, print `gate-backs.pdf`: two sheets, both sides, as real two-page jobs on plain paper. Ask for the four page numbers on each sheet and whether the back is upright when the sheet is turned like a book page, and compare with `sheets.md`. If they match, those two sheets are keepers and `rest-fronts.pdf` and `rest-backs.pdf` follow the same way. If they do not, stop and find the cause before sending anything else; a different printer may need the backs turned the other way or the pile reloaded differently, and two sheets is the cheap place to learn that.

Say the flip steps in full every time, wait to hear the pile is loaded before sending backs, and warn that a curled pile should be flattened first. Paste `sheets.md` so any sheet can be checked by its page numbers. To assemble: sheet 1 cover side down, the rest stacked on it in order with lower page numbers facing up, fold, then staple along the fold with the stapler opened flat over cardboard and bend the legs in by hand.
