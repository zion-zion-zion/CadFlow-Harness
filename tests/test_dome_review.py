"""Review distinguishes design intent from a visually similar proxy."""
from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from backend.cad_review import _check_dome_profile
from backend.cad_runner import _rotational_bands


def _bands(kind: str = "Cone", *, separate_axes: bool = False) -> dict:
    faces = []
    for i in range(8):
        faces.append({
            "area": 10.0,
            "surface": {
                "type": kind, "axis": [0, 0, (-1)**i],
                "location": [i if separate_axes else 7, 1, i],
                "semi_angle": 0.1 * (i + 1), "radius": i + 5, "major_radius": i + 5,
            },
            "uv_bounds": [0, math.tau, 0, 1],
        })
    return {"rotational_bands": _rotational_bands(SimpleNamespace(faces=faces))}


@pytest.mark.parametrize("count", [1, 18])
@pytest.mark.parametrize("kind", ["Cone", "Cylinder", "Torus"])
def test_review_blocks_annular_proxy_even_as_one_solid(count: int, kind: str) -> None:
    metrics = {**_bands(kind), "solid_count": count}
    for request in ("建模一个半圆锅盖", "半球壳，不要分段", "A domed lid with handle"):
        findings = _check_dome_profile(request, metrics)
        assert len(findings) == 1
        assert findings[0].severity == "blocking"
        assert findings[0].evidence["full_faces"] == 8


def test_review_preserves_intentional_steps_other_parts_and_true_domes() -> None:
    assert not _check_dome_profile("车削阶梯轴", _bands())
    assert not _check_dome_profile("做一个分层拼装的半球", _bands())
    assert not _check_dome_profile("A faceted dome", _bands())
    assert not _check_dome_profile("半圆锅盖", _bands(separate_axes=True))
    assert not _check_dome_profile("A dome", {"rotational_bands": None})
    handle = _bands()
    handle["rotational_bands"]["area_fraction"] = 0.03
    assert not _check_dome_profile("半球锅盖带把手", handle)
