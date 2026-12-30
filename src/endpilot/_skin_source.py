"""Load local skin sources for CLI and MCP commands."""

from pathlib import Path

from .skin import Skin, _SkinModel


class _SkinSourceError(ValueError):
    """A skin source failure with a message suitable for CLI and MCP clients."""


def _is_skin_pack(path: Path) -> bool:
    return path.suffix.lower() == ".mcpack" or path.is_dir()


def _load_skin_source(
    path: str | Path, model: _SkinModel | None = None, *, entry: str | None = None, pack: bool | None = None,
    preserve_geometry_version: bool = False,
) -> Skin:
    if pack is None:
        try:
            pack = _is_skin_pack(Path(path))
        except (OSError, ValueError):
            raise _SkinSourceError("Could not inspect the skin path.") from None
    if pack and model is not None:
        raise _SkinSourceError("The arm model for a skin pack comes from its geometry.")
    if not pack and entry is not None:
        raise _SkinSourceError("A skin entry requires a .mcpack file or skin-pack directory.")
    if not pack and preserve_geometry_version:
        raise _SkinSourceError("Preserving the geometry version requires a .mcpack file or skin-pack directory.")
    try:
        if pack:
            return Skin.from_pack(path, entry=entry, preserve_geometry_version=preserve_geometry_version)
        return Skin.from_png(path, model="wide" if model is None else model)
    except ImportError:
        raise _SkinSourceError("PNG skins require Pillow. Check the EndPilot installation.") from None
    except (OSError, ValueError) as error:
        if pack:
            if isinstance(error, FileNotFoundError):
                raise _SkinSourceError("Could not read the skin pack. The pack or a required resource is missing.") from None
            if isinstance(error, OSError):
                raise _SkinSourceError("Could not read the skin pack. Check the path and permissions.") from None
            raise _SkinSourceError(f"Could not load the skin pack. {error}") from None
        raise _SkinSourceError(
            "Could not load the skin PNG. Use a readable 64x32, 64x64, or 128x128 static PNG.",
        ) from None
