from copy import deepcopy

import pytest

from forge.character_conversion.reviewed_body_rig import (REQUIRED_BONES, SCHEMA, body_rig_document,
                                                          stock_body_bones)


def _node(name, parent, kind="bone"):
    return {"id": name, "name": name, "type": kind, "parent": "#" + parent}


def _stock():
    return {"node_library": [
        _node("Genesis9", "", "figure"),
        *[_node(name, "Genesis9") for name in sorted(REQUIRED_BONES)],
        _node("lowerjaw", "head"), _node("l_eye", "head"), _node("r_eye", "head"),
        _node("tongue01", "lowerjaw"),
    ]}


def _fit():
    pose = dict(joint_error_mm=.002, posed_mesh_error_mm=.01)
    return {
        "schema": SCHEMA, "drivers": {"foundation": {name: [[0, 1, 0], [0, 2, 0]]
                                                    for name in REQUIRED_BONES}},
        "metrics": dict(neutral_error_mm=0, jaw_error_mm=0, shared_full_error_mm=0, rest_mesh_error_mm=0,
                        poses={"preset.full": pose.copy(), "shared_full": pose.copy()}),
    }


def _compile(fit):
    return body_rig_document(fit, _stock(), {
        "foundation": ("Example00112233445566778899", "data/Daz 3D/G9/Example.dsf"),
    }, "Example", "Female", ("preset.full",))


def test_reviewed_body_rig_uses_shared_dials_and_excludes_all_face_descendants():
    assert stock_body_bones(_stock()).keys() == REQUIRED_BONES
    path, doc, bones = _compile(_fit())
    driver, = doc["modifier_library"]
    assert path.endswith("ExampleBodyRig.dsf") and bones == len(REQUIRED_BONES)
    assert driver["channel"]["visible"] is False
    assert driver["channel"]["auto_follow"] is False
    assert not driver.get("morph")
    assert len(driver["formulas"]) == 2 * len(REQUIRED_BONES)
    for formula in driver["formulas"]:
        assert formula["output"].split(":")[0] in REQUIRED_BONES
        assert formula["operations"][0]["url"].endswith("#Example00112233445566778899?value")


@pytest.mark.parametrize("defect", ["jaw", "unknown", "bad_pose", "stock_moved", "missing_pose"])
def test_rig_record_rejects_bad_state_or_unreviewed_face_link(defect):
    fit = deepcopy(_fit())
    if defect == "jaw":
        fit["drivers"]["foundation"]["lowerjaw"] = [[0, 1, 0], [0, 1, 0]]
    elif defect == "unknown":
        fit["drivers"]["unrelated"] = {}
    elif defect == "bad_pose":
        fit["metrics"]["poses"]["preset.full"]["posed_mesh_error_mm"] = 1
    elif defect == "stock_moved":
        fit["metrics"]["neutral_error_mm"] = .1
    else:
        del fit["metrics"]["poses"]["preset.full"]
    with pytest.raises((ValueError, KeyError)):
        _compile(fit)
