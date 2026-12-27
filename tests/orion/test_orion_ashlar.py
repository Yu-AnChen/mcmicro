"""Orion CLI compatibility tests, plus raw pixel tests in the Athena environment.

Run with python -m unittest discover -s tests/orion -p test_orion_ashlar.py.
"""

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bin"))
import orion_ashlar as adapter

try:
    import ashlar
except ImportError:
    ashlar = None


class CommandTests(unittest.TestCase):
    inputs: ClassVar[list] = ["--images", "a 1.tif", "b.tif", "--output", "my sample.ome.tif"]
    fields: ClassVar[list] = ["--ffp", "f1", "f2", "--dfp", "shared"]

    def test_reject_missing_profile(self):
        with self.assertRaises(ValueError):
            adapter.main(["--images", "a", "b", "c", "--output", "out", "--ffp", "f1", "f2"])

    @patch("shutil.which", return_value=None)
    def test_standard_ashlar(self, _):
        with patch("os.execvp", side_effect=SystemExit) as run, self.assertRaises(SystemExit):
            adapter.main(self.inputs + self.fields)
        run.assert_called_once_with(
            "ashlar", ["ashlar", "-o", self.inputs[-1], *self.inputs[1:3], *self.fields]
        )

    @patch("shutil.which", return_value="/app/rcashlar-orion")
    def test_native_orion_versions(self, _):
        for flag in ("--output", "--output-path"):
            with (
                self.subTest(flag=flag),
                patch.dict(sys.modules, ashlar=SimpleNamespace(__version__="new")),
                patch("subprocess.check_output", return_value=f"{flag} --ffp --dfp"),
                patch("os.execv", side_effect=SystemExit) as run,
                self.assertRaises(SystemExit),
            ):
                adapter.main(self.inputs + self.fields + ["--", "--n-jobs", "2"])
            self.assertEqual(
                run.call_args.args[1][1:],
                [flag, self.inputs[-1], *self.inputs[1:3], "--n-jobs", "2", *self.fields],
            )

    @patch("shutil.which", return_value="/app/rcashlar-orion")
    def test_unsupported_version_fails_before_registration(self, _):
        with (
            patch.dict(sys.modules, ashlar=SimpleNamespace(__version__="old")),
            patch("subprocess.check_output", return_value="--output-path"),
            patch("sys.stderr"),
            self.assertRaises(SystemExit) as error,
        ):
            adapter.main(self.inputs + self.fields)
        self.assertEqual(error.exception.code, 2)

    @patch("shutil.which", return_value="/app/rcashlar-orion")
    def test_athena_native_without_profiles(self, _):
        with (
            patch.dict(sys.modules, ashlar=SimpleNamespace(__version__="2026.5.1")),
            patch("os.execv", side_effect=SystemExit) as run,
            self.assertRaises(SystemExit),
        ):
            adapter.main(self.inputs + ["--", "--channel", "1"])
        self.assertEqual(
            run.call_args.args[1][1:], ["--output-path", self.inputs[-1], *self.inputs[1:3], "--channel", "1"]
        )

    @patch("shutil.which", return_value="/app/rcashlar-orion")
    def test_athena_broadcast_and_cycle_order(self, _):
        with (
            patch.dict(sys.modules, ashlar=SimpleNamespace(__version__="2026.5.1")),
            patch.object(adapter, "legacy_main") as run,
        ):
            adapter.main(self.inputs + self.fields)
        self.assertEqual(run.call_args.args[1:], (["f1", "f2"], ["shared", "shared"]))


@unittest.skipUnless(getattr(ashlar, "__version__", "") == "2026.5.1", "Requires rcashlar 2026.5.1")
class AthenaPixelTests(unittest.TestCase):
    def setUp(self):
        import tifffile
        from ashlar import reg

        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.image, self.flat, self.dark = [
            str(Path(tmp.name) / (name + ".ome.tif")) for name in ("image", "flat", "dark")
        ]
        y, x = np.indices((32, 48))
        # Asymmetric spatial profiles make a calibration after rotation fail.
        self.ffp = np.stack([np.where(x < 24, 1, 2), np.where(y < 16, 2, 1)]).astype("float32")
        self.dfp = np.stack([100 + x, 200 + y]).astype("float32")
        self.signal = np.stack([1000 + 2 * x, 2000 + 2 * y]).astype("uint16")
        pixels = (self.signal * self.ffp + self.dfp).astype("uint16")
        for fn, data in [(self.image, pixels), (self.flat, self.ffp), (self.dark, self.dfp)]:
            metadata = {
                "axes": "CYX",
                "PhysicalSizeX": 0.5,
                "PhysicalSizeY": 0.5,
                "Plane": {
                    "PositionX": [0, 0],
                    "PositionY": [0, 0],
                    "PositionXUnit": ["µm", "µm"],
                    "PositionYUnit": ["µm", "µm"],
                },
            }
            tifffile.imwrite(fn, data, metadata=metadata, photometric="minisblack")
        self.reg = reg

    def wrap(self, reader):
        aligner = SimpleNamespace(metadata=reader.metadata, reader=reader)
        mosaic = self.reg.Mosaic(aligner, shape=reader.metadata.size)
        return adapter.corrected_reader(mosaic, reader, self.flat, self.dark)

    def test_both_raw_decoders(self):
        from ashlar.ometiff import OmeTiffReader

        for cls in [OmeTiffReader, self.reg.BioformatsReader]:
            raw = cls(self.image)
            if isinstance(raw, OmeTiffReader):
                self.addCleanup(raw._tif.close)
            reader = self.wrap(raw)
            for c in range(2):
                np.testing.assert_array_equal(reader.read(0, c), self.signal[c])

    def test_rotate_and_crop_after_raw_correction(self):
        from ashlar.rc.preproc_reader import PreprocBioformatsReader
        from skimage.transform import rotate

        raw = PreprocBioformatsReader(self.image, angle=5, center_crop_shape=(24, 40))
        corrected = self.wrap(raw)
        for c in range(2):
            expected = rotate(self.signal[c], 5, preserve_range=True).astype("uint16")[4:-4, 4:-4]
            np.testing.assert_array_equal(corrected.read(0, c), expected)
        np.testing.assert_array_equal(raw.metadata.tile_size(0), (32, 48))
        np.testing.assert_array_equal(corrected.metadata.tile_size(0), (24, 40))
        np.testing.assert_array_equal(corrected.metadata.positions, raw.metadata.positions)

    def test_reject_bad_flat(self):
        import tifffile

        self.ffp[0, 5, 6] = 0
        tifffile.imwrite(self.flat, self.ffp, metadata={"axes": "CYX"}, photometric="minisblack")
        with self.assertRaisesRegex(ValueError, "nonpositive flat"):
            self.wrap(self.reg.BioformatsReader(self.image))


if __name__ == "__main__":
    unittest.main()
