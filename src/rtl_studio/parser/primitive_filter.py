"""Opt-in standard-cell filters for ASIC hierarchy reports."""

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from fnmatch import fnmatchcase
from typing import Any


ASIC_PRIMITIVE_PRESETS: dict[str, list[str]] = {
    "icg": ["CKLNQ*", "CKLHQ*", "ICG_*", "*_icg", "*_icg_*", "clk_gate*"],
    "stdcell_buf": ["BUFFD*", "CKBD*", "INVD*", "DEL*", "TIEH*", "TIEL*"],
    "stdcell_ff": ["SDFF*", "DFQ*", "DFCNQ*", "SYNC2_*"],
    "io_pad": ["PDDW*", "PDX*", "PVDD*", "PVSS*", "PAD_*"],
}


@dataclass(init=False)
class PrimitiveFilterConfig:
    """Configured filters opt in automatically unless explicitly disabled."""

    enabled: bool = False
    presets: list[str] = field(default_factory=list)
    patterns: list[str] = field(default_factory=list)
    exclude_patterns: list[str] = field(default_factory=list)
    case_sensitive: bool = False

    def __init__(
        self,
        enabled: bool | None = None,
        presets: Sequence[str] = (),
        patterns: Sequence[str] = (),
        exclude_patterns: Sequence[str] = (),
        case_sensitive: bool = False,
    ) -> None:
        self.presets = list(presets)
        self.patterns = list(patterns)
        self.exclude_patterns = list(exclude_patterns)
        self.enabled = bool(self.presets or self.patterns) if enabled is None else enabled
        self.case_sensitive = case_sensitive

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PrimitiveFilterConfig":
        return cls(
            enabled=data.get("enabled"),
            presets=data.get("presets", ()),
            patterns=data.get("patterns", ()),
            exclude_patterns=data.get("exclude_patterns", ()),
            case_sensitive=data.get("case_sensitive", False),
        )


def should_filter_primitive(module_name: str, config: PrimitiveFilterConfig | None) -> bool:
    """Match a module name against selected presets and user globs."""
    if config is None or not config.enabled:
        return False

    if not config.case_sensitive:
        module_name = module_name.casefold()

    def matches(pattern: str) -> bool:
        return fnmatchcase(module_name, pattern if config.case_sensitive else pattern.casefold())

    if any(matches(pattern) for pattern in config.exclude_patterns):
        return False
    return any(matches(pattern) for pattern in config.patterns) or any(
        matches(pattern) for preset in config.presets for pattern in ASIC_PRIMITIVE_PRESETS.get(preset, ())
    )


def _subtree_size(node: dict[str, Any]) -> int:
    return 1 + sum(_subtree_size(child) for child in node.get("children", ()))


def filter_hierarchy_dict(
    node: dict[str, Any], config: PrimitiveFilterConfig | None,
) -> tuple[dict[str, Any], int]:
    """Copy the hierarchy, keeping its root and counting all removed instances."""
    if config is None or not config.enabled:
        return deepcopy(node), 0

    result = deepcopy({key: value for key, value in node.items() if key != "children"})
    if "children" not in node:
        return result, 0

    children = []
    filtered_count = 0
    for child in node["children"]:
        if should_filter_primitive(child.get("module_name", child.get("module", "")), config):
            filtered_count += _subtree_size(child)
        else:
            pruned_child, child_count = filter_hierarchy_dict(child, config)
            children.append(pruned_child)
            filtered_count += child_count

    result["children"] = children
    return result, filtered_count
