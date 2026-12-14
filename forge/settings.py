from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
from typing import Any

from forge.character_conversion.daz_environment import DazConnection, merge_libraries


@dataclass(frozen=True)
class StoreSettings:
    display_name: str
    store_id: str
    dim_prefix: str
    default_code: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "StoreSettings":
        return cls(
            display_name=str(raw.get("display_name", "")),
            store_id=str(raw.get("store_id", raw.get("display_name", ""))),
            dim_prefix=str(raw.get("dim_prefix", raw.get("prefix", ""))),
            default_code=str(raw.get("default_code", "")),
        )


@dataclass(frozen=True)
class AppSettings:
    default_store: StoreSettings = field(
        default_factory=lambda: StoreSettings(
            display_name="LOCAL USER",
            store_id="LOCAL USER",
            dim_prefix="LU",
        )
    )
    next_product_number: int = 90000000
    lm_studio_base_url: str = "http://127.0.0.1:1234/v1"
    ollama_base_url: str = "http://127.0.0.1:11434"
    default_output_folder: str = ""
    default_staging_folder: str = ""
    default_daz_library: str = ""
    dim_downloads_folder: str = ""
    preserve_staging: bool = False
    content_libraries: tuple[str, ...] = ()
    daz_connection: DazConnection | None = None
    prepared_uv_size: int = 2048
    setup_wizard_completed: bool = False
    suppress_setup_wizard: bool = False
    last_product_folder: str = ""

    @property
    def effective_libraries(self) -> tuple[str, ...]:
        mapped = self.daz_connection.libraries if self.daz_connection else ()
        return merge_libraries(mapped, self.content_libraries)

    @classmethod
    def defaults(cls) -> "AppSettings":
        return cls()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AppSettings":
        defaults = cls.defaults()
        store_raw = raw.get("default_store", {})
        default_store = StoreSettings(
            display_name=str(store_raw.get("display_name", defaults.default_store.display_name)),
            store_id=str(store_raw.get("store_id", defaults.default_store.store_id)),
            dim_prefix=str(store_raw.get("dim_prefix", defaults.default_store.dim_prefix)),
        )
        libraries = raw.get("content_libraries", ())
        library_paths = [
            path.strip() for path in libraries if isinstance(path, str) and path.strip()
        ] if isinstance(libraries, (list, tuple)) else []
        legacy_g9 = raw.get("g9_base_library")
        if isinstance(legacy_g9, str) and legacy_g9.strip():
            library_paths.append(legacy_g9.strip())
        size = raw.get("prepared_uv_size", defaults.prepared_uv_size)
        return cls(
            default_store=default_store,
            next_product_number=int(raw.get("next_product_number", defaults.next_product_number)),
            lm_studio_base_url=str(raw.get("lm_studio_base_url", defaults.lm_studio_base_url)),
            ollama_base_url=str(raw.get("ollama_base_url", defaults.ollama_base_url)),
            default_output_folder=str(raw.get("default_output_folder", defaults.default_output_folder)),
            default_staging_folder=str(raw.get("default_staging_folder", defaults.default_staging_folder)),
            default_daz_library=str(raw.get("default_daz_library", defaults.default_daz_library)),
            dim_downloads_folder=str(raw.get("dim_downloads_folder", defaults.dim_downloads_folder)),
            preserve_staging=bool(raw.get("preserve_staging", defaults.preserve_staging)),
            content_libraries=merge_libraries(library_paths),
            daz_connection=DazConnection.from_dict(raw.get("daz_connection")),
            prepared_uv_size=size if type(size) is int and size in (2048, 4096) else defaults.prepared_uv_size,
            setup_wizard_completed=raw.get("setup_wizard_completed") is True,
            suppress_setup_wizard=raw.get("suppress_setup_wizard") is True,
            last_product_folder=str(raw.get("last_product_folder") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        raw = {
            "content_libraries": list(self.content_libraries),
            "default_daz_library": self.default_daz_library,
            "default_output_folder": self.default_output_folder,
            "default_staging_folder": self.default_staging_folder,
            "default_store": {
                "dim_prefix": self.default_store.dim_prefix,
                "display_name": self.default_store.display_name,
                "store_id": self.default_store.store_id,
            },
            "dim_downloads_folder": self.dim_downloads_folder,
            "last_product_folder": self.last_product_folder,
            "lm_studio_base_url": self.lm_studio_base_url,
            "next_product_number": self.next_product_number,
            "ollama_base_url": self.ollama_base_url,
            "preserve_staging": self.preserve_staging,
            "prepared_uv_size": self.prepared_uv_size,
            "setup_wizard_completed": self.setup_wizard_completed,
            "suppress_setup_wizard": self.suppress_setup_wizard,
        }
        if self.daz_connection:
            raw["daz_connection"] = asdict(self.daz_connection)
            raw["daz_connection"]["libraries"] = list(self.daz_connection.libraries)
        return raw


def load_settings(path: Path) -> AppSettings:
    if not path.exists():
        settings = AppSettings.defaults()
        save_settings(path, settings)
        return settings

    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Settings file must contain a JSON object: {path}")
    return AppSettings.from_dict(raw)


def save_settings(path: Path, settings: AppSettings) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(settings.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def default_store_catalog() -> tuple[StoreSettings, ...]:
    return (
        StoreSettings(display_name="DAZ 3D", store_id="DAZ 3D", dim_prefix="IM"),
        StoreSettings(display_name="LOCAL USER", store_id="LOCAL USER", dim_prefix="LU"),
        StoreSettings(display_name="Renderosity", store_id="Renderosity", dim_prefix="RND"),
        StoreSettings(display_name="Renderhub", store_id="Renderhub", dim_prefix="RHB"),
        StoreSettings(display_name="CGTrader", store_id="CGTrader", dim_prefix="CGT"),
        StoreSettings(display_name="DeviantArt", store_id="DeviantArt", dim_prefix="DA"),
    )


def load_store_catalog(path: Path) -> tuple[StoreSettings, ...]:
    if not path.exists():
        stores = default_store_catalog()
        save_store_catalog(path, stores)
        return stores
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw_stores = raw.get("stores", raw) if isinstance(raw, dict) else raw
    if not isinstance(raw_stores, list):
        raise ValueError(f"Store catalog must contain a list of stores: {path}")
    stores = tuple(StoreSettings.from_dict(item) for item in raw_stores if isinstance(item, dict))
    return stores or default_store_catalog()


def save_store_catalog(path: Path, stores: tuple[StoreSettings, ...] | list[StoreSettings]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"stores": [asdict(store) for store in stores]}
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def upsert_store(path: Path, store: StoreSettings) -> None:
    stores = list(load_store_catalog(path))
    store_key = _store_key(store.display_name)
    for index, existing in enumerate(stores):
        if _store_key(existing.display_name) == store_key or _store_key(existing.store_id) == _store_key(store.store_id):
            stores[index] = store
            break
    else:
        stores.append(store)
    save_store_catalog(path, stores)


def _store_key(value: str) -> str:
    return value.strip().lower()
