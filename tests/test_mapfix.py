import contextlib
import io
import json
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mapfix


def uncompressed_dds(path):
    # 2x2 uncompressed 32-bit BGRA DDS.
    header = bytearray(128)
    header[:4] = b"DDS "
    struct.pack_into("<I", header, 4, 124)
    struct.pack_into("<I", header, 8, 0x100F)
    struct.pack_into("<II", header, 12, 2, 2)
    struct.pack_into("<I", header, 20, 8)
    struct.pack_into("<I", header, 76, 32)
    struct.pack_into("<II", header, 80, 0x41, 0)
    struct.pack_into("<IIIII", header, 88, 32, 0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000)
    struct.pack_into("<I", header, 108, 0x1000)
    path.write_bytes(bytes(header) + bytes([10, 80, 20, 128] * 4))


class ToolkitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.src = self.base / "source"
        self.level = self.src / "levels" / "sample"
        trees = self.level / "art" / "trees"
        trees.mkdir(parents=True)
        im = Image.new("RGBA", (32, 32), (30, 100, 40, 0))
        for x in range(16):
            for y in range(32):
                im.putpixel((x, y), (30, 100, 40, 255))
        im.save(trees / "Leaves.png")
        im.convert("RGB").save(trees / "bark.png")
        uncompressed_dds(self.level / "sign.dds")
        (trees / "tree.dae").write_text("<COLLADA/>", encoding="utf-8")
        (self.level / "info.json").write_text(json.dumps({"title": "Sample"}), encoding="utf-8")
        (self.src / "mod_info").mkdir()
        (self.src / "mod_info" / "info.json").write_text("{}", encoding="utf-8")
        (trees / "materials.cs").write_text(
            '''// Original materials
singleton Material(tree_leaves)
{
    mapTo = "tree_leaves";
    diffuseMap[0] = "levels/Industrial/art/trees/leaves.png";
    alphaTest = "1";
    alphaRef = "60";
};
singleton Material(sign)
{
    diffuseMap[0] = "../../sign.dds";
    translucent = "1";
};
singleton Material(missing)
{
    diffuseMap[0] = "absent.dds";
    alphaTest = "1";
};
new TerrainMaterial()
{
    internalName = "ground";
    diffuseMap = "bark.png";
};
''', encoding="utf-8")
        forest = self.level / "forest.cs"
        forest.write_text(
            '''datablock TSForestItemData(tree)
{
 shapeFile = "levels/sample/art/trees/missing.dae";
};
datablock TSForestItemData(tree)
{
 shapeFile = "levels/east_coast_usa/art/trees/tree.dae";
};
''', encoding="utf-8")
        self.archive = self.base / "source.zip"
        with zipfile.ZipFile(self.archive, "w") as z:
            for p in sorted(self.src.rglob("*")):
                if p.is_file():
                    z.write(p, p.relative_to(self.src).as_posix())

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mapfix.main([str(a) for a in args])
        self.assertEqual(code, 0, err.getvalue() + out.getvalue())
        return out.getvalue()

    def test_full_pipeline_and_fallback(self):
        original = self.archive.read_bytes()
        out = self.base / "fixed.zip"
        self.run_cli("all", self.archive, "--level", "sample", "-o", out, "--fallback", "generated")
        self.assertEqual(original, self.archive.read_bytes())
        with zipfile.ZipFile(out) as z:
            self.assertIsNone(z.testzip())
            names = z.namelist()
            self.assertNotIn("mod_info/info.json", names)
            self.assertNotIn(".mapfix-state.json", names)
            mats = json.loads(z.read("levels/sample/art/trees/main.materials.json"))
            leaves = mats["tree_leaves"]
            st = leaves["Stages"][0]
            color = Image.open(io.BytesIO(z.read(st["baseColorMap"].lstrip("/"))))
            opacity = Image.open(io.BytesIO(z.read(st["opacityMap"].lstrip("/"))))
            ao = Image.open(io.BytesIO(z.read(st["ambientOcclusionMap"].lstrip("/"))))
            self.assertEqual((color.mode, opacity.mode, ao.mode), ("RGB", "L", "L"))
            self.assertEqual(opacity.getextrema(), (0, 255))
            self.assertEqual(leaves["alphaRef"], 60)
            self.assertTrue(mats["sign"]["translucent"])
            self.assertIn("missing", mats)
            self.assertNotIn("levels/sample/sign.dds", names)
            forest = z.read("levels/sample/forest.cs").decode()
            self.assertEqual(forest.count("datablock TSForestItemData"), 1)
            self.assertIn("levels/sample/art/trees/tree.dae", forest)
            self.assertIn("TerrainMaterial", z.read("levels/sample/art/trees/materials.cs").decode())
            self.assertEqual(json.loads(z.read("levels/sample/info.json"))["title"], "Sample (v0.41 Fixed)")

    def test_staged_conversion_is_repeatable(self):
        work = self.base / "work"
        self.run_cli("textures", self.src, "--level", "sample", "-o", work)
        self.run_cli("convert", work, "--level", "sample", "--in-place")
        again = self.run_cli("convert", work, "--level", "sample", "--in-place")
        self.assertIn("Changes: none", again)
        self.assertTrue((self.level / "sign.dds").exists())

    def test_rejects_unsafe_archive(self):
        bad = self.base / "bad.zip"
        with zipfile.ZipFile(bad, "w") as z:
            z.writestr("../escape.txt", "bad")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(mapfix.main(["analyze", str(bad)]), 1)

    def test_does_not_overwrite_input(self):
        with contextlib.redirect_stderr(io.StringIO()):
            code = mapfix.main(["repack", str(self.archive), "-o", str(self.archive), "--overwrite"])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
