import pytest

from forge.character_conversion.oral_clearance import measure_clearance
from forge.character_conversion.oral_fit import SCHEMA, verify_clearance


def _quad(x0, x1, z):
    return [[x0, -1, z], [x1, -1, z], [x1, 1, z], [x0, 1, z]]


def test_clearance_distinguishes_skin_clip_from_teeth_behind_lips():
    body = {"vertices": _quad(-2, -.5, 0) + _quad(.5, 2, 0) + _quad(-.5, .5, -1),
            "facets": [[0, 0, 1, 2, 3], [0, 4, 5, 6, 7], [1, 8, 9, 10, 11]],
            "materials": ["Head", "Mouth Cavity"]}
    oral = {"vertices": _quad(-1, 1, .2) + _quad(-.2, .2, -.8),
            "facets": [[1, 0, 1, 2, 3], [0, 4, 5, 6, 7]], "materials": ["Mouth", "Teeth"]}
    before = measure_clearance(body, oral)
    assert before["0"]["overlap_mm2"] > 0
    assert before["0"]["teeth_in_opening_mm2"] > 0
    for v in oral["vertices"][:4]:
        v[2] = -.2
    corrected = measure_clearance(body, oral)
    assert corrected["0"]["overlap_mm2"] == 0
    assert corrected["0"]["teeth_in_opening_mm2"] == before["0"]["teeth_in_opening_mm2"]
    assert measure_clearance(body, oral) == corrected


def approved_review(*presets):
    def cases(angles):
        return {str(angle): {yaw: {"overlap_mm2": 0, "teeth_in_opening_mm2": 5 if angle else 0}
                             for yaw in ("0", "-25", "25")} for angle in angles}

    poses = {name: cases((0, 10, 20, 30)) for name in (*presets, "shared_full")}
    poses["neutral"] = cases((0, 20))
    return {"schema": SCHEMA, "subdivision": 1, "shared_full_error_mm": 0, "neutral_error_mm": 0,
            "poses": poses}


@pytest.mark.parametrize("defect", ["missing_view", "hidden_teeth", "overlap", "shared_dials", "stock"])
def test_clearance_requires_all_poses_and_intact_open_teeth(defect):
    fit = approved_review("preset.full", "preset.half")
    verify_clearance(fit, ("preset.full", "preset.half"))
    pose = fit["poses"]["preset.full"]["30"]
    if defect == "missing_view":
        del pose["25"]
    elif defect == "hidden_teeth":
        pose["0"]["teeth_in_opening_mm2"] = 0
    elif defect == "overlap":
        pose["-25"]["overlap_mm2"] = 1
    elif defect == "shared_dials":
        fit["shared_full_error_mm"] = .01
    else:
        fit["neutral_error_mm"] = .01
    with pytest.raises(ValueError):
        verify_clearance(fit, ("preset.full", "preset.half"))
