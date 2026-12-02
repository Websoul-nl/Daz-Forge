from __future__ import annotations

from bisect import bisect_right
from copy import deepcopy
from dataclasses import dataclass
from enum import Enum
from math import isfinite
import re
from typing import Any

from forge.pose_converter.mapping import ChannelRef, G9_TO_G8_RULES_BY_SOURCE, RULES_BY_SOURCE


class PoseConversionPreset(Enum):
    G8_TO_G9 = "Genesis 8 -> Genesis 9"
    G9_TO_G8_FEMALE = "Genesis 9 -> Genesis 8 Female"
    G9_TO_G8_MALE = "Genesis 9 -> Genesis 8 Male"
    G9_TO_G8_BOTH = "Genesis 9 -> Genesis 8 Female + Male"
    G9_TO_G8_MERGED = "Genesis 9 -> Genesis 8 Merged"

    @property
    def label(self) -> str:
        return self.value

    @classmethod
    def from_label(cls, label: str) -> "PoseConversionPreset":
        for preset in cls:
            if preset.label == label:
                return preset
        raise ValueError(f"Unknown pose conversion preset: {label}")


@dataclass(frozen=True)
class PoseConversionResult:
    pose: dict[str, Any]
    converted_channels: int
    skipped_channels: int
    unmapped_bones: tuple[str, ...]


def convert_g8f_pose_to_g9(pose: dict[str, Any]) -> PoseConversionResult:
    return convert_pose(pose, PoseConversionPreset.G8_TO_G9)


def convert_pose(pose: dict[str, Any], preset: PoseConversionPreset) -> PoseConversionResult:
    rules_by_source = _rules_for_preset(preset)
    output = deepcopy(pose)
    scene = output.setdefault("scene", {})
    source_animations = pose.get("scene", {}).get("animations", [])
    contributions: dict[ChannelRef, dict[ChannelRef, dict[float, float]]] = {}
    unmapped_bones: set[str] = set()
    converted_channels = 0
    skipped_channels = 0

    if not isinstance(source_animations, list):
        source_animations = []
    for animation in source_animations:
        if not isinstance(animation, dict):
            skipped_channels += 1
            continue
        parsed = parse_animation_url(str(animation.get("url", "")))
        if parsed is None:
            skipped_channels += 1
            continue

        source_ref = ChannelRef(*parsed)
        rules = rules_by_source.get(source_ref, ())
        if not rules:
            unmapped_bones.add(source_ref.bone)
            skipped_channels += 1
            continue

        keys = _read_keys(animation.get("keys"))
        if not keys:
            skipped_channels += 1
            continue

        for mapping_rule in rules:
            target_keys = contributions.setdefault(mapping_rule.target, {}).setdefault(source_ref, {})
            target_keys.update((time, mapping_rule.convert_value(value)) for time, value in keys.items())
            converted_channels += 1

    scene["animations"] = _build_animations(contributions)
    _mark_pose_for_preset(output, preset)
    return PoseConversionResult(
        pose=output,
        converted_channels=converted_channels,
        skipped_channels=skipped_channels,
        unmapped_bones=tuple(sorted(unmapped_bones)),
    )


def _rules_for_preset(preset: PoseConversionPreset) -> dict[ChannelRef, tuple]:
    if preset == PoseConversionPreset.G8_TO_G9:
        return RULES_BY_SOURCE
    return G9_TO_G8_RULES_BY_SOURCE


def parse_animation_url(url: str) -> tuple[str, str, str] | None:
    bone_prefix = "name://@selection/"
    root_prefix = "name://@selection"
    marker = ":?"
    suffix = "/value"

    if not url.endswith(suffix) or marker not in url:
        return None

    if url.startswith(bone_prefix):
        bone, channel = url[len(bone_prefix) : -len(suffix)].split(marker, 1)
    elif url.startswith(root_prefix + marker):
        bone = ""
        channel = url[len(root_prefix + marker) : -len(suffix)]
    else:
        return None
    parts = channel.split("/")
    if len(parts) != 2:
        return None
    return bone, parts[0], parts[1]


def animation_url(ref: ChannelRef) -> str:
    if not ref.bone:
        return f"name://@selection:?{ref.group}/{ref.axis}/value"
    return f"name://@selection/{ref.bone}:?{ref.group}/{ref.axis}/value"


def _read_keys(keys: Any) -> dict[float, float]:
    valid: dict[float, float] = {}
    if not isinstance(keys, list):
        return valid
    for key in keys:
        if not isinstance(key, list) or len(key) < 2:
            continue
        try:
            time, value = float(key[0]), float(key[1])
        except (TypeError, ValueError, OverflowError):
            continue
        if isfinite(time) and isfinite(value):
            valid[time] = value
    return valid


def _build_animations(
    contributions: dict[ChannelRef, dict[ChannelRef, dict[float, float]]],
) -> list[dict[str, Any]]:
    animations = []
    for ref in sorted(contributions, key=lambda item: (item.bone, item.group, item.axis)):
        tracks = [(sorted(keys), keys) for keys in contributions[ref].values()]
        times = sorted({time for track_times, _ in tracks for time in track_times})
        keys = []
        for time in times:
            value = sum(_sample_track(time, ticks, values) for ticks, values in tracks)
            keys.append([time, _clean_number(value)])
        animations.append({"url": animation_url(ref), "keys": keys})
    return animations


def _sample_track(time: float, ticks: list[float], values: dict[float, float]) -> float:
    if time in values:
        return values[time]
    # Split joints can have different key times. Hold endpoints and sample the
    # other track at each combined key instead of treating absent keys as zero.
    index = bisect_right(ticks, time)
    if index == 0:
        return values[ticks[0]]
    if index == len(ticks):
        return values[ticks[-1]]
    before, after = ticks[index - 1], ticks[index]
    weight = (time - before) / (after - before)
    return values[before] * (1 - weight) + values[after] * weight


def _clean_number(value: float) -> float | int:
    if abs(value - round(value)) < 0.000001:
        return int(round(value))
    return round(value, 6)


def _mark_as_genesis_9_pose(pose: dict[str, Any]) -> None:
    _mark_pose_for_preset(pose, PoseConversionPreset.G8_TO_G9)


def _mark_pose_for_preset(pose: dict[str, Any], preset: PoseConversionPreset) -> None:
    asset_info = pose.setdefault("asset_info", {})
    asset_info["type"] = "preset_pose"
    asset_id = str(asset_info.get("id", ""))
    if asset_id:
        asset_id = rewrite_generation(asset_id, preset)
        asset_info["id"] = asset_id


def rewrite_generation(path: str, preset: PoseConversionPreset) -> str:
    if preset == PoseConversionPreset.G8_TO_G9:
        replacements = (
            ("Genesis%208%20Female", "Genesis%209"),
            ("Genesis%208%20Male", "Genesis%209"),
            ("Genesis 8 Female", "Genesis 9"),
            ("Genesis 8 Male", "Genesis 9"),
            ("G8F", "G9"),
            ("G8M", "G9"),
            ("G8 F", "G9"),
            ("G8 M", "G9"),
        )
    elif preset == PoseConversionPreset.G9_TO_G8_MALE:
        replacements = (("Genesis%209", "Genesis%208%20Male"), ("Genesis 9", "Genesis 8 Male"), ("G9", "G8M"))
    elif preset == PoseConversionPreset.G9_TO_G8_MERGED:
        replacements = (("Genesis%209", "Genesis%208"), ("Genesis 9", "Genesis 8"), ("G9", "G8"))
    else:
        replacements = (("Genesis%209", "Genesis%208%20Female"), ("Genesis 9", "Genesis 8 Female"), ("G9", "G8F"))
    converted = path
    for old, new in replacements:
        converted = re.sub(re.escape(old), new, converted, flags=re.IGNORECASE)
    return converted
