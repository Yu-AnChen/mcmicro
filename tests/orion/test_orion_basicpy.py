"""Fast tests for field selection, page mapping and ordered output. No GPU or Java needed."""

import contextlib
import io
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import tifffile
from skimage.transform import resize

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bin"))
import orion_basicpy as bp


class ResizeTests(unittest.TestCase):
    def test_reduction_matches_antialiased_resize(self):
        rng = np.random.default_rng(37)
        for shape, size in [
            ((64, 64), 32),  # 2x cutoff and half-pixel centres
            ((513, 769), 128),  # fractional scales on both axes
            ((384, 640), 128),  # odd integer scales
            ((1024, 1024), 128),
            ((17, 31), 2),  # kernel reflects at both borders
        ]:
            for dtype in (np.uint8, np.uint16):
                with self.subTest(shape=shape, size=size, dtype=dtype):
                    tile = rng.integers(0, np.iinfo(dtype).max, shape, dtype=dtype)
                    expected = resize(tile, (size, size), preserve_range=True)
                    with patch.object(bp, "resize", side_effect=AssertionError("unexpected fallback")):
                        actual = bp.reduce_tile(tile, size)
                    np.testing.assert_allclose(actual, expected, rtol=1e-12, atol=1e-10)
                    np.testing.assert_array_equal(actual.astype("f4"), expected.astype("f4"))

    def test_borders_aliasing_and_intensity_range(self):
        impulse = np.zeros((87, 111), dtype=np.uint16)
        impulse[0, 0] = impulse[-1, -2] = 65535
        checker = (np.indices(impulse.shape).sum(axis=0) % 2 * 65535).astype(np.uint16)
        for tile in (impulse, checker, np.full_like(impulse, 65535), np.zeros_like(impulse)):
            expected = resize(tile, (16, 16), preserve_range=True)
            actual = bp.reduce_tile(tile, 16)
            np.testing.assert_allclose(actual, expected, rtol=1e-12, atol=1e-10)
            self.assertGreaterEqual(actual.min(), tile.min())
            self.assertLessEqual(actual.max(), tile.max())

    def test_identity_and_reference_fallback(self):
        for shape, dtype in [((8, 8), "u2"), ((4, 17), "u2"), ((10, 9), "u1"), ((33, 33), "u4")]:
            tile = np.arange(np.prod(shape), dtype=dtype).reshape(shape)
            with patch.object(bp, "_reduction_matrix", side_effect=AssertionError("unexpected reduction")):
                actual = bp.reduce_tile(tile, 8)
            np.testing.assert_array_equal(actual, resize(tile, (8, 8), preserve_range=True))

    def test_expand_zero_and_nonzero_profiles(self):
        shape = (65, 73)
        profile = np.zeros((8, 8), dtype=np.float32)
        with patch.object(bp, "resize", side_effect=AssertionError("unexpected interpolation")):
            expanded = bp.expand_profile(profile, shape)
        self.assertEqual(expanded.dtype, np.float32)
        np.testing.assert_array_equal(expanded, np.zeros(shape))
        profile[0, 1] = 5
        np.testing.assert_array_equal(bp.expand_profile(profile, shape), resize(profile, shape))


class SelectionTests(unittest.TestCase):
    def test_full_and_capped(self):
        for limit in (0, 9, 12):
            np.testing.assert_array_equal(bp.sample_fields(9, None, limit, "random", 7), np.arange(9))

    def test_spatial_strata(self):
        xy = np.indices((8, 8)).reshape(2, -1).T[::-1]
        picks = bp.sample_fields(64, xy, 4, "stratified", 42)
        self.assertEqual(set(map(tuple, xy[picks] // 4)), {(0, 0), (0, 1), (1, 0), (1, 1)})
        np.testing.assert_array_equal(picks, bp.sample_fields(64, xy, 4, "stratified", 42))

    def test_order_fallback_and_random(self):
        with self.assertLogs(bp.log, "WARNING"):
            for xy in [None, np.zeros((20, 2)), np.full((20, 2), np.nan)]:
                picks = bp.sample_fields(20, xy, 5, "stratified", 3)
                np.testing.assert_array_equal(picks // 4, np.arange(5))
        picks = bp.sample_fields(20, None, 7, "random", 3)
        self.assertEqual(len(np.unique(picks)), 7)
        np.testing.assert_array_equal(picks, bp.sample_fields(20, None, 7, "random", 3))
        self.assertFalse(np.array_equal(picks, bp.sample_fields(20, None, 7, "random", 4)))

    def test_invalid_options(self):
        base = ["-i", "file", "-o", ".", "--prefix", "out"]
        for flag, value in [
            ("--max-tiles", "1"),
            ("--workers", "0"),
            ("--seed", "-1"),
            ("--working-size", "0"),
            ("--prefix", "../file"),
        ]:
            with (
                self.subTest(flag=flag),
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                bp.parse_args([*base, flag, value])

    def test_requested_gpu_cannot_silently_run_on_cpu(self):
        with (
            patch.object(bp, "version", return_value="1.2.0"),
            patch.dict(sys.modules, jax=SimpleNamespace(default_backend=lambda: "cpu")),
            self.assertRaisesRegex(RuntimeError, "GPU requested"),
        ):
            bp.configure_device("gpu")


class LayoutTests(unittest.TestCase):
    def source(self, mapping):
        def field(data):
            return (
                f'<Image><Pixels SizeC="2" SizeY="12" SizeX="20" SizeT="1" SizeZ="1">{data}</Pixels></Image>'
            )

        first = field('<TiffData IFD="1" FirstC="0"/><TiffData IFD="0" FirstC="1"/>')
        return SimpleNamespace(ome_metadata=f"<OME>{first}{field(mapping)}</OME>", pages=range(4))

    def test_ome_permutation_and_contiguous_run(self):
        shape, fields, xy = bp.read_layout(self.source('<TiffData IFD="2" PlaneCount="2"/>'))
        self.assertEqual(shape, (2, 12, 20))
        np.testing.assert_array_equal(fields, [[1, 0], [2, 3]])
        self.assertIsNone(xy)

    def test_no_guessing_on_bad_metadata(self):
        for data in [
            '<TiffData IFD="2"/>',
            '<TiffData IFD="1" PlaneCount="2"/>',
            '<TiffData IFD="3" PlaneCount="2"/>',
            '<TiffData IFD="2" FirstT="1" PlaneCount="2"/>',
            '<TiffData IFD="2" PlaneCount="2"><UUID>other</UUID></TiffData>',
        ]:
            with self.subTest(data=data), self.assertRaises(ValueError):
                bp.read_layout(self.source(data))

    def test_read_selected_pages_once_and_keep_channel_order(self):
        class Fit:
            def __init__(self, **kwargs):
                pass

            def fit(self, data):
                self.flatfield = data.mean(axis=0)
                self.darkfield = np.zeros_like(self.flatfield)

        with TemporaryDirectory() as tmp:
            src = Path(tmp) / "two channels.pysed.ome.tif"
            with tifffile.TiffWriter(src, ome=True) as tif:
                for i in range(6):
                    tile = np.full((2, 15, 17), 10 + i, dtype=np.uint16)
                    tile[1] += 100
                    tif.write(tile, photometric="minisblack", metadata={"axes": "CYX"})
            args = bp.parse_args(
                [
                    "-i",
                    str(src),
                    "-o",
                    tmp,
                    "--prefix",
                    "out",
                    "--workers",
                    "2",
                    "--max-tiles",
                    "3",
                    "--sampling",
                    "random",
                    "--working-size",
                    "8",
                ]
            )
            selected = bp.sample_fields(6, None, 3, "random", 0)
            seen = []
            read = tifffile.TiffPage.asarray

            def capture(page, **kwargs):
                seen.append(page.index)
                return read(page, **kwargs)

            with (
                patch.object(bp, "configure_device", return_value="cpu"),
                patch.object(bp, "version", return_value="1.2.0"),
                patch.dict(sys.modules, basicpy=SimpleNamespace(BaSiC=Fit)),
                patch.object(tifffile.TiffPage, "asarray", capture),
            ):
                bp.run(args)
            self.assertEqual(sorted(seen), [i * 2 + c for i in selected for c in range(2)])
            flat = tifffile.imread(Path(tmp) / "out-ffp.ome.tif")
            self.assertEqual(flat.shape, (2, 15, 17))
            self.assertEqual(flat.dtype, np.float32)
            np.testing.assert_allclose(flat[:, 0, 0], selected.mean() + np.array([10, 110]))
            np.testing.assert_array_equal(tifffile.imread(Path(tmp) / "out-dfp.ome.tif"), np.zeros_like(flat))


if __name__ == "__main__":
    unittest.main()
