"""Read the texture and geometry selected from a local Bedrock skin pack."""

import json
import stat
import zipfile
import zlib
from collections.abc import Callable
from graphlib import CycleError, TopologicalSorter
from os import SEEK_END
from pathlib import Path
from struct import error as StructError
from typing import BinaryIO


_WIDE_GEOMETRY = "geometry.humanoid.custom"
_SLIM_GEOMETRY = "geometry.humanoid.customSlim"
_CLASSIC_GEOMETRIES = {_WIDE_GEOMETRY, _SLIM_GEOMETRY}
_BUILTIN_GEOMETRIES = {*_CLASSIC_GEOMETRIES, "geometry.humanoid"}
_MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
_MAX_ARCHIVE_ENTRIES = 4096
_MAX_METADATA_BYTES = 1024 * 1024
_MAX_GEOMETRY_BYTES = 16 * 1024 * 1024
_MAX_TEXTURE_BYTES = 8 * 1024 * 1024


def _resource_parts(name: str) -> tuple[str, ...]:
    parts = tuple(name.split("/"))
    if any(
        not part or part in (".", "..") or part.endswith((".", " "))
        or any(char in '\\:<>"|?*' or ord(char) < 32 for char in part)
        for part in parts
    ):
        raise ValueError(f"skin pack contains an unsafe resource path {name!r}")
    return parts


def _read_limited(source: BinaryIO, name: str, limit: int) -> bytes:
    data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"skin pack resource {name!r} exceeds {limit} bytes")
    return data


def _read_directory(root: Path, name: str, limit: int) -> bytes:
    path = root.joinpath(*_resource_parts(name))
    try:
        path = path.resolve()
    except RuntimeError as error:
        # Python 3.12 reports symlink loops as RuntimeError.
        raise ValueError(f"skin pack resource {name!r} cannot be resolved") from error
    if not path.is_relative_to(root):
        raise ValueError(f"skin pack resource {name!r} is outside the pack directory")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"skin pack resource {name!r} must be a regular file")
    if info.st_size > limit:
        raise ValueError(f"skin pack resource {name!r} exceeds {limit} bytes")
    with path.open("rb") as source:
        return _read_limited(source, name, limit)


def _archive_entries(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    if len(archive.infolist()) > _MAX_ARCHIVE_ENTRIES:
        raise ValueError(f"skin pack archive exceeds {_MAX_ARCHIVE_ENTRIES} entries")
    entries = {}
    for info in archive.infolist():
        name = info.orig_filename.removesuffix("/") if info.is_dir() else info.orig_filename
        parts = _resource_parts(name)
        key = tuple(part.casefold() for part in parts)
        if key in entries:
            raise ValueError(f"skin pack archive contains conflicting paths for {name!r}")
        entries[key] = (parts, info)

    files = {}
    previous_key, previous_parts = (), ()
    for key in sorted(entries):
        parts, info = entries[key]
        # Sorting path components puts every directory's contents next to it.
        for left, right, left_part, right_part in zip(previous_key, key, previous_parts, parts):
            if left != right:
                break
            if left_part != right_part:
                raise ValueError(f"skin pack archive contains conflicting paths for {info.orig_filename!r}")
        if previous_key and key[:len(previous_key)] == previous_key and not entries[previous_key][1].is_dir():
            raise ValueError(f"skin pack archive contains conflicting paths for {info.orig_filename!r}")
        if not info.is_dir():
            files[info.orig_filename] = info
        previous_key, previous_parts = key, parts
    return files


def _read_archive(archive: zipfile.ZipFile, entries: dict[str, zipfile.ZipInfo], name: str, limit: int) -> bytes:
    _resource_parts(name)
    info = entries.get(name)
    if info is None:
        raise FileNotFoundError(f"skin pack resource {name!r} is missing from the archive")
    if info.file_size > limit:
        raise ValueError(f"skin pack resource {name!r} exceeds {limit} bytes")
    if (
        stat.S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1
        or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
    ):
        raise ValueError(f"skin pack resource {name!r} must be a plain stored or deflated file")
    with archive.open(info) as source:
        return _read_limited(source, name, limit)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value}")


def _json_object(data: bytes | str, label: str) -> dict:
    try:
        if isinstance(data, bytes):
            data = data.decode("utf-8-sig")
        else:
            data.encode("utf-8")
        values = json.loads(data, object_pairs_hook=_unique_object, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{label} must be valid UTF-8 JSON") from error
    if not isinstance(values, dict):
        raise ValueError(f"{label} must contain a JSON object")
    return values


def _select_entry(metadata: dict, entry: str | None) -> dict:
    skins = metadata.get("skins")
    if not isinstance(skins, list) or not skins:
        raise ValueError("skins.json must contain at least one skin entry")
    skins_by_name = {}
    for skin in skins:
        name = skin.get("localization_name") if isinstance(skin, dict) else None
        if not isinstance(name, str) or not name.strip():
            raise ValueError("each skin pack entry must define a localization_name")
        if name in skins_by_name:
            raise ValueError(f"skin pack contains duplicate localization_name {name!r}")
        skins_by_name[name] = skin
    if entry is None and len(skins_by_name) == 1:
        return skins[0]
    if entry not in skins_by_name:
        available = ", ".join(map(repr, skins_by_name))
        if entry is None:
            raise ValueError(f"skin pack contains multiple entries, specify entry using one of {available}")
        raise ValueError(f"skin pack entry {entry!r} is unknown, choose one of {available}")
    return skins_by_name[entry]


def _geometry_names(identifier: str) -> tuple[str, tuple[str, ...]]:
    # Legacy keys may append one or more base models after the identifier.
    name, *parents = identifier.split(":geometry.")
    return name, tuple(f"geometry.{parent}" for parent in parents)


def _select_geometry(document: dict, requested: str) -> tuple[str, str]:
    legacy = [(key, model, False) for key, model in document.items() if key.startswith("geometry.")]
    modern = document.get("minecraft:geometry", [])
    if not isinstance(modern, list):
        raise ValueError("geometry.json minecraft:geometry must be an array")
    definitions = {}
    for key, model, is_modern in legacy + [(_modern_identifier(model), model, True) for model in modern]:
        name, parents = _geometry_names(key)
        if name in definitions:
            raise ValueError(f"geometry.json contains duplicate geometry {name!r}")
        definitions[name] = key, model, is_modern, parents

    name, parents = _geometry_names(requested)
    if name not in definitions or (parents and requested != definitions[name][0]):
        raise ValueError(f"geometry.json does not define skin geometry {requested!r}")
    needed = {}
    pending = [name]
    while pending:
        dependency = pending.pop()
        if dependency in needed:
            continue
        if dependency not in definitions:
            if dependency in _BUILTIN_GEOMETRIES:
                continue
            raise ValueError(f"geometry.json does not define base geometry {dependency!r}")
        bases = definitions[dependency][3]
        needed[dependency] = bases
        pending.extend(bases)
    try:
        TopologicalSorter(needed).prepare()
    except CycleError as error:
        raise ValueError("geometry.json contains cyclic skin geometry inheritance") from error

    selected = {"format_version": document["format_version"]} if "format_version" in document else {}
    for geometry, (key, model, is_modern, _) in definitions.items():
        if geometry in needed:
            if not isinstance(model, dict):
                raise ValueError(f"geometry.json geometry {key!r} must be an object")
            if is_modern:
                selected.setdefault("minecraft:geometry", []).append(model)
            else:
                selected[key] = model
    try:
        return name, json.dumps(selected, separators=(",", ":"), allow_nan=False)
    except (ValueError, RecursionError) as error:
        raise ValueError("geometry.json contains invalid geometry data") from error


def _modern_identifier(model: object) -> str:
    description = model.get("description") if isinstance(model, dict) else None
    key = description.get("identifier") if isinstance(description, dict) else None
    if not isinstance(key, str) or not key.strip():
        raise ValueError("each minecraft:geometry model must define a description identifier")
    return key


def _load_entry(read: Callable[[str, int], bytes], entry: str | None) -> tuple[bytes, str, str | None]:
    manifest = _json_object(read("manifest.json", _MAX_METADATA_BYTES), "manifest.json")
    modules = manifest.get("modules")
    if not isinstance(modules, list) or not any(
        isinstance(module, dict) and module.get("type") == "skin_pack" for module in modules
    ):
        raise ValueError("manifest.json must declare a skin_pack module")
    skin = _select_entry(_json_object(read("skins.json", _MAX_METADATA_BYTES), "skins.json"), entry)
    texture = skin.get("texture")
    geometry = skin.get("geometry")
    if not isinstance(texture, str) or not texture.lower().endswith(".png"):
        raise ValueError("skin pack entry must specify a PNG texture")
    if not isinstance(geometry, str) or not geometry.startswith("geometry.") or geometry == "geometry.":
        raise ValueError("skin pack entry must specify a geometry identifier")
    pixels = read(texture, _MAX_TEXTURE_BYTES)
    if geometry in _CLASSIC_GEOMETRIES:
        return pixels, geometry, None
    document = _json_object(read("geometry.json", _MAX_GEOMETRY_BYTES), "geometry.json")
    geometry, data = _select_geometry(document, geometry)
    return pixels, geometry, data


def _load_pack(path: Path, entry: str | None) -> tuple[bytes, str, str | None]:
    if entry is not None and (not isinstance(entry, str) or not entry.strip()):
        raise ValueError("skin pack entry must be a localization_name")
    source_mode = path.stat().st_mode
    if stat.S_ISDIR(source_mode):
        root = path.resolve()
        return _load_entry(lambda name, limit: _read_directory(root, name, limit), entry)
    if path.suffix.lower() != ".mcpack" or not stat.S_ISREG(source_mode):
        raise ValueError("skin pack must be an .mcpack archive or a directory")
    try:
        with path.open("rb") as source:
            if source.seek(0, SEEK_END) > _MAX_ARCHIVE_BYTES:
                raise ValueError(f"skin pack archive exceeds {_MAX_ARCHIVE_BYTES} bytes")
            with zipfile.ZipFile(source) as archive:
                entries = _archive_entries(archive)
                return _load_entry(lambda name, limit: _read_archive(archive, entries, name, limit), entry)
    except (zipfile.BadZipFile, zlib.error, StructError, EOFError, UnicodeError, NotImplementedError) as error:
        raise ValueError("skin pack must be a valid ZIP archive") from error
