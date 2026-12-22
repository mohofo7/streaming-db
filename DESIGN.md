---
name: streaming-db
description: A database inside the picture, shown as a Swiss poster laid on the codec's 8×8 block grid.
colors:
  paper: "#f4f4f0"
  ink: "#0b0b0f"
  ultra: "#1d24d6"
  ultra-deep: "#10147e"
  on-ultra: "#ffffff"
  on-ultra-dim: "#c9cbff"
  run-well: "#16161d"
  run-dim: "#b7b7c2"
  fault-on-ultra: "#ffd1d1"
typography:
  display:
    fontFamily: "Archivo, Helvetica Neue, Arial, sans-serif"
    fontSize: "clamp(3.5rem, 5.4vw, 5rem)"
    fontWeight: 800
    lineHeight: 0.86
    letterSpacing: "-0.04em"
  headline:
    fontFamily: "Archivo, Helvetica Neue, Arial, sans-serif"
    fontSize: "clamp(2.5rem, 6vw, 5.5rem)"
    fontWeight: 700
    lineHeight: 0.92
    letterSpacing: "-0.04em"
  title:
    fontFamily: "Archivo, Helvetica Neue, Arial, sans-serif"
    fontSize: "clamp(1.25rem, 2.2vw, 1.75rem)"
    fontWeight: 600
    lineHeight: 1.1
    letterSpacing: "-0.02em"
  body:
    fontFamily: "Archivo, Helvetica Neue, Arial, sans-serif"
    fontSize: "18px"
    fontWeight: 400
    lineHeight: 1.5
    letterSpacing: "0em"
  label:
    fontFamily: "Archivo, Helvetica Neue, Arial, sans-serif"
    fontSize: "0.8125rem"
    fontWeight: 500
    lineHeight: 1.5
    letterSpacing: "0.06em"
  figure:
    fontFamily: "JetBrains Mono, ui-monospace, Menlo, monospace"
    fontSize: "clamp(1.25rem, 2.2vw, 2rem)"
    fontWeight: 500
    lineHeight: 1.1
    letterSpacing: "0em"
    fontFeature: "tnum"
  mono:
    fontFamily: "JetBrains Mono, ui-monospace, Menlo, monospace"
    fontSize: "0.9375rem"
    fontWeight: 400
    lineHeight: 1.7
    letterSpacing: "0em"
    fontFeature: "tnum"
rounded:
  none: "0px"
spacing:
  grid-half: "4px"
  grid-1: "8px"
  grid-2: "16px"
  grid-3: "24px"
  grid-4: "32px"
  grid-6: "48px"
  grid-8: "64px"
  grid-12: "96px"
components:
  action:
    backgroundColor: "{colors.ink}"
    textColor: "{colors.on-ultra}"
    typography: "{typography.title}"
    rounded: "{rounded.none}"
    padding: "24px"
  action-hover:
    backgroundColor: "{colors.paper}"
    textColor: "{colors.ink}"
  button-play:
    backgroundColor: "{colors.on-ultra}"
    textColor: "{colors.ultra}"
    rounded: "{rounded.none}"
    padding: "8px 16px"
  button-play-hover:
    backgroundColor: "{colors.paper}"
  pick:
    backgroundColor: "{colors.ultra}"
    textColor: "{colors.on-ultra}"
    rounded: "{rounded.none}"
    padding: "16px 16px 24px"
  pick-hover:
    backgroundColor: "{colors.ultra-deep}"
  pick-checked:
    backgroundColor: "{colors.on-ultra}"
    textColor: "{colors.ultra}"
  tag-original:
    backgroundColor: "{colors.ink}"
    textColor: "{colors.on-ultra}"
    typography: "{typography.label}"
    padding: "4px 8px"
  tag-data:
    backgroundColor: "{colors.on-ultra}"
    textColor: "{colors.ultra}"
    typography: "{typography.label}"
    padding: "4px 8px"
  value-well:
    backgroundColor: "{colors.on-ultra}"
    textColor: "{colors.ink}"
    padding: "12px"
  command-block:
    backgroundColor: "{colors.run-well}"
    textColor: "{colors.paper}"
    typography: "{typography.mono}"
    padding: "24px"
---

# Design System: streaming-db

## Overview

**Creative North Star: "The Codec Poster"**

The page is a Swiss International Style poster whose grid is the video codec's own 8×8 luma block. Paper white ground, near-black grotesk type set huge and tight, and one committed ultramarine field that carries a large share of the surface: the right seven columns of the hero, the whole Read section, and the footer. The mechanism is the hero, so the field is where the work happens: the wipe-compare, the record picker, the decode pipeline, the live measurements.

The world refuses the dark neon "hacker matrix" page that steganography demos usually ship. Dark appears once, as the plain ink ground of the Run section, and it carries commands in paper-colored mono, never green-on-black glow. Everything is rectangles on hard alignments; depth comes from inverting fields and 2px rules, never from shadows or rounding.

**Key Characteristics:**
- Paper, ink and one ultramarine field; no second accent.
- 12-column asymmetric grid, 5/7 split in the hero and the cost grid, 7/5 in section heads.
- Archivo at weight 800 (hero) and 700 (sections) with negative tracking for headlines; JetBrains Mono only for machine material.
- The 8px block lattice drawn at 1:1 over the ultramarine field behind the videos.
- 2px rules for every division; zero radius, zero shadow.

## Colors

A three-color poster palette: paper, ink, and a saturated ultramarine used as a field rather than an accent.

### Primary
- **Ultramarine Field** (#1d24d6): the committed field. Fills the hero compare column, the Read section and the footer; on paper it appears only as data-side figures (the "With data" column of the cost table) and the step numerals.
- **Deep Ultramarine** (#10147e): the pressed or active state inside the field: picker hover, active pipeline step, canvas backgrounds.

### Neutral
- **Paper** (#f4f4f0): page ground and the hover destination for inverted controls.
- **Ink** (#0b0b0f): all type on paper, every 2px rule (`--rule`), the video stage, the action bar and the Run section ground.
- **On-Ultra White** (#ffffff): type, rules and selected tiles on the field.
- **On-Ultra Dim** (#c9cbff): secondary text on the field (captions, notes, hex, dt labels); 5.9:1 on ultramarine.
- **Run Well** (#16161d) and **Run Dim** (#b7b7c2): the command block and fine print inside the ink Run section.
- **Fault Tint** (#ffd1d1): the failed-verdict text on the field; the only error color.

### Named Rules
**The One Field Rule.** Ultramarine is a field, never a sprinkle: it fills whole grid regions or marks the data-carrying side of a comparison. A button, link or border tinted ultramarine on paper as decoration is off-system. The one exception is the bar's main action after the hero.

**The Inversion Rule.** States invert rather than tint: on the field, selected becomes white with ultramarine text; on ink, hover becomes paper with ink text. No opacity fades, no lighter-shade hovers.

## Typography

**Display and Body Font:** Archivo (variable 100–900, self-hosted woff2), falling back to Helvetica Neue and Arial. A neutral grotesk whose weight falls with size: 800 for the hero, 700 for section headlines, 600 for titles and inline bold, 500 for labels and nav, 400 for running text.
**Mono Font:** JetBrains Mono (self-hosted), falling back to ui-monospace and Menlo, always with tabular numerals.

### Hierarchy
- **Display** (800, clamp(3.5rem, 5.4vw, 5rem), line-height 0.86, -0.04em, word-spacing 0.12em): the hero headline only; 3rem below 600px.
- **Headline** (700, clamp(2.5rem, 6vw, 5.5rem), 0.92, -0.04em, word-spacing 0.12em): one per section, followed by a 48px gap.
- **Title** (600, clamp(1.25rem, 2.2vw, 1.75rem), -0.02em): the action bar; picker keys run the same idea at 600 up to 2rem.
- **Body** (400, 18px, 1.5): running text; the lede steps up to 1.25rem at a 34ch measure, captions and notes step down to 0.875–0.9375rem.
- **Label** (500, 0.8125rem, uppercase, 0.06em): video tags, table heads, live-measure terms; pipeline step headings use the same style at 0.875rem.
- **Figure** (mono 500, clamp(1.25rem, 2.2vw, 2rem), 1.1): measured numbers in the cost table and the live strip (up to 2.5rem there).
- **Mono** (400, 0.6875–0.9375rem): hex dumps, record headers, record sizes, timecode, shell commands.

### Named Rules
**The Mono Means Measured Rule.** Monospace is reserved for bytes, hex, keys, timecode, commands and measured figures. Prose, labels and headings are always Archivo.

## Layout

A 12-column CSS grid (`repeat(12, 1fr)`) with hard asymmetric splits: hero copy 1/6 against compare 6/13; Read head 1/8 against intro 8/13; cost images 1/6 against the figures and HTTP reads 6/13. Content stops at 1200px (`--page`) while fields run full-bleed; sections have at least 32px side padding (`--gutter`) and 96px vertical padding (Read ends at 80px), each closed by a 2px ink rule. The sticky bar is paper with a 2px bottom rule. Its last link, "Read a record", is the main action: plain over the hero, a filled ultramarine button once the hero has scrolled past.

Breakpoints: at 960px every split collapses to one column, the picker and pipeline go to two columns, steps stack with their own rules, and section padding drops to 64px by 24px. At 600px the pipeline goes to one column, the display size fixes at 3rem, and the bar keeps only its last link.

### Named Rules
**The Block Grid Rule.** Every spacing is a multiple of 8px (`--grid`), the codec's block edge, written as `calc(var(--grid) * n)`. The 4px half-step is allowed only inside tags and between a label and its value; 12px (1.5 grid) is allowed for caption offsets and well padding.

## Elevation & Depth

Flat. There is no `box-shadow` anywhere. Depth is tonal and structural: the ultramarine field sits beside paper, deep ultramarine marks the active step, and the pipeline is built from cells separated by 2px gaps over a white backing so the gaps read as rules. The only texture is the block lattice: two `repeating-linear-gradient`s of 1px white lines at 9% opacity every 8px over the ultramarine compare field.

### Named Rules
**The Hard Edge Rule.** Zero radius, zero shadow, zero blur. Separation comes from 2px solid rules, 2px gaps, or a change of field.

## Shapes

Every surface is an unrounded rectangle. Borders are 2px solid (ink on paper, white on the field); the single exception is the empty record well, a 2px dashed On-Ultra Dim outline that turns solid white once a value arrives. Media keep 16:9 frames; the cost zoom renders the delta image with `image-rendering: pixelated` so blocks stay square. Directional marks (the wipe handle chevrons, the action arrow) are inline SVG paths used as CSS masks in `currentColor`, stroke width 3.

## Components

### Action Bar
A full-width ink slab that ends the compare figure: title type left, a 24px down-arrow mask right, 24px padding (16px below 600px). Hover inverts to paper with ink text over 0.4s on the house ease.

### Play Button
A small white rectangle on the field with ultramarine 600 text, 8px by 16px padding, min-width 88px, label toggling Pause/Play with `aria-pressed`. Hover goes to paper.

### Wipe Compare (signature)
Two stacked videos on an ink stage; the data video is clipped by `clip-path: inset(0 0 0 var(--pos))`. A 3px white handle carries a 40×56px white grip with ultramarine chevrons. Corner tags label each side: ink tag for Original, white tag with ultramarine text for With data. A transparent range input covers the stage for pointer and keyboard; on focus it shows a 3px white inset outline.

### Record Picker
A four-column radio group between 2px white rules, cells divided by 2px white verticals. Each cell stacks the key (Archivo 600) over its size and seconds in On-Ultra Dim mono. Hover: deep ultramarine. Checked: white tile, ultramarine text. Disabled shows a progress cursor while a read runs.

### Decode Pipeline
Four unequal columns (1.3 / 1 / 1.1 / 1.2fr) of ultramarine cells with 2px white gaps. Each step has a label heading, pixelated canvases on deep ultramarine, and a dim note. The active step shifts to deep ultramarine over 0.5s. Repaired hex bytes invert to white with ultramarine text; parity bytes get a dim underline.

### Live Measures and Cost Table
Definition lists and tables share one anatomy: uppercase label heads, 2px rules beneath each row, values in the Figure style. On paper the data-side column is ultramarine.

### Command Block
The Run section's mono block on the run well, paper text at 0.9375rem/1.7 (0.75rem below 600px), 24px padding, horizontal scroll rather than wrap.

### Focus
Every focusable element gets a 3px ultramarine outline at 3px offset; inside the field it turns white.

## Do's and Don'ts

### Do:
- **Do** put spacing on the 8px grid with `calc(var(--grid) * n)`.
- **Do** give ultramarine (#1d24d6) whole regions, and use it on paper only for the data-carrying side of a comparison.
- **Do** separate with 2px solid rules or 2px gaps.
- **Do** show state by inverting fields (white tile with ultramarine text, paper with ink text).
- **Do** set every number, byte and command in JetBrains Mono with tabular numerals.
- **Do** draw icons as inline SVG masks in `currentColor`.

### Don't:
- **Don't** round corners or add `box-shadow`, blur or glow.
- **Don't** add a second accent hue; Fault Tint (#ffd1d1) is for failed verdicts only.
- **Don't** use gradients for decoration; the only gradient is the 8px block lattice on the ultramarine field.
- **Don't** turn the ink Run section into a neon terminal: no green-on-black, no scanlines, no glow.
- **Don't** set prose, labels or headings in monospace.
- **Don't** mark sections with small uppercase kickers above headlines; a section opens with its headline.
