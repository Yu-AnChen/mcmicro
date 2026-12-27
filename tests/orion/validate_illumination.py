"""Run BaSiCPy and ASHLAR on two synthetic Orion cycles with known shading.

Run python tests/orion/validate_illumination.py [--docker | --config extra.config].
Requires NumPy, SciPy, tifffile, imagecodecs and Nextflow with nf-schema. Use
--docker for the pipeline BaSiCPy image and Athena's rcashlar 2026.5.1 image.
For local execution install BaSiCPy 1.2.0 and rcashlar 2026.5.1 with Java.
If running in the BaSiCPy environment, extra.config can select a second venv:

    process {
        withName: ASHLAR {
            beforeScript = 'source /path/to/ashlar/bin/activate'
        }
    }
"""

import argparse
import csv
import shutil
import subprocess
import tempfile
from pathlib import Path
from xml.etree import ElementTree

import numpy as np
import tifffile
from scipy.ndimage import gaussian_filter

ROOT = Path(__file__).resolve().parents[2]
CHANNELS = ["DNA", "CD8", "DNA2", "CD3"]
WORKFLOW = """
include { samplesheetToList } from 'plugin/nf-schema'
include { ORION_ILLUMINATION } from './pipeline/subworkflows/local/orion_illumination'
include { ASHLAR } from './pipeline/modules/nf-core/ashlar'

workflow {
    def schema = "${projectDir}/pipeline/assets/schema_input_cycle.json"
    ORION_ILLUMINATION(channel.fromList(samplesheetToList(params.input_cycle, schema)))
    ASHLAR(ORION_ILLUMINATION.out.slides)
}
"""
CONFIG = """
includeConfig 'pipeline/nextflow.config'
process {
    withName: ASHLAR {
        container = 'docker.io/yuanchen12/rcashlar:2026.5.1'
        ext.args = '--no-mask-background --max-error 10 --n-jobs 2'
    }
}
"""


def generate(folder):
    """Simulate two scans of the same scene with different gradients and Poisson noise."""
    size, pitch, side = 256, 210, 4
    width = pitch * (side - 1) + size
    rng = np.random.default_rng(778)
    scene = gaussian_filter(rng.normal(size=(2, width, width)), sigma=(0, 2, 2))
    scene = np.maximum(scene / scene.std() * 950 + 8100, 1200)
    coords = np.linspace(-1, 1, size)
    xx, yy = np.meshgrid(coords, coords)
    for cycle, axis, falloff, slope in [(1, xx, 0.18, 0.1), (2, yy, 0.16, 0.09)]:
        if cycle == 2:
            rng = np.random.default_rng(990)
        flat = 1 - falloff * (xx**2 + yy**2) + slope * np.array([axis, -axis])
        flat /= flat.mean(axis=(1, 2), keepdims=True)
        with tifffile.TiffWriter(folder / f"c{cycle}.pysed.ome.tif", ome=True, bigtiff=True) as tif:
            for y, x in np.ndindex(side, side):
                i, j = pitch * y, pitch * x
                crop = scene[:, i : i + size, j : j + size]
                tile = rng.poisson(crop * flat).clip(0, 65535).astype(np.uint16)
                metadata = {
                    "axes": "CYX",
                    "Channel": {"Name": CHANNELS[2 * cycle - 2 : 2 * cycle]},
                    "PhysicalSizeX": 0.5,
                    "PhysicalSizeY": 0.5,
                    "Plane": {"PositionX": [j / 2] * 2, "PositionY": [i / 2] * 2},
                }
                tif.write(tile, metadata=metadata, photometric="minisblack", compression="zlib")
    return np.concatenate([scene, scene])


def run(folder, cmd, name, cycles, pair=("", "")):
    sheet = folder / f"{name}.csv"
    with sheet.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["sample", "cycle_number", "image_tiles", "dfp", "ffp"])
        for n in cycles:
            profiles = pair if n == 1 else ("", "")
            writer.writerow(["shade", n, folder / f"c{n}.pysed.ome.tif", *profiles])
    options = [] if name == "raw" else ["--illumination", "basicpy", "--basicpy_reuse_profiles"]
    out = folder / name
    subprocess.run([*cmd, "--input_cycle", sheet, "--outdir", out, *options], cwd=folder, check=True)
    with tifffile.TiffFile(out / "registration/ashlar/shade.ome.tif") as tif:
        pixels = ElementTree.fromstring(tif.ome_metadata).find("{*}Image/{*}Pixels")
        names = [c.get("Name") for c in pixels.findall("{*}Channel")]
        assert names == CHANNELS[: 2 * len(cycles)], names
        return tif.series[0].asarray()


def main(folder):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--docker", action="store_true")
    mode.add_argument("--config", type=Path)
    args = parser.parse_args()
    (folder / "pipeline").symlink_to(ROOT, target_is_directory=True)
    shutil.copytree(ROOT / "bin", folder / "bin")
    (folder / "main.nf").write_text(WORKFLOW)
    (folder / "nextflow.config").write_text(CONFIG)
    cmd = ["nextflow", "run", "main.nf"]
    if args.config:
        cmd.extend(["-c", args.config.resolve()])
    if args.docker:
        cmd.extend(["-profile", "docker"])

    truth = generate(folder)
    single = run(folder, cmd, "single", [1])
    profiles = Path("illumination_correction/basicpy")
    pair = [folder / "single" / profiles / f"shade_1-{kind}.ome.tif" for kind in ("dfp", "ffp")]
    # Reverse the input to check cycle ordering when mixing reused and new profiles.
    corrected = run(folder, cmd, "mixed", [2, 1], pair)
    raw = run(folder, cmd, "raw", [2, 1])
    assert sorted(p.name for p in (folder / "mixed" / profiles).glob("*.tif")) == [
        "shade_2-dfp.ome.tif",
        "shade_2-ffp.ome.tif",
    ]
    assert raw.shape == corrected.shape == truth.shape
    np.testing.assert_array_equal(single, corrected[:2])
    before, after = [np.mean(np.abs(image / truth - 1)) for image in (raw, corrected)]
    print(f"Mean absolute relative error across all pixels: raw {before:.3%}, corrected {after:.3%}")
    assert after < min(0.02, before / 2)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        main(Path(tmp))
