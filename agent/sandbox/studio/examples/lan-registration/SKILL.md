---
name: lan-registration
description: Draw a registration sheet for a selected image layer in an animation board. Use it to inspect placement, angle and the local pivot before moving a character or prop.
metadata:
  author: Cairvo
  version: 1.0.0
  runtime: cairvo-studio-python-v1
disable-model-invocation: true
---

# Registration sheet

Choose a visible image layer and a palette. Review the board aspect, ordered
rectangles and local pivots. No artwork, text, audio or account data is needed.

The output is a single 1280 × 720 PNG. The large drawing places the pieces in
board coordinates. The right detail shows the chosen part in local coordinates.
A dot identifies a pivot, not a joint or depth estimate. The frame is a guide
for checking positions, not a judgement about intentional cropping.

If the layer changes, inspect the new positions before making another sheet.
Keep the layered board for editing.
