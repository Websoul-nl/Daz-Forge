from __future__ import annotations

import argparse
import signal
import sys
from pathlib import Path
from threading import Event
from typing import Sequence

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from forge.character_conversion.prepare import ATLAS_PROFILES, DEFAULT_PROFILE, PrepareCancelled, prepare_transfer
from forge.settings import load_settings
from forge.ui.main_window import MainWindow
from forge.ui.widgets.workflow import DIM_SOURCE, PRODUCT_SOURCE


def main(argv: Sequence[str] | None = None) -> int:
    argv = tuple(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ("--review-preset-shapes",):
        from forge.character_conversion.review_preset_shapes import main as review_shapes

        review_shapes(argv[1:])
        return 0
    parser = argparse.ArgumentParser(description="Launch the Daz Forge review UI.")
    parser.add_argument("source", nargs="?", type=Path, help="Optional product DSX, folder, or zip to inspect on launch.")
    parser.add_argument("--data-dir", type=Path, help="Folder for private settings, product IDs, and prepared atlases.")
    parser.add_argument("--prepare-atlas", choices=("2k", "4k"), type=str.lower,
                        help="Prepare an atlas using saved libraries without opening the window.")
    parser.add_argument("--prepare-profile", choices=ATLAS_PROFILES, help="Base profile to prepare (default: g8f).")
    args = parser.parse_args(argv)
    if args.prepare_atlas and args.source is not None:
        parser.error("--prepare-atlas does not accept a product source.")
    if args.prepare_profile and not args.prepare_atlas:
        parser.error("--prepare-profile requires --prepare-atlas.")

    data_dir = args.data_dir
    if data_dir is None and getattr(sys, "frozen", False):
        data_dir = Path(sys.executable).resolve().parent / "data"
    if data_dir is None:
        settings_path = Path(__file__).resolve().parents[2] / "config" / "settings.json"
        paths = {}
    else:
        data_dir = data_dir.expanduser().resolve()
        settings_path = data_dir / "settings.json"
        paths = {"store_catalog_path": data_dir / "stores.json",
                 "token_registry_path": data_dir / "product-tokens.json"}
    settings = load_settings(settings_path)
    if args.prepare_atlas:
        studio = Path(settings.daz_connection.profile.executable) if settings.daz_connection else None
        return _prepare_atlas(settings_path, settings.effective_libraries, int(args.prepare_atlas[0]) * 1024,
                              args.prepare_profile or DEFAULT_PROFILE, studio=studio)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    window = MainWindow(app_settings=settings, settings_path=settings_path, **paths)
    if args.source is not None and PRODUCT_SOURCE.accepts(args.source):
        window.product_page.set_source(args.source)
    elif args.source is not None:
        if DIM_SOURCE.accepts(args.source):
            window.set_source_path(args.source)
            window.analyze_current_source()
        else:
            window.statusBar().showMessage(f"Unsupported source: {args.source}")
    window.show()
    if args.source is None:
        QTimer.singleShot(0, window.offer_setup_wizard)
    return app.exec()


def _prepare_atlas(settings_path: Path, libraries: tuple[str, ...], size: int, profile: str,
                   *, studio: Path | None = None) -> int:
    stop = Event()
    previous = signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        label = str(size) if profile == DEFAULT_PROFILE else f"{profile}-{size}"
        with (settings_path.parent / f"prepare-{label}.log").open("w", encoding="utf-8") as log:
            def progress(message: str) -> None:
                print(message, file=log, flush=True)
                if sys.stdout is not None:
                    print(message, flush=True)

            try:
                options = {"studio": studio} if studio is not None else {}
                manifest = prepare_transfer(libraries, settings_path, size, stop, progress, profile=profile, **options)
            except PrepareCancelled:
                progress("Preparation stopped.")
                return 130
            except (OSError, ValueError, KeyError) as exc:
                progress(str(exc))
                return 1
            progress(f"Prepared atlas: {manifest}")
            return 0
    finally:
        signal.signal(signal.SIGINT, previous)


if __name__ == "__main__":
    raise SystemExit(main())
