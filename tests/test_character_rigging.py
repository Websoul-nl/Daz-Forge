import json
import shutil
import subprocess
from pathlib import Path

import pytest

from forge.character_conversion.rigging import export_rigging_script


def test_export_embeds_the_exact_morph_name_as_data(tmp_path):
    name = 'Shape "Mý Figure"; print("not code")'
    script = export_rigging_script(tmp_path / "Fit.dsa", f" {name} ")
    assert f"var morphName = {json.dumps(name)};" in script.read_text(encoding="utf-8")
    with pytest.raises(FileExistsError):
        export_rigging_script(script, "Other")
    assert f"var morphName = {json.dumps(name)};" in script.read_text(encoding="utf-8")


@pytest.mark.parametrize(("filename", "morph"), [("Fit.dsa", " "), ("Fit.dsa", "a\tb"), ("Fit.duf", "Shape")])
def test_export_rejects_bad_input_without_creating_a_file(tmp_path, filename, morph):
    output = tmp_path / filename
    with pytest.raises(ValueError):
        export_rigging_script(output, morph)
    assert not output.exists()


@pytest.mark.parametrize(("scenario", "status", "adjusted"), [
    ("fit", "fitted", True),
    ("stock_eye", "fitted", True),
    ("bad_selection", "blocked", False),
    ("wrong_asset", "blocked", False),
    ("posed", "blocked", False),
    ("eye_pose", "blocked", False),
    ("animated", "blocked", False),
    ("other_morph", "blocked", False),
    ("already_linked", "blocked", False),
    ("existing_rig", "blocked", False),
    ("adjust_failure", "failed", True),
    ("freeze_failure", "failed", True),
    ("readback_failure", "failed", True),
])
def test_generated_rig_script_validates_and_rolls_back(tmp_path, scenario, status, adjusted):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is needed for the DazScript workflow test.")
    script = export_rigging_script(tmp_path / "Fit.dsa", "ConvertedShape")
    harness = Path(__file__).with_name("character_rigging_harness.js")
    run = subprocess.run(
        [node, str(harness), str(script), scenario], capture_output=True, text=True, timeout=15, check=True,
    )
    result = json.loads(run.stdout)
    assert result["report"]["status"] == status
    assert result["adjusted"] == adjusted
    if status == "fitted":
        assert result["report"]["verified_dial_percent"] == [0, 50, 100]
        assert result["report"]["knees"]["l_shin"]["fitted_cm"] == [0, 20, 0]
        assert result["dial_links"] == 2
        assert result["origins_y"] == [20, 20]
    elif status == "failed":
        assert result["report"]["rollback_verified"] is True
        assert result["dial_links"] == 0
        assert result["origins_y"] == [40, 40]
    assert result["dial_value"] == 1
    assert result["report"]["manual_review"]
