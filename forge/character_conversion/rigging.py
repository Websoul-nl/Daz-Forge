"""Export the native Daz Studio step for fitting an imported G9 shape."""

import json
from importlib.resources import files
from pathlib import Path


def export_rigging_script(path: Path, morph_name: str) -> Path:
    """Write a self-contained script for one exact morph name or label."""
    morph_name = morph_name.strip()
    if not morph_name or any(ord(char) < 32 for char in morph_name):
        raise ValueError("Enter the converted morph's name or label.")
    if path.suffix.lower() != ".dsa":
        raise ValueError("Choose a .dsa file for the rigging script.")
    template = files(__package__).joinpath("fit_genesis9_rig.dsa").read_text(encoding="utf-8")
    script = template.replace("/* MORPH_NAME */ null", json.dumps(morph_name), 1)
    with path.open("x", encoding="utf-8", newline="\n") as output:
        output.write(script)
    return path
