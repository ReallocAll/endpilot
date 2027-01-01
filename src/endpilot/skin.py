"""Bedrock skin snapshots and local textures and geometry for submission."""

import hashlib
import json
import warnings
from dataclasses import dataclass, field
from io import BytesIO
from os import SEEK_CUR, PathLike
from pathlib import Path
from struct import error as StructError
from struct import unpack
from typing import BinaryIO, Literal, Self
from uuid import UUID

from ._skin_pack import _SLIM_GEOMETRY, _WIDE_GEOMETRY, _json_object, _load_pack


_SKIN_WIDTH = 64
_SOLID_SKIN_HEIGHT = 32
_CLASSIC_PNG_SIZES = ((64, 32), (64, 64), (128, 128))
_BLACK_RGBA = b"\x00\x00\x00\xff"
_PNG_IEND_CRC = b"\xaeB`\x82"
_SkinModel = Literal["wide", "slim"]


@dataclass(frozen=True, slots=True)
class PlayerCapeSnapshot:
    """The cape ID and image reported by the server, including an empty image."""

    id: str
    width: int
    height: int
    rgba: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.rgba, bytes):
            raise TypeError("cape RGBA must be immutable bytes")


@dataclass(frozen=True, slots=True)
class PlayerSkinSnapshot:
    """The skin image and metadata reported by the server.

    A report can contain a cape with an empty base skin image.
    Cape fields absent from the source produce ``cape=None``. A reported empty
    cape has an empty ID, zero dimensions and empty RGBA bytes.
    """

    skin_id: str
    width: int
    height: int
    rgba: bytes = field(repr=False)
    model: _SkinModel | None
    resource_patch: str
    cape: PlayerCapeSnapshot | None = field(default=None, kw_only=True)


def _player_cape_snapshot(skin) -> PlayerCapeSnapshot | None:
    cape_id = getattr(skin, "cape_id", None)
    image = getattr(skin, "cape_image", None)
    if image is None:
        width = getattr(skin, "cape_image_width", None)
        height = getattr(skin, "cape_image_height", None)
        rgba = getattr(skin, "cape_image_bytes", None)
    else:
        width = getattr(image, "width", None)
        height = getattr(image, "height", None)
        rgba = getattr(image, "image_bytes", None)
    if cape_id is None or width is None or height is None or rgba is None:
        return None
    return PlayerCapeSnapshot(str(cape_id), int(width), int(height), bytes(rgba))


def _player_skin_snapshot(skin) -> PlayerSkinSnapshot | None:
    if skin is None:
        return None
    image = getattr(skin, "skin_image", None)
    if image is None:
        # Older bindings expose the image and model directly on SerializedSkinRef.
        width, height, rgba = int(skin.image_width), int(skin.image_height), bytes(skin.image_bytes)
        arm_size = getattr(skin, "arm_size", None)
    else:
        width, height, rgba = int(image.width), int(image.height), bytes(image.image_bytes)
        arm_size = skin.arm_size_type
    skin_id = str(skin.id)
    cape = _player_cape_snapshot(skin)
    if not skin_id and width == height == 0 and not rgba:
        if cape is None or (not cape.id and cape.width == cape.height == 0 and not cape.rgba):
            return None
    model = {"WIDE": "wide", "SLIM": "slim"}.get(getattr(arm_size, "name", None))
    return PlayerSkinSnapshot(skin_id, width, height, rgba, model, str(skin.resource_patch), cape=cape)


def _validate_model(model: _SkinModel) -> None:
    if not isinstance(model, str) or model not in ("wide", "slim"):
        raise ValueError("skin model must be 'wide' or 'slim'")


def _resource_patch(model: _SkinModel, geometry_name: str | None = None) -> str:
    if geometry_name is None:
        geometry_name = _SLIM_GEOMETRY if model == "slim" else _WIDE_GEOMETRY
    return json.dumps({"geometry": {"default": geometry_name}}, separators=(",", ":"))


def _verify_png_end(source: BinaryIO) -> None:
    # Pillow verifies chunk CRCs up to IEND. Walk the chunk headers to check its
    # CRC while allowing file metadata beyond the PNG datastream.
    source.seek(8)
    while True:
        length, name = unpack(">I4s", source.read(8))
        if name == b"IEND":
            break
        source.seek(length + 4, SEEK_CUR)
    if length != 0 or source.read(4) != _PNG_IEND_CRC:
        raise ValueError("skin PNG must contain a valid IEND chunk")


def _pillow_image_module():
    try:
        from PIL import Image
    except ModuleNotFoundError as error:
        if error.name != "PIL":
            raise
        raise ImportError("PNG skins require Pillow. Check the EndPilot installation.") from error
    return Image


def _decode_png(source: BinaryIO, Image) -> tuple[bytes, int, int]:
    try:
        with Image.open(source, formats=("PNG",)) as image:
            if image.size not in _CLASSIC_PNG_SIZES:
                raise ValueError("skin PNG must be 64×32, 64×64 or 128×128 pixels")
            if image.get_format_mimetype() == "image/apng":
                raise ValueError("skin PNG must be a static image")
            image.verify()

        _verify_png_end(source)
        # The PNG IHDR bit depth is lost when Pillow reduces 16-bit pixels.
        source.seek(24)
        bit_depth, = source.read(1)
        if bit_depth > 8:
            raise ValueError("skin PNG must use at most 8 bits per color sample")
        source.seek(0)
        with Image.open(source, formats=("PNG",)) as image:
            transparent = image.info.get("transparency")
            if image.mode == "L" and bit_depth in (2, 4) and transparent is not None:
                # Pillow expands grayscale pixels to a byte but may leave tRNS unscaled.
                max_sample = (1 << bit_depth) - 1
                if transparent <= max_sample:
                    image.info["transparency"] = transparent * (255 // max_sample)
            return image.convert("RGBA").tobytes(), image.width, image.height
    except (Image.DecompressionBombError, IndexError, OSError, StructError, SyntaxError) as error:
        raise ValueError("skin must be a valid PNG") from error


@dataclass(frozen=True, slots=True)
class Skin:
    """An immutable skin with RGBA bytes in PNG row order and optional model geometry."""

    rgba: bytes = field(repr=False)
    model: _SkinModel = field(default="wide", kw_only=True)
    width: int = field(default=64, kw_only=True)
    height: int = field(default=64, kw_only=True)
    geometry_name: str | None = field(default=None, kw_only=True)
    geometry_data: str | None = field(default=None, repr=False, kw_only=True)

    def __post_init__(self) -> None:
        _validate_model(self.model)
        dimensions = (self.width, self.height)
        if any(type(value) is not int for value in dimensions) or dimensions not in _CLASSIC_PNG_SIZES:
            raise ValueError("skin dimensions must be 64×32, 64×64 or 128×128 pixels")
        if not isinstance(self.rgba, bytes):
            raise TypeError("skin RGBA must be immutable bytes")
        if len(self.rgba) != self.width * self.height * 4:
            raise ValueError(f"skin RGBA must contain exactly {self.width}×{self.height} pixels")
        if self.geometry_name is not None or self.geometry_data is not None:
            if (
                not isinstance(self.geometry_name, str) or not self.geometry_name.strip()
                or not isinstance(self.geometry_data, str)
            ):
                raise ValueError("skin geometry requires a name and a JSON string")
            try:
                self.geometry_name.encode("utf-8")
            except UnicodeError as error:
                raise ValueError("skin geometry name must be valid UTF-8") from error
            _json_object(self.geometry_data, "skin geometry data")

    @classmethod
    def from_png(cls, path: str | PathLike[str], *, model: _SkinModel = "wide") -> Self:
        """Read a 64×32, 64×64 or 128×128 static PNG with up to 8 bits per color sample."""
        _validate_model(model)
        image_module = _pillow_image_module()
        with open(path, "rb") as source:
            rgba, width, height = _decode_png(source, image_module)
        return cls(rgba, model=model, width=width, height=height)

    @classmethod
    def from_pack(
        cls, path: str | PathLike[str], *, entry: str | None = None, preserve_geometry_version: bool = False,
    ) -> Self:
        """Load from an .mcpack archive or pack root. Multi-skin packs need a localization name.

        Modern 1.11.0 geometry is loaded as 1.12.0 for compatibility when the
        selected model has no legacy definitions. Set ``preserve_geometry_version``
        to keep the pack's declared version in the snapshot.
        """
        texture, name, geometry = _load_pack(Path(path), entry)
        data = None
        upgraded = False
        if geometry is not None:
            upgraded = (
                not preserve_geometry_version and geometry.get("format_version") == "1.11.0"
                and bool(geometry.get("minecraft:geometry"))
                and not any(key.startswith("geometry.") for key in geometry)
            )
            if upgraded:
                geometry["format_version"] = "1.12.0"
            try:
                data = json.dumps(geometry, separators=(",", ":"), allow_nan=False)
            except (ValueError, RecursionError) as error:
                raise ValueError("geometry.json contains invalid geometry data") from error
        model = "slim" if name == _SLIM_GEOMETRY else "wide"
        rgba, width, height = _decode_png(BytesIO(texture), _pillow_image_module())
        skin = cls(
            rgba, model=model, width=width, height=height,
            geometry_name=name if data is not None else None, geometry_data=data,
        )
        if upgraded:
            warnings.warn(
                "Loaded skin geometry as 1.12.0 for Bedrock compatibility (declared 1.11.0). "
                "Set preserve_geometry_version=True to keep the declared version.",
                stacklevel=2,
            )
        return skin

    def _id_for(self, player_uuid: UUID) -> str:
        description = f"{self.model}:{self.width}x{self.height}:".encode("ascii")
        digest = hashlib.sha256(description + self.rgba)
        if self.geometry_data is not None:
            digest.update(_resource_patch(self.model, self.geometry_name).encode("utf-8"))
            digest.update(self.geometry_data.encode("utf-8"))
        return f"endpilot.{player_uuid}.{digest.hexdigest()}"
