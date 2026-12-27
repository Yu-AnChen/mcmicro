"""Run with python tests/orion/test_illumination_workflow.py -v.

Requires Nextflow and the pipeline's nf-schema plugin. Set ORION_TEST_REAL=1
with the profile generator's Python dependencies installed to also fit a
synthetic two-channel OME-TIFF on CPU.
"""

import csv
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = Path(__file__).with_name("illumination_smoke.nf")


@unittest.skipUnless(shutil.which("nextflow"), "Nextflow is required")
class TestIlluminationWorkflow(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)

    def run_case(self, *, fit=True, reuse=False, partial=False, real=False):
        sheet = self.folder / "cycles.csv"
        with sheet.open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["sample", "cycle_number", "image_tiles", "dfp", "ffp"])
            # Interleave two slides and present A's cycles in reverse order.
            for sample, cycle in [("A", 2), ("B", 1), ("A", 1)]:
                image = self.folder / f"{sample}{cycle}.pysed.ome.tif"
                image.touch()
                pair = ["", ""]
                if fit and cycle == 1:
                    pair = [self.folder / f"saved-{sample}-{kind}.ome.tif" for kind in ("dfp", "ffp")]
                    for path in pair:
                        path.touch()
                    if partial and sample == "A":
                        pair[0] = ""
                writer.writerow([sample, cycle, image, *pair])

        cmd = ["nextflow", "-C", ROOT / "nextflow.config", "run", WORKFLOW]
        if not real:
            cmd.append("-stub-run")
        cmd.extend(["--input_cycle", sheet, "--outdir", self.folder / "out"])
        if fit:
            cmd.extend(["--illumination", "basicpy"])
        if reuse:
            cmd.append("--basicpy_reuse_profiles")
        if real:
            self.write_real_data()
            cmd.extend(["--basicpy_device", "cpu", "--basicpy_max_tiles", "12"])

        env = dict(os.environ, PATH=f"{ROOT / 'bin'}{os.pathsep}{os.environ['PATH']}", NXF_ANSI_LOG="false")
        result = subprocess.run(
            cmd,
            check=False,
            cwd=self.folder,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=240,
        )
        if partial:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("incomplete illumination", result.stdout.lower())
            return
        self.assertEqual(result.returncode, 0, result.stdout)
        lines = result.stdout.splitlines()
        expected_fits = (1 if reuse else 3) if fit else 0
        self.assertIn(f"FITS {expected_fits}", lines, result.stdout)
        slides = sorted(json.loads(line[6:]) for line in lines if line.startswith("SLIDE "))
        expected = []
        for sample, cycles in [("A", [1, 2]), ("B", [1])]:
            images = [f"{sample}{n}.pysed.ome.tif" for n in cycles]
            prefixes = [f"saved-{sample}" if reuse and n == 1 else f"{sample}_{n}" for n in cycles if fit]
            expected.append(
                [
                    sample,
                    images,
                    [f"{p}-dfp.ome.tif" for p in prefixes],
                    [f"{p}-ffp.ome.tif" for p in prefixes],
                ]
            )
        self.assertEqual(slides, expected)

    def write_real_data(self):
        from types import SimpleNamespace

        import numpy as np
        import tifffile
        from benchmark_basicpy import profiles, write_input

        args = SimpleNamespace(size=128, side=4, channels=2, darkfield=False)
        flat, dark = profiles(args)
        for image in self.folder.glob("*.pysed.ome.tif"):
            write_input(image, args, flat, dark)
        for path in self.folder.glob("saved-*.ome.tif"):
            field = flat if "-ffp." in path.name else dark
            tifffile.imwrite(
                path, field.astype(np.float32), photometric="minisblack", metadata={"axes": "CYX"}
            )

    def test_no_illumination(self):
        self.run_case(fit=False)

    def test_recompute_by_default(self):
        self.run_case()

    def test_fit_only_missing_cycles(self):
        self.run_case(reuse=True)

    def test_reject_one_sided_profile(self):
        self.run_case(reuse=True, partial=True)

    @unittest.skipUnless(os.getenv("ORION_TEST_REAL") == "1", "Optional real CPU fit")
    def test_real_profile_pair(self):
        import numpy as np
        import tifffile

        self.run_case(reuse=True, real=True)
        out = self.folder / "out" / "illumination_correction" / "basicpy"
        for kind in ("dfp", "ffp"):
            arr = tifffile.imread(out / f"A_2-{kind}.ome.tif")
            self.assertEqual(arr.shape, (2, 128, 128))
            self.assertTrue(np.isfinite(arr).all())
            if kind == "ffp":
                self.assertGreater(arr.min(), 0)


if __name__ == "__main__":
    unittest.main()
