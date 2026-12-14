"""Read-only inspection tree. Its selection never changes the export scope."""

from collections import Counter, defaultdict
from pathlib import PurePosixPath

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QHeaderView, QTreeWidget, QTreeWidgetItem


_KEY = Qt.ItemDataRole.UserRole
_PRIMARY_SURFACES = ("Head", "Body", "Arms", "Legs", "Face", "Torso")
_ATTACHMENT_NOTE = "Not included: separate attachment mesh"
_SHAPE_GROUP_NOTES = {
    "Attachment shapes": _ATTACHMENT_NOTE,
    "Hidden controls and correctives": "Not copied as standalone dials",
    "Character presets": "Original character loaders are not copied",
    "Shape controls": "Original controls are not copied as-is",
}


class ProductInventory(QTreeWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName("productInventory")
        self.setAccessibleName("Product contents")
        self.setHeaderLabels(("Content", "Export notes"))
        self.setEditTriggers(QTreeWidget.EditTrigger.NoEditTriggers)
        self.setAlternatingRowColors(True)
        self.setUniformRowHeights(True)
        self.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.setIndentation(18)
        self.setMinimumHeight(225)
        self.setMaximumHeight(310)
        header = self.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.categories: dict[str, QTreeWidgetItem] = {}

    def show_product(self, inspection, options):
        selected_key = self.current_category()
        expanded = {key: item.isExpanded() for key, item in self.categories.items()}
        detail_expanded = {
            item.child(i).data(0, _KEY)
            for item in self.categories.values() for i in range(item.childCount()) if item.child(i).isExpanded()
        }
        self.clear()
        self.categories.clear()
        assets = defaultdict(list)
        for asset in inspection.assets:
            assets[asset.category].append(asset)
        can_export = not any(option.requires_setup for option in options)
        for option in options:
            if not option.count and option.key != "package":
                continue
            status = {
                "Included with Skin & makeup": "Included: reviewed shapes and presets",
                "Copy only": "Not converted; available in Repack as-is",
                "DAZ handoff": "Not included: no reviewed shape fit",
            }.get(option.status, option.status)
            if option.key == "attachments":
                status = "Not included: separate attachment meshes"
            if option.requires_setup and option.ready:
                status = "Needs UV" if any(row.status == "Needs UV" for row in option.presets) else "Needs setup"
            elif option.ready and can_export:
                status = "Included"
                if option.key == "skin":
                    count = sum(row.status == "Ready" for row in option.presets)
                    if 0 < count < option.count:
                        status = f"Included: {count} of {option.count} full skins"
                elif option.key == "poses" and 0 < len(option.included_paths) < option.count:
                    status = f"Included: {len(option.included_paths)} of {option.count} poses"
            master = QTreeWidgetItem(self, [f"{option.label} ({option.count:,})", status])
            master.setData(0, _KEY, option.key)
            master.setSizeHint(0, QSize(0, 27))
            font = master.font(0)
            font.setBold(True)
            master.setFont(0, font)
            master.setToolTip(0, option.description)
            master.setToolTip(1, option.description or option.status)
            self.categories[option.key] = master
            found = assets.get(option.key, ())
            eligible = {path.casefold() for path in option.included_paths}
            included = eligible if can_export else set()
            if option.key == "shape":
                self._shapes(master, found, included)
            elif option.key == "skin":
                self._skin(master, found, inspection.skin_choices, option, can_export)
            elif option.key == "package":
                roots = Counter(PurePosixPath(file.content_path).parts[0] for file in inspection.scan.files)
                for root, count in sorted(roots.items(), key=lambda pair: pair[0].casefold()):
                    self._child(master, f"{root} ({count:,})", status if option.ready else "")
            else:
                for asset in found:
                    if asset.path.casefold() in included:
                        note = "Included"
                    elif option.key == "attachments":
                        note = _ATTACHMENT_NOTE
                    elif option.key == "poses" and asset.path.casefold() not in eligible:
                        note = "Not included: no supported pose channels for this direction"
                    else:
                        note = status if not option.ready else "Ready"
                    self._asset(master, asset, note)
            master.setExpanded(expanded.get(option.key, option.key in {"shape", "skin"}))
            for i in range(master.childCount()):
                child = master.child(i)
                if child.data(0, _KEY) in detail_expanded:
                    child.setExpanded(True)
        self.setCurrentItem(self.categories.get(selected_key) or next(iter(self.categories.values()), None))
        self.setMinimumHeight(155 if "package" in self.categories else 285)

    @staticmethod
    def _child(parent, name, note="", tooltip="", key=None):
        child = QTreeWidgetItem(parent, [name, note])
        child.setData(0, _KEY, key)
        child.setToolTip(0, tooltip or name)
        child.setToolTip(1, note)
        return child

    def _asset(self, parent, asset, note=""):
        name = asset.label or PurePosixPath(asset.path).stem
        if not asset.available:
            note = "Not included: source file missing"
        return self._child(parent, name, note, asset.path)

    def _group(self, parent, key, label, size, note=""):
        return self._child(parent, f"{label} ({size:,})", note, key=f"{key}:{label}")

    def _shapes(self, parent, assets, included):
        grouped = defaultdict(list)
        for asset in assets:
            grouped[asset.group or "Other shape files"].append(asset)
        for asset in sorted(grouped.pop("Figure dials", ()), key=lambda a: a.label.casefold()):
            note = "Included" if asset.path.casefold() in included else ""
            self._asset(parent, asset, note)
        if presets := grouped.pop("Shaping presets", ()):
            note = "Included" if all(asset.path.casefold() in included for asset in presets) else ""
            item = self._group(parent, "shape", "Shaping presets", len(presets), note)
            for asset in presets:
                note = "Included" if asset.path.casefold() in included else ""
                self._asset(item, asset, note)
        if grouped:
            summary = "Includes attachment shapes that are not converted" if "Attachment shapes" in grouped else ""
            other = self._group(parent, "shape", "Other shape files", sum(map(len, grouped.values())), summary)
            for group, rows in sorted(grouped.items()):
                note = _SHAPE_GROUP_NOTES.get(group, "")
                item = self._group(other, "shape", group, len(rows), note)
                for asset in rows:
                    self._asset(item, asset, note)

    def _skin(self, parent, assets, skins, option, can_export):
        statuses = {row.path.casefold(): row for row in option.presets}
        included = {path for path, row in statuses.items() if row.status == "Ready"} if can_export and option.ready else set()
        included_surfaces = {name.casefold() for asset in assets if asset.path.casefold() in included
                             for name in asset.surfaces}
        surfaces = {name.casefold(): name for asset in assets for name in asset.surfaces}
        for region in _PRIMARY_SURFACES:
            if name := surfaces.pop(region.casefold(), None):
                self._child(parent, name, "Included" if region.casefold() in included_surfaces else "")
        full = {candidate.label.casefold() for candidate in skins}
        if skins:
            group = self._group(parent, "skin", "Full skin presets", len(skins), "Included" if full <= included else "")
            for candidate in skins:
                path = PurePosixPath(candidate.label)
                label = f"{path.parent.name} / {path.stem}" if path.parent.name else path.stem
                key = candidate.label.casefold()
                row = statuses.get(key)
                note = "Included" if key in included else (row.reason or row.status) if row else ""
                self._child(group, label, note, candidate.label)
        if surfaces:
            group = self._group(parent, "skin", "Other surfaces", len(surfaces))
            for name in sorted(surfaces.values(), key=str.casefold):
                self._child(group, name)
        variants = [asset for asset in assets if asset.path.casefold() not in full]
        if variants:
            group = self._group(parent, "skin", "Makeup and other presets" if skins else "Material presets", len(variants))
            for asset in variants:
                self._asset(group, asset)

    def current_category(self):
        item = self.currentItem()
        while item is not None and item.parent() is not None:
            item = item.parent()
        return item.data(0, _KEY) if item else None

    def current_note(self):
        item = self.currentItem()
        return item.toolTip(1) if item else ""
