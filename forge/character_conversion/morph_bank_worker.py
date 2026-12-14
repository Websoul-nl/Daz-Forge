"""Write independent G9 morph previews from an installed product DSX."""

import sys
from pathlib import Path

import numpy as np

if __package__ in (None, ""):
    # In a frozen build this directory also contains Forge's Python DLLs.
    # Blender must resolve its own standard-library extensions first.
    sys.path.append(str(Path(__file__).resolve().parents[2]))

from forge.analyzer.installed import load_installed_product
from forge.character_conversion.morph_bank import (
    MorphBank,
    stock_mesh,
    write_morph_bank,
)
from forge.character_conversion.shape_fit_worker import _reference, _stock_library
from forge.character_conversion.shape_transfer import EdgeAnchors
from forge.character_conversion.figure_profiles import FIGURE_PROFILES
from forge.library_setup import G9_GEOMETRY
from forge.material_converter.pbr_presets import read_dson


WORKER_SCHEMA = "daz-forge-g81f-morph-bank/1"


def run_job(request: Path, output_override: Path | None = None) -> Path:
    job = read_dson(request)
    if job.get("schema") != WORKER_SCHEMA or job.get("profile") != "g81f":
        raise ValueError("This worker needs a verified Genesis 8.1 Female calibration.")

    def path(key):
        return (request.parent / job[key]).resolve()

    source_path, target_path = path("source_asset"), path("target_asset")
    roots = (
        _stock_library(source_path, FIGURE_PROFILES["g81f"].geometry),
        _stock_library(target_path, G9_GEOMETRY),
    )
    for location in job.get("libraries", ()):
        roots += ((request.parent / location).resolve(),)
    product = load_installed_product(path("product"), roots)
    _reference(path("source_reference"), source_path, source=True)
    _reference(path("target_reference"), target_path, source=False)
    source = stock_mesh(source_path, FIGURE_PROFILES["g81f"].geometry)
    target = stock_mesh(target_path, G9_GEOMETRY)
    with np.load(path("anchored_lookup"), allow_pickle=False) as data:
        bank = MorphBank(
            source,
            target,
            data["target"],
            data["donors"],
            data["weights"],
            data["stable"],
            eyes=EdgeAnchors(
                data["eye_vertices"], data["eye_donors"], data["eye_weights"]
            ),
        )
    output = (
        output_override.resolve() if output_override is not None else path("output")
    )
    return write_morph_bank(product, bank, output, primary_only=job.get("primary_only") is True)


if __name__ == "__main__":
    args = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else sys.argv[1:]
    if len(args) not in (1, 2):
        raise SystemExit(
            "Pass one Forge morph-bank request JSON and an optional output folder."
        )
    print(
        run_job(Path(args[0]).resolve(), Path(args[1]) if len(args) == 2 else None),
        flush=True,
    )
