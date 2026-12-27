"""Measure overlapping BaSiCPy tasks with Nextflow stubs. No GPU is required."""

import csv
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = Path(__file__).with_name("illumination_smoke.nf")
CONFIG = """
executor.cpus = 4
process {
    withName: BASICPY {
        memory = 128.MB
        beforeScript = 'sleep 1'
    }
}
trace {
    file = 'jobs.tsv'
    fields = 'start,complete'
    raw = true
}
"""


@unittest.skipUnless(shutil.which("nextflow"), "Nextflow is required")
class TestGpuJobs(unittest.TestCase):
    def peak_jobs(self, device, jobs):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        folder = Path(scratch.name)
        config = folder / "limits.config"
        config.write_text(CONFIG)
        sheet = folder / "cycles.csv"
        with sheet.open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["sample", "cycle_number", "image_tiles"])
            for cycle in range(1, 5):
                image = folder / f"{cycle}.pysed.ome.tif"
                image.touch()
                writer.writerow(["A", cycle, image])

        cmd = ["nextflow", "-C", f"{ROOT / 'nextflow.config'},{config}", "run", WORKFLOW, "-stub-run"]
        cmd.extend(["--input_cycle", sheet, "--outdir", folder / "out"])
        cmd.extend(["--illumination", "basicpy", "--basicpy_device", device])
        if jobs is not None:
            cmd.extend(["--basicpy_gpu_jobs", str(jobs)])
        result = subprocess.run(
            cmd,
            check=False,
            cwd=folder,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout)

        # Every peak starts when a task begins. Count intervals active at those instants.
        with (folder / "jobs.tsv").open() as stream:
            times = [(int(r["start"]), int(r["complete"])) for r in csv.DictReader(stream, delimiter="\t")]
        self.assertEqual(len(times), 4)
        return max(sum(start <= t < stop for start, stop in times) for t, _ in times)

    def test_gpu_job_limits(self):
        for jobs, expected in [(1, 1), (None, 2), (3, 3)]:
            with self.subTest(jobs=jobs):
                self.assertEqual(self.peak_jobs("gpu", jobs), expected)

    def test_cpu_unaffected(self):
        self.assertEqual(self.peak_jobs("cpu", 1), 4)


if __name__ == "__main__":
    unittest.main()
