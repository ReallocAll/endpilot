import hashlib
import json
import unittest
import warnings
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZipFile

from endpilot import Skin
from endpilot.skin import _resource_patch
from test_skin import SLIM, WIDE, _png, _texture


def _entry(name, geometry=WIDE, texture="skin.png"):
    return {"localization_name": name, "geometry": geometry, "texture": texture, "type": "free"}


class SkinGeometryTests(unittest.TestCase):
    def test_geometry_metadata_has_valid_json_and_changes_skin_id(self):
        pixels = bytes(64 * 64 * 4)
        player = UUID(int=1)
        classic = Skin(pixels)
        classic_hash = hashlib.sha256(b"wide:64x64:" + pixels).hexdigest()
        self.assertEqual(classic._id_for(player), f"endpilot.{player}.{classic_hash}")
        self.assertEqual(_resource_patch("wide"), '{"geometry":{"default":"geometry.humanoid.custom"}}')
        self.assertEqual(_resource_patch("slim"), '{"geometry":{"default":"geometry.humanoid.customSlim"}}')

        name = 'geometry.example"\\'
        models = {
            name: {"bones": []},
            "geometry.other": {"bones": []},
        }
        geometry = Skin(pixels, geometry_name=name, geometry_data=json.dumps(models))
        renamed = Skin(pixels, geometry_name="geometry.other", geometry_data=json.dumps(models))
        models[name]["bones"].append({"name": "head"})
        edited = Skin(pixels, geometry_name=name, geometry_data=json.dumps(models))
        self.assertEqual(json.loads(_resource_patch("wide", name)), {"geometry": {"default": name}})
        self.assertEqual(len({skin._id_for(player) for skin in (classic, geometry, renamed, edited)}), 4)

        for fields, message in (
            ({"geometry_name": name}, "requires a name and a JSON string"),
            ({"geometry_data": "{}"}, "requires a name and a JSON string"),
            ({"geometry_name": name, "geometry_data": b"{}"}, "requires a name and a JSON string"),
            ({"geometry_name": name, "geometry_data": "[]"}, "JSON object"),
            ({"geometry_name": name, "geometry_data": '{"value":NaN}'}, "valid UTF-8 JSON"),
            ({"geometry_name": "\ud800", "geometry_data": "{}"}, "valid UTF-8"),
        ):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, message):
                Skin(pixels, **fields)


@unittest.skipUnless(find_spec("PIL"), "install the skin extra")
class SkinPackTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "directory"
        self.root.mkdir()
        self.archive = self.root.with_suffix(".mcpack")
        self.pixels = _texture(51)
        self.png = _png(64, 64, self.pixels)
        (self.root / "skin.png").write_bytes(self.png)
        (self.root / "manifest.json").write_bytes(b'{"modules":[{"type":"skin_pack"}]}')

    def pack(self, entries, geometry=None, *, extra_members=()):
        (self.root / "skins.json").write_bytes(json.dumps({"skins": entries}).encode("utf-8"))
        if geometry is not None:
            (self.root / "geometry.json").write_bytes(json.dumps(geometry).encode("utf-8"))
        with ZipFile(self.archive, "w", compression=ZIP_DEFLATED) as archive:
            for file in self.root.rglob("*"):
                if file.is_file():
                    archive.write(file, file.relative_to(self.root).as_posix())
            for name, content in extra_members:
                archive.writestr(name, content)
        return self.root, self.archive

    def test_selection_loads_only_the_requested_resources(self):
        (self.root / "geometry.json").write_bytes(b"unused malformed JSON")
        sources = self.pack([_entry("normal", SLIM), _entry("unavailable", "geometry.other", "missing.png")])
        expected = Skin.from_png(self.root / "skin.png", model="slim")
        for source in sources:
            with self.subTest(source=source):
                self.assertEqual(Skin.from_pack(source, entry="normal"), expected)
                with self.assertRaisesRegex(ValueError, "multiple entries.*normal.*unavailable"):
                    Skin.from_pack(source)
                with self.assertRaisesRegex(ValueError, "entry 'typo' is unknown"):
                    Skin.from_pack(source, entry="typo")
                with self.assertRaisesRegex(FileNotFoundError, "missing.png"):
                    Skin.from_pack(source, entry="unavailable")

        for source in self.pack([_entry("normal", SLIM), _entry("normal")]):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "duplicate localization_name"):
                Skin.from_pack(source, entry="normal")

    def test_legacy_model_keeps_cubes_mesh_and_transitive_bases(self):
        name = "geometry.legacy"
        key = f"{name}:geometry.base"
        base = "geometry.base:geometry.ancestor"
        ancestor = "geometry.ancestor:geometry.humanoid"
        selected_model = {
            "texturewidth": 64,
            "textureheight": 64,
            "bones": [{
                "name": "head",
                "cubes": [{"origin": [-4, 20, -4], "size": [8, 8, 8], "uv": [128, 0]}],
                "poly_mesh": {"positions": [[0, 0, 0]], "normals": [[0, 1, 0]], "uvs": [[1.5, 0]]},
            }],
        }
        selected_geometry = {"format_version": "1.8.0", key: selected_model, base: {"bones": []}, ancestor: {}}
        all_geometry = {**selected_geometry, "geometry.unrelated": {"bones": [{"name": "discard"}]}}
        directory, pack = self.pack([_entry("legacy", name)], all_geometry)
        skin = Skin.from_pack(directory)
        self.assertEqual(skin, Skin.from_pack(pack, entry="legacy"))
        self.assertEqual((skin.model, skin.geometry_name, skin.rgba), ("wide", name, b"".join(self.pixels)))
        self.assertEqual(json.loads(skin.geometry_data), selected_geometry)
        self.assertEqual(Skin.from_pack(pack)._id_for(UUID(int=0)), skin._id_for(UUID(int=0)))

    def test_modern_model_keeps_declared_texture_size_mismatch(self):
        selected = {
            "description": {"identifier": "geometry.modern", "texture_width": 32, "texture_height": 32},
            "bones": [{"name": "body", "poly_mesh": {"positions": [[1, 2, 3]]}}],
        }
        unrelated = {"description": {"identifier": "geometry.unrelated"}, "bones": []}
        document = {"format_version": "1.12.0", "minecraft:geometry": [unrelated, selected]}
        for source in self.pack([_entry("modern", "geometry.modern")], document):
            with self.subTest(source=source):
                skin = Skin.from_pack(source)
                self.assertEqual((skin.width, skin.height, skin.geometry_name), (64, 64, "geometry.modern"))
                self.assertEqual(json.loads(skin.geometry_data), {
                    **document, "minecraft:geometry": [selected],
                })

    def test_missing_ambiguous_and_cyclic_geometry_fail(self):
        for geometry, message in (
            ({"geometry.unrelated": {}}, "does not define skin geometry"),
            ({"geometry.selected:geometry.missing": {}}, "does not define base geometry"),
            ({"geometry.selected:geometry.base": {}, "geometry.base:geometry.selected": {}}, "cyclic"),
            ({"geometry.selected": {}, "minecraft:geometry": [
                {"description": {"identifier": "geometry.selected"}},
            ]}, "duplicate geometry"),
        ):
            for source in self.pack([_entry("selected", "geometry.selected")], geometry):
                with self.subTest(source=source, message=message), self.assertRaisesRegex(ValueError, message):
                    Skin.from_pack(source)

    def test_manifest_requires_a_skin_pack_module(self):
        manifest = self.root / "manifest.json"
        manifest.write_bytes(b'{"modules":[{"type":"resources"},{"type":"skin_pack"}]}')
        for source in self.pack([_entry("test")]):
            with self.subTest(source=source):
                self.assertEqual(Skin.from_pack(source).rgba, b"".join(self.pixels))

        for content, message in (
            (b'{"modules":[{"type":"resources"}]}', "skin_pack module"),
            (b'{"modules":{"type":"skin_pack"}}', "skin_pack module"),
            (b'{"modules":[{"type":"skin_pack","type":"skin_pack"}]}', "valid UTF-8 JSON"),
        ):
            manifest.write_bytes(content)
            for source in self.pack([_entry("test")]):
                with self.subTest(source=source, content=content), self.assertRaisesRegex(ValueError, message):
                    Skin.from_pack(source)

        manifest.unlink()
        for source in self.pack([_entry("test")]):
            with self.subTest(source=source), self.assertRaisesRegex(FileNotFoundError, "manifest.json"):
                Skin.from_pack(source)

    def test_unsafe_texture_paths_fail_for_either_source(self):
        (self.root.parent / "outside.png").write_bytes(self.png)
        for texture in ("../outside.png", "/outside.png", "C:/outside.png", "sub\\skin.png", "skin.png\0.png"):
            for source in self.pack([_entry("test", texture=texture)]):
                with self.subTest(source=source, texture=texture), self.assertRaisesRegex(ValueError, "unsafe"):
                    Skin.from_pack(source)

    def test_directory_texture_cannot_follow_a_link_outside_pack(self):
        outside = self.root.parent / "outside.png"
        outside.write_bytes(self.png)
        directory, _ = self.pack([_entry("test", texture="link.png")])
        try:
            (directory / "link.png").symlink_to(outside)
        except OSError as error:
            self.skipTest(f"cannot create a symbolic link: {error}")
        with self.assertRaisesRegex(ValueError, "outside the pack directory"):
            Skin.from_pack(directory)

    def test_archive_conflicts_fail_even_when_members_are_unused(self):
        for members, message in (
            ([("skin.png", b"duplicate")], "conflicting paths"),
            ([("SKIN.PNG", b"case alias")], "conflicting paths"),
            ([("skin.png/child.png", b"file as directory")], "conflicting paths"),
            ([("sub/one.png", b""), ("SUB/two.png", b"")], "conflicting paths"),
            ([("unused/../outside.png", b"directory traversal")], "unsafe resource path"),
        ):
            with self.subTest(members=members), warnings.catch_warnings():
                warnings.filterwarnings("ignore", message="Duplicate name:", category=UserWarning)
                _, archive = self.pack([_entry("test")], extra_members=members)
                with self.assertRaisesRegex(ValueError, message):
                    Skin.from_pack(archive)

    def test_oversized_resources_and_invalid_archives_fail_with_value_error(self):
        (self.root / "oversized.png").write_bytes(b"\0" * (8 * 1024 * 1024 + 1))
        for source in self.pack([_entry("test", texture="oversized.png")]):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "oversized.png.*exceeds"):
                Skin.from_pack(source)
        self.archive.write_bytes(b"not an archive")
        with self.assertRaisesRegex(ValueError, "valid ZIP archive"):
            Skin.from_pack(self.archive)
