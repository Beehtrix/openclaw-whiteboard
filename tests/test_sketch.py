"""Regression tests for hand-drawn shape conversion."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from elements import rectangle, text  # noqa: E402
from sketch import classify_sketch, sketch_to_shape_element  # noqa: E402


def test_diamond_sketch_emits_native_diamond():
    points = [[20, 0], [30, 10], [40, 20], [30, 30],
              [20, 40], [10, 30], [0, 20], [10, 10]]
    shape = classify_sketch(points)
    assert shape == "diamond"
    [box] = sketch_to_shape_element(
        {"id": "test-sketch", "points": points}, shape, rectangle, text,
    )
    assert box["type"] == "diamond"
    assert box["roundness"] is None
    assert (box["x"], box["y"], box["width"], box["height"]) == (0, 0, 40, 40)
