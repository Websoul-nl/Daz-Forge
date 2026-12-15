import pytest

from forge.cancellation import OperationCancelled
from forge.character_conversion import automatic_body_rig as rig
from forge.character_conversion.product_rig import install_joint_formulas
from forge.character_conversion.shape_controls import _controller
from forge.material_converter.pbr_presets import read_dson
from test_preset_shapes import write
from test_reviewed_body_rig import _stock


def test_primary_rig_uses_packaged_morph_folder(tmp_path, monkeypatch):
    folder = rig.G9_GEOMETRY.parent / "Morphs/Daz Forge/Example G9"
    details = {"primary_morphs": [
        {"region": region, "target_id": region, "file": (folder / f"{region}.dsf").as_posix()}
        for region in ("Head", "Body")
    ]}
    monkeypatch.setattr(rig, "_integrate", lambda content, details, library, title, *_args, **_kwargs:
                        details.update(captured_title=title))
    rig.integrate_primary_body_rig(tmp_path, details, tmp_path, "Female", lambda _: None)
    assert details["captured_title"] == "Example G9"


def test_actor_keeps_face_fit_without_adding_body_links_twice(tmp_path):
    content, library = tmp_path / "out", tmp_path / "stock"
    stock = _stock()
    write(library / rig.G9_GEOMETRY, stock)
    folder = rig.G9_GEOMETRY.parent / "Morphs/Daz Forge/Probe"
    path = (folder / "Master.dsf").as_posix()
    write(content / path, _controller(path, "Master", "Probe", [], "Female"))
    details = {
        "master_morph": {"target_id": "Master"},
        "primary_morphs": [{"file": (folder / "Body.dsf").as_posix()}],
        "body_rig": {"status": "linked"},
    }

    def joints(displacement):
        return {node["id"]: {"asset": node["id"], "Origin": [0, displacement, 0],
                             "End": [0, 0, 0]} for node in stock["node_library"] if node["type"] == "bone"}

    report = install_joint_formulas(content, details, library, {"before": joints(0), "fitted": joints(.01)})
    control, = read_dson(content / path)["modifier_library"]
    assert report["status"] == "linked"
    assert set(report["face"]) == {"lowerjaw", "l_eye", "r_eye"}
    assert {formula["output"].split(":")[0] for formula in control["formulas"]} == {
        "lowerjaw", "l_eye", "r_eye", "tongue01",
    }


@pytest.mark.parametrize("failure", [None, "face", "posed", "cancel"])
def test_native_fit_verifies_mixed_controls_before_including_rig(tmp_path, monkeypatch, failure):
    content, library = tmp_path / "out", tmp_path / "stock"
    stock = _stock()
    write(library / rig.G9_GEOMETRY, stock)
    body = rig.stock_body_bones(stock)
    morph = rig.G9_GEOMETRY.parent / "Morphs/Daz Forge/Probe"
    dials = {name: (name, (morph / f"{name}.dsf").as_posix()) for name in ("Head", "Body")}
    write(content / dials["Body"][1], {})
    asset = content / morph / "ProbeBodyRig.dsf"
    samples = [(part, rig._state("sample." + ".".join(part), dict.fromkeys(part, 1), mesh=False))
               for part in rig._terms(tuple(dials))]
    checks = [
        rig._state("neutral", {}, fit=False),
        rig._state("half", {"Head": .5, "Body": .5}),
        rig._state("full", {"Head": 1, "Body": 1}),
    ]

    def row(joints, mm=0):
        return {name: {"asset": name, "Origin": [0, joints if name in body else mm, 0],
                       "End": [0, 0, 0]} for name in ("lowerjaw", *body)}

    def capture(work, _content, _library, _bones, states, *, fit, **_):
        if not fit:
            doc, gate = read_dson(asset)["modifier_library"]
            assert not doc["channel"]["auto_follow"]
            combinations = [link for link in doc["formulas"] if f"#{gate['id']}?" in link["operations"][0]["url"]]
            assert len(combinations) == len(body)
            assert gate["formulas"][1]["stage"] == "mult"
            assert all(link["operations"][1]["val"] == .5 for link in combinations)
            if failure == "cancel":
                raise OperationCancelled()
        result = {}
        for state in states:
            h, b = (state["values"].get(name, 0) for name in ("Head", "Body"))
            amount = h + b + h * b * .5
            moved = [[0, 0, amount * .1]]
            result[state["name"]] = dict(before=row(0) if fit else row(amount, .01 if failure == "face" else 0),
                                         fitted=row(amount), rotations=[-10], rest=[[0, 0, 0]] if fit else moved,
                                         fittedRest=moved,
                                         posed=[[0, 0, .1 if not fit and failure == "posed" else 0]])
        return result

    monkeypatch.setattr(rig, "_capture", capture)
    args = (content, library, "Probe", "Female", "ProbeBodyRig", dials, samples, checks)
    if failure:
        with pytest.raises(OperationCancelled if failure == "cancel" else ValueError):
            rig.fit_body_rig(*args, studio="isolated")
        assert not asset.exists()
    else:
        result = rig.fit_body_rig(*args, studio="isolated")
        assert result["status"] == "linked" and result["bones"] == len(body)
        assert result["measurements"]["half"]["joint_error_mm"] == 0
        assert result["measurements"]["full"]["native_rest_shift_mm"] == 2.5
        assert result["measurements"]["full"]["rest_mesh_error_mm"] == 0
        assert asset.is_file()
