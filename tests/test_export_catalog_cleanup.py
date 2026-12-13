from pathlib import Path

from forge.character_conversion.wearable_transfer import _plan
from forge.material_converter.character import _Export
from forge.product_workflow import _catalog_art


def test_wearable_filenames_are_unique_and_do_not_expose_internal_tokens(tmp_path):
    a, b = tmp_path / "source-a.duf", tmp_path / "source-b.duf"
    details = {"fitted_materials": dict(
        VendorB=dict(role="Eyebrows", source=str(b), label=b.name, presets=["B"]),
        VendorA=dict(role="Eyebrows", source=str(a), label=a.name, presets=["A"]),
    )}
    items = _plan(details, "Test 9", {a.resolve(), b.resolve()})
    assert [Path(item["destination"]).name for item in items] == [
        "Test 9 Eyebrows.duf", "Test 9 Eyebrows 2.duf",
    ]
    assert all(item["target"].startswith("ForgeG9Eyebrows_") for item in items)
    assert len({item["target"] for item in items}) == 2


def test_anatomy_fallback_only_removed_for_a_matching_exported_variant(tmp_path):
    export = _Export.__new__(_Export)
    export.content = tmp_path
    fallback = "Anatomical Elements/Full Mat.duf"
    male = "Anatomical Elements/Male Full Mat.duf"
    variant = "Anatomical Elements/Vendor Preset.duf"
    export.anatomy_presets = {
        fallback: (True, "female", "Diffuse.jpg", "SSS.png"),
        male: (True, "male", "Diffuse.jpg", "SSS.png"),
        variant: (False, "female", "Diffuse.jpg", "SSS.png"),
    }
    export.report = {"presets": [fallback, male, variant], "preset_metadata": {
        p: {} for p in (fallback, male, variant)
    }}
    for p in export.report["presets"]:
        f = tmp_path / p
        f.parent.mkdir(exist_ok=True)
        for ext in (".duf", ".png", ".tip.png"):
            f.with_suffix(ext).touch()
    export.prune_anatomy_fallbacks()
    assert export.report["presets"] == [male, variant]
    assert fallback not in export.report["preset_metadata"]
    assert not list((tmp_path / "Anatomical Elements").glob("Full Mat.*"))
    assert (tmp_path / male).is_file()


def test_daz_catalog_cover_uses_source_product_token_and_store(tmp_path):
    cover = tmp_path / "data/cloud/meta/1_123.jpg"
    cover.parent.mkdir(parents=True)
    cover.touch()
    assert _catalog_art("DAZ 3D", "00000123", tmp_path) == cover
    assert _catalog_art("Other Store", "123", tmp_path) is None
    assert _catalog_art("DAZ 3D", "../123", tmp_path) is None
    assert _catalog_art("DAZ 3D", "456", tmp_path) is None
