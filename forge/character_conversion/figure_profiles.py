"""Stock mesh identity shared by character fitting and fitted accessories."""

from dataclasses import dataclass
from pathlib import Path

from forge.library_setup import BASE_ASSETS


WHOLE_FIT_SCHEMA = "daz-forge-shape-fit/1"


@dataclass(frozen=True)
class FigureProfile:
    key: str
    generation: str
    gender: str
    geometry: Path
    vertex_count: int

    @property
    def figure_name(self):
        return self.geometry.stem

    @property
    def actor(self):
        version = self.generation.removeprefix("G")
        return Path(f"People/Genesis 8 {self.gender}/Genesis {version} Basic {self.gender}.duf")

    @property
    def clone(self):
        return f"CloneGenesis8{self.gender}"

    @property
    def shared_calibration(self):
        return f"g81{self.gender[0].lower()}"


_BASES = {spec.label: spec.files[0] for spec in BASE_ASSETS}
FIGURE_PROFILES = {
    f"g{version.replace('.', '')}{gender[0].lower()}": FigureProfile(
        f"g{version.replace('.', '')}{gender[0].lower()}", f"G{version}", gender,
        _BASES[f"Genesis {version} {gender}"], count,
    )
    for version in ("8", "8.1")
    for gender, count in (("Female", 16556), ("Male", 16384))
}


def figure_profile(source):
    """Use figure generation, not UV version, to pick the stock geometry."""
    if source is None or not source.uv.startswith("Base "):
        return None
    return next((p for p in FIGURE_PROFILES.values() if p.generation == source.generation
                 and (source.uv == f"Base {p.gender}"
                      or p.generation == "G8.1" and source.uv == f"Base 8.1 {p.gender}")), None)
