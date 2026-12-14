from pathlib import Path
import re

from PySide6.QtWidgets import QDialog, QDialogButtonBox, QTextBrowser, QVBoxLayout

from forge.ui.theme import apply_native_frame


_TOPICS = {
    0: ("Full Product", "Drop A Product", """
1. Drop a product DSX or ZIP. Forge inspects it automatically.
2. Choose **Repack as-is** to package the original files, or **Convert** for all supported content.
3. Check the destination and export. Use the review report to see what was exported or skipped.

**Product contents** lists what Forge found. Open a row to inspect shapes, skin presets, surfaces, or other files. The grid doesn't change what is exported.

Compatible skins and reviewed Genesis 9 shapes are packaged together. Use **Character** for a single skin or a skin-only export. Its rigging utility works with an existing G9 morph; it does not convert shapes on its own.

Repacking does not require atlas preparation. For an installed product, drop the DSX from its library's Runtime/Support folder.
"""),
    1: ("DIM Packager", "DIM Packager Workflow", """
1. Drop a folder, ZIP or installed product DSX. For a DSX, choose **Gather** to resolve installed files.
2. Review warnings, file classifications and Smart Content metadata.
3. Choose **Build Package** to create a DIM ZIP. **Send ZIP to DIM** is optional after the build.

For a straightforward repack without reviewing individual files, use **Full Product** instead.
"""),
    2: ("Pose Converters", "Pose Converter Workflow", """
1. Drop a pose product folder, ZIP or DSX.
2. Select the conversion direction and confirm the suggested product name.
3. Choose **Convert Poses**. The result lists converted and skipped poses and the new DIM ZIP.
"""),
    3: ("Character", "Character", """
1. Drop a full-skin DUF or an installed product DSX. Choose a preset only if Forge finds more than one.
2. Check the detected shader and UV. Use **Advanced** for overrides or the separate rigging utility.
3. Choose **Export Materials**, or check **Skin only** to leave out separate material presets.

Use **Cancel** during an export to stop without publishing partial files.
"""),
    -1: ("Settings", "Settings And Defaults", """
- **Run Setup Wizard** connects DAZ Studio, chooses an export folder and optionally locates DIM downloads.
- **Export folder** is the default across tools. A per-export change does not change Settings.
- **DIM downloads** is used only when you choose to send a completed ZIP to DIM.
- Prepare only the Genesis profiles you need for material conversion.
"""),
}


def _chapter(heading: str) -> str:
    manual = Path(__file__).resolve().parents[2] / "docs" / "user-manual.md"
    try:
        markdown = manual.read_text(encoding="utf-8")
    except OSError:
        return ""
    sections = re.split(r"^## (.+)$", markdown, flags=re.MULTILINE)
    return next((body.strip() for title, body in zip(sections[1::2], sections[2::2], strict=True)
                 if title.strip() == heading), "")


def open_tool_help(parent, topic: int) -> None:
    title, chapter, quick_start = _TOPICS[topic]
    dialog = QDialog(parent)
    dialog.setWindowTitle(f"Forge Help | {title}")
    dialog.resize(680, 480)
    layout = QVBoxLayout(dialog)
    browser = QTextBrowser()
    browser.setAccessibleName(f"{title} help")
    chapter_text = _chapter(chapter)
    markdown = f"# {title}\n{quick_start}"
    if chapter_text:
        markdown += f"\n---\n\n## From the manual\n\n{chapter_text}"
    browser.setMarkdown(markdown)
    layout.addWidget(browser)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    dialog.finished.connect(dialog.deleteLater)
    dialog.open()
    apply_native_frame(dialog)
