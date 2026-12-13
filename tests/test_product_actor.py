from forge.character_conversion.product_actor import appearance_defaults, stock_post_load
from forge.character_conversion.shape_controls import shape_controls


def test_shape_master_links_only_head_body_and_native_proportions():
    folder = "data/Daz 3D/Genesis 9/Base/Morphs/Daz Forge/Example 9"
    head = {"file": f"{folder}/ForgeHead.dsf", "target_id": "ForgeHead"}
    body = {"file": f"{folder}/ForgeBody.dsf", "target_id": "ForgeBody"}
    master, docs = shape_controls("Example 9", head, body, {"body_bs_ProportionHeight": 0.25}, hip_offset=-1)
    assert master == "ForgeCharacter"
    joined = docs[f"{folder}/{master}.dsf"]["modifier_library"][0]
    assert "morph" not in joined
    assert docs[f"{folder}/{master}.dsf"]["scene"]["modifiers"] == [
        {"id": master + "-1", "url": "#" + master},
    ]
    assert [row["output"].split("#")[-1] for row in joined["formulas"]] == [
        "ForgeHead?value", "ForgeBody?value", "ForgeProportions?value",
    ]
    props = docs[f"{folder}/ForgeProportions.dsf"]["modifier_library"][0]
    assert props["formulas"][0]["output"].endswith("#body_bs_ProportionHeight?value")
    assert props["formulas"][1]["output"].endswith("#hip?translation/y")


def test_actor_uses_authored_eyes_but_keeps_stock_tear():
    stock = {"scene": {"extra": [{
        "type": "scene_post_load_script",
        "script": "data/Daz 3D/Genesis 9/Base/Tools/Utilities/Character Addon Loader.dse",
        "settings": {"PostLoadAddons": {"value": {
            "Follower/Attachment/Head/Face/Eyes": {"value": {"AssetFile": "native-eyes.duf"}},
            "Follower/Attachment/Head/Face/Tears": {"value": {"AssetFile": "native-tear.duf"}},
        }}},
    }]}}
    eyes = "People/Genesis 9/Materials/Project/01 Eyes.duf"
    defaults = appearance_defaults({"appearance_defaults": {"Eyes": eyes}, "presets": [eyes]})
    post = stock_post_load(stock, defaults, [])
    entries = post["settings"]["PostLoadAddons"]["value"]
    assert entries["Follower/Attachment/Head/Face/Eyes"]["value"]["Presets"]["value"]["Mat"]["value"]["PresetFile"] == eyes
    assert entries["Follower/Attachment/Head/Face/Tears"]["value"] == {"AssetFile": "native-tear.duf"}
    assert "Presets" not in stock["scene"]["extra"][0]["settings"]["PostLoadAddons"]["value"][
        "Follower/Attachment/Head/Face/Eyes"]["value"]


def test_actor_applies_native_shader_before_partial_material():
    role = "Follower/Attachment/Head/Face/Eyes"
    native_mat = {"type": "settings", "value": {"PresetFile": "data/Stock Eyes MAT.duf", "SelectAddon": False}}
    stock = {"scene": {"extra": [{
        "type": "scene_post_load_script",
        "script": "data/Daz 3D/Genesis 9/Base/Tools/Utilities/Character Addon Loader.dse",
        "settings": {"PostLoadAddons": {"value": {
            role: {"value": {"Presets": {"type": "settings", "value": {"Mat": native_mat}}}},
        }}},
    }]}}
    post = stock_post_load(stock, {"Eyes": "People/Test/Eyes 01.duf"}, [])
    slots = post["settings"]["PostLoadAddons"]["value"][role]["value"]["Presets"]["value"]
    assert list(slots) == ["Mat", "ForgeOverlay"]
    assert slots["Mat"] == native_mat
    assert slots["ForgeOverlay"]["value"]["PresetFile"] == "People/Test/Eyes 01.duf"
