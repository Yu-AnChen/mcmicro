"""CPU benchmark for the Orion profile generator, independent of Nextflow.

Run with BaSiCPy 1.2.0, Dask array, tifffile, imagecodecs and psutil installed:
    python tests/orion/benchmark_basicpy.py
    python tests/orion/benchmark_basicpy.py --side 4 --sample 8 --channels 2 --darkfield
    python tests/orion/benchmark_basicpy.py --input cycif-tonsil-cycle1.ome.tif

Times include Python and JAX startup, reading and writing, and fitting. The
reference uses the LSP wrapper's fit settings on lazy TIFF planes without the
Java reader. The memory estimate samples summed RSS every 50 ms, so shared
pages may be counted more than once. For comparable CPU budgets on Linux,
run all cases under taskset with the same two allocated CPUs.
"""

import argparse
import os
import sys
import tempfile
from pathlib import Path
from time import perf_counter, sleep

import numpy as np
import psutil
import tifffile

SCRIPT = Path(__file__).resolve().parents[2] / "bin" / "orion_basicpy.py"


def profiles(args):
    """Vary the tilt across channels to exercise channel ordering."""
    y, x = np.mgrid[-1 : 1 : complex(args.size), -1 : 1 : complex(args.size)]
    angle = 2 * np.pi * np.arange(args.channels)[:, None, None] / args.channels
    tilt = np.sin(angle) * y + np.cos(angle) * x
    flat = 1 - 0.17 * (x**2 + y**2) + 0.09 * tilt
    dark = 24.0 + 6 * tilt if args.darkfield else np.zeros_like(flat)
    return flat / flat.mean(axis=(1, 2), keepdims=True), dark


def tissue(rng, shape):
    from scipy.ndimage import gaussian_filter

    signal = np.zeros(shape, np.float32)
    for plane in signal:
        n = rng.integers(80, 250)
        plane.flat[rng.integers(plane.size, size=n)] = rng.lognormal(11, 0.6, size=n)
        plane[:] = gaussian_filter(plane, 4) + rng.uniform(150, 450)
    return signal


def write_input(path, args, flat, dark):
    rng = np.random.default_rng(750)
    with tifffile.TiffWriter(path, ome=True, bigtiff=True) as tif:
        for row, col in np.ndindex(args.side, args.side):
            mean = tissue(rng, flat.shape) * flat + dark
            tile = rng.poisson(mean).clip(0, 65535).astype(np.uint16)
            metadata = {
                "axes": "CYX",
                "PhysicalSizeX": 0.5,
                "PhysicalSizeY": 0.5,
                "Plane": {
                    "PositionX": [col * args.size * 0.45] * args.channels,
                    "PositionY": [row * args.size * 0.45] * args.channels,
                },
            }
            tif.write(tile, metadata=metadata, photometric="minisblack", compression="zlib")


def reference(path, out, darkfield, limit):
    import dask
    import dask.array as da
    from basicpy import BaSiC

    model = BaSiC(
        smoothness_flatfield=2.5,
        smoothness_darkfield=5.0,
        sparse_cost_darkfield=0.01,
        max_reweight_iterations=20,
        fitting_mode="ladmap",
        get_darkfield=darkfield,
        sort_intensity=False,
        resize_mode="skimage_dask",
    )
    flat, dark = [], []
    with tifffile.TiffFile(path) as tif, dask.config.set(scheduler="synchronous"):
        channels, height, width = tif.series[0].shape
        series = tif.series
        if limit:
            # Check sampled channel order against the same subset, using
            # independent TIFF series indexing and a stock BaSiCPy fit.
            sys.path.insert(0, str(SCRIPT.parent))
            from orion_basicpy import read_layout, sample_fields

            _, _, xy = read_layout(tif)
            selected = sample_fields(len(series), xy, limit, "stratified", 0)
            series = [series[i] for i in selected]
        for c in range(channels):
            planes = [
                da.from_delayed(dask.delayed(s.pages[c].asarray)(), (height, width), np.uint16)
                for s in series
            ]
            model.fit(da.stack(planes))
            flat.append(model.flatfield)
            dark.append(model.darkfield)
    for suffix, stack in [("ffp", flat), ("dfp", dark)]:
        tifffile.imwrite(
            out / f"sample-{suffix}.ome.tif",
            np.asarray(stack),
            photometric="minisblack",
            compression="zlib",
            predictor=True,
        )


def measure(command):
    env = dict(
        os.environ, JAX_PLATFORMS="cpu", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1"
    )
    start = perf_counter()
    peak = 0
    with psutil.Popen([sys.executable, *command], env=env) as proc:
        while proc.poll() is None:
            try:
                tasks = [proc, *proc.children(recursive=True)]
                peak = max(peak, sum(p.memory_info().rss for p in tasks))
            except psutil.NoSuchProcess:
                pass
            sleep(0.05)
        if proc.returncode:
            raise RuntimeError(f"{command} exited with {proc.returncode}")
    return perf_counter() - start, peak / 2**20


def read_profiles(out, shape):
    flat, dark = [tifffile.imread(out / f"sample-{key}.ome.tif") for key in ("ffp", "dfp")]
    for field in flat, dark:
        assert field.shape == shape and np.isfinite(field).all()
    assert flat.min() > 0
    return flat, dark


def run(root, args, label, shape, cap=0, workers=1):
    out = root / label
    out.mkdir()
    src = args.input or root / "sample.pysed.ome.tif"
    if label.startswith("reference"):
        cmd = [__file__, "--reference", src, out, "--limit", str(cap)]
    else:
        cmd = [SCRIPT, "-i", src, "-o", out, "--prefix", "sample"]
        cmd += ["--device", "cpu", "--max-tiles", str(cap), "--workers", str(workers)]
        cmd += ["--seed", "0", "--sampling", "stratified", "--working-size", "128"]
    if args.darkfield:
        cmd.append("--darkfield")
    seconds, rss = measure(cmd)
    return f"{label},{seconds:.2f},{rss:.1f}", read_profiles(out, shape)


def compare(label, fields, reference_fields):
    # The closest analytic profile can be a neighbouring channel when
    # estimation error is large. Compare each corresponding plane directly.
    for field, control, name in zip(fields, reference_fields, ("flat", "dark")):
        print(f"{label} {name} maximum difference {np.max(abs(field - control)):.8g}", file=sys.stderr)
        np.testing.assert_allclose(field, control, rtol=1e-5, atol=1e-6)


def benchmark(root, args):
    if args.input:
        with tifffile.TiffFile(args.input) as tif:
            if any(s.axes != "CYX" for s in tif.series):
                raise ValueError("The reference reader requires CYX fields")
            shape = tif.series[0].shape
        print("case,seconds,peak_RSS_MiB")
        record, expected = run(root, args, "reference", shape)
        print(record, flush=True)
        for label, workers in (("full", 1), ("parallel", 2)):
            record, actual = run(root, args, label, shape, workers=workers)
            print(record, flush=True)
            compare(label, actual, expected)
        return

    flat, dark = profiles(args)
    write_input(root / "sample.pysed.ome.tif", args, flat, dark)
    # Independent noiseless fields isolate correction error from photon noise.
    rng = np.random.default_rng(2026)
    clean = np.stack([tissue(rng, flat.shape) for _ in range(4)])
    raw = clean * flat + dark
    print("case,seconds,peak_RSS_MiB,flat_MAPE_pct,corrected_MAPE_pct,corrected_vs_ref_MAPE_pct")
    print(f"uncorrected,,,,{100 * np.mean(abs(raw / clean - 1)):.5f},", flush=True)
    for label, cap, workers in [
        ("reference", 0, 1),
        ("full", 0, 1),
        ("reference_subset", args.sample, 1),
        ("sampled", args.sample, 1),
        ("parallel", args.sample, 2),
    ]:
        record, (f, d) = run(root, args, label, flat.shape, cap, workers)
        corrected = (raw - d) / f
        if label == "reference":
            ref = corrected
        if label.startswith("reference"):
            expected = (f, d)
        else:
            compare(label, (f, d), expected)
            if label == "sampled":
                expected = (f, d)
        print(
            f"{record},{100 * np.mean(abs(f / flat - 1)):.5f},"
            f"{100 * np.mean(abs(corrected / clean - 1)):.5f},"
            f"{100 * np.mean(abs(corrected / ref - 1)):.5f}",
            flush=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--side", type=int, default=8)
    parser.add_argument("--sample", type=int, default=32)
    parser.add_argument("--size", type=int, default=384)
    parser.add_argument("--channels", type=int, default=4)
    parser.add_argument("--darkfield", action="store_true")
    parser.add_argument(
        "--input", type=Path, help="Compare all fields against stock BaSiCPy on a CYX OME-TIFF"
    )
    parser.add_argument("--limit", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--reference", nargs=2, type=Path, help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.reference:
        reference(*options.reference, options.darkfield, options.limit)
    else:
        if options.channels < 2 or not 2 <= options.sample < options.side**2 or options.side < 2:
            parser.error("Use at least two channels and a sample of 2 to (side² - 1) fields")
        with tempfile.TemporaryDirectory() as folder:
            benchmark(Path(folder), options)
