import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import photo_rename as pr


class TestPhotoRename(unittest.TestCase):
    def test_camera_normalization_and_aliases(self):
        aliases = {"sony|ilce-7cr": "Sony-a7CR", "samsung-sm-g925a": "Galaxy-S6"}
        self.assertEqual(pr.normalize_camera_name("SONY", "ILCE-7CR", aliases), "Sony-a7CR")
        self.assertEqual(pr.normalize_camera_name("samsung", "SAMSUNG-SM-G925A", aliases), "Galaxy-S6")
        self.assertEqual(pr.normalize_camera_name("Apple", "iPhone 16 Pro Max", aliases), "iPhone-16-Pro-Max")
        self.assertEqual(pr.normalize_camera_name("Canon", "Canon EOS 6D", aliases), "Canon-EOS-6D")
        self.assertEqual(pr.normalize_camera_name("NIKON CORPORATION", "NIKON D7500", aliases), "Nikon-D7500")
        self.assertEqual(pr.normalize_camera_name("", "", aliases), "")

    def test_paired_raw_live_photo_and_aae_sidecar(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            arw = d / "DSC01976.ARW"
            jpg = d / "DSC01976.JPG"
            aae = d / "DSC01976.AAE"
            for p in (arw, jpg, aae):
                p.write_bytes(b"data")

            meta = {
                str(jpg.resolve()): {"DateTimeOriginal": "2024:12:25 14:30:12", "Make": "SONY", "Model": "ILCE-7CR"},
                str(arw.resolve()): {"DateTimeOriginal": "2024:12:25 14:30:12", "Make": "SONY", "Model": "ILCE-7CR"},
            }
            aliases = {"sony|ilce-7cr": "Sony-a7CR"}
            planned = pr.plan_directory_renames(d, [arw, jpg, aae], meta, aliases)
            names = {r["old_name"]: r["new_name"] for r in planned}
            self.assertEqual(names["DSC01976.ARW"], "20241225-143012_Sony-a7CR.arw")
            self.assertEqual(names["DSC01976.JPG"], "20241225-143012_Sony-a7CR.jpg")
            self.assertEqual(names["DSC01976.AAE"], "20241225-143012_Sony-a7CR.aae")

    def test_burst_subsec_and_seq_fallback_and_undo(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            p1 = d / "IMG_0001.JPG"
            p2 = d / "IMG_0002.JPG"
            p3 = d / "IMG_0003.JPEG"
            p4 = d / "IMG_0004.JPG"
            for i, p in enumerate((p1, p2, p3, p4)):
                p.write_bytes(f"img{i}".encode())

            meta = {
                str(p1.resolve()): {"DateTimeOriginal": "2025:05:19 09:22:42", "SubSecTimeOriginal": "082", "Make": "Apple", "Model": "iPhone 16 Pro Max"},
                str(p2.resolve()): {"DateTimeOriginal": "2025:05:19 09:22:42", "SubSecTimeOriginal": "341", "Make": "Apple", "Model": "iPhone 16 Pro Max"},
                str(p3.resolve()): {"DateTimeOriginal": "2025:05:19 09:22:42", "Make": "Apple", "Model": "iPhone 16 Pro Max"},
                str(p4.resolve()): {"DateTimeOriginal": "2025:05:19 09:22:42", "Make": "Apple", "Model": "iPhone 16 Pro Max"},
            }
            planned = pr.plan_directory_renames(d, [p1, p2, p3, p4], meta, {})
            executed = pr.execute_directory_renames(planned, dry_run=False)
            names = {r["old_name"]: r["new_name"] for r in executed}

            self.assertEqual(names["IMG_0001.JPG"], "20250519-092242.082_iPhone-16-Pro-Max.jpg")
            self.assertEqual(names["IMG_0002.JPG"], "20250519-092242.341_iPhone-16-Pro-Max.jpg")
            self.assertEqual(names["IMG_0003.JPEG"], "20250519-092242_iPhone-16-Pro-Max.jpg")
            self.assertEqual(names["IMG_0004.JPG"], "20250519-092242_iPhone-16-Pro-Max-02.jpg")
            self.assertEqual(len({p.name for p in d.iterdir()}), 4)

            log = d / "undo.jsonl"
            log.write_text("\n".join(json.dumps(r) for r in executed) + "\n", encoding="utf-8")
            pr.run_undo(log, dry_run=False)
            self.assertEqual(sorted(p.name for p in d.iterdir() if p.name != "undo.jsonl"), ["IMG_0001.JPG", "IMG_0002.JPG", "IMG_0003.JPEG", "IMG_0004.JPG"])

    def test_is_standardized_name(self):
        self.assertTrue(pr.is_standardized_name("20260517-082916_Sony-a7CR.jpg"))
        self.assertTrue(pr.is_standardized_name("20100511-111437.16_Nikon-D200.jpg"))
        self.assertTrue(pr.is_standardized_name("20250519-092242_iPhone-16-Pro-Max-02.jpg"))
        self.assertTrue(pr.is_standardized_name("20130813-134520.mp4"))
        self.assertFalse(pr.is_standardized_name("20260517-082916_Sony-a7CR.JPG"))
        self.assertFalse(pr.is_standardized_name("20260517-082916_Sony-a7CR.jpeg"))
        self.assertFalse(pr.is_standardized_name("IMG_1234.jpg"))
        self.assertFalse(pr.is_standardized_name("20201117_213043_IMG_3464.jpg"))


if __name__ == "__main__":
    unittest.main()
