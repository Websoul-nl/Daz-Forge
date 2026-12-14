from copy import deepcopy

import pytest

from forge.character_conversion.product_rig import joint_formulas


def calibration():
    keys = ("l_shin", "r_shin", "l_foot", "r_foot", "l_eye", "r_eye", "lowerjaw")
    before = {name: {"asset": name, "Origin": [0, 3, 0], "End": [0, 4, 0], "world": [0, 12, 0]}
              for name in keys}
    fitted = deepcopy(before)
    fitted["l_shin"]["Origin"][1] = 4
    fitted["l_eye"]["Origin"][0] = 0.25
    fitted["l_eye"]["End"][0] = 0.25
    fitted["l_eye"]["world"][0] = 0.25
    donor = {"lEye": {"world": [0.75, 12, 0]}, "lowerJaw": {"world": [30, 12, 0]}}
    return {"before": before, "fitted": fitted, "source": donor}, set(keys)


def test_joint_fit_uses_evaluated_baseline_and_source_face_residual():
    measured, stock = calibration()
    formulas, affected, face = joint_formulas(measured, "ExampleCharacter", stock)
    assert affected == {"l_shin", "l_eye"}
    assert face == {"l_eye": "source-matched", "r_eye": "native-fit-only: original actor unavailable",
                    "lowerjaw": "native-fit-only: source alignment exceeds 25 mm"}
    assert {row["output"].split("#")[1]: row["operations"][1]["val"] for row in formulas} == {
        "l_shin?center_point/y": 1, "l_eye?center_point/x": .75, "l_eye?end_point/x": .75,
    }
    assert all(row["operations"][0]["url"] == "Genesis9:#ExampleCharacter?value" for row in formulas)


def test_joint_fit_rejects_nonfinite_or_excessive_offsets():
    measured, stock = calibration()
    for bad in (float("nan"), 33):
        measured["fitted"]["l_shin"]["Origin"][1] = bad
        with pytest.raises(ValueError, match="Invalid joint displacement"):
            joint_formulas(measured, "ExampleCharacter", stock)
