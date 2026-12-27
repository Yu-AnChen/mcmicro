"""Compare native Orion tile reduction with the previous skimage call, excluding I/O."""

import argparse
import sys
from pathlib import Path
from statistics import median
from time import perf_counter

import numpy as np
import tifffile
from skimage.transform import resize

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bin"))
from orion_basicpy import read_layout, reduce_tile


def benchmark(path, size, limit):
    times = {"skimage": [], "native": []}
    changed = 0
    max_error = 0.0
    with tifffile.TiffFile(path) as tif:
        _, fields, _ = read_layout(tif)
        pages = fields.ravel()
        # Sample throughout the file and keep only one decoded plane in memory.
        for i, index in enumerate(np.linspace(0, len(pages) - 1, min(len(pages), limit), dtype=int)):
            tile = tif.pages[int(pages[index])].asarray(maxworkers=1)
            results = {}
            for name in reversed(times) if i % 2 else times:
                start = perf_counter()
                if name == "skimage":
                    image = resize(tile, (size, size), preserve_range=True)
                else:
                    image = reduce_tile(tile, size)
                results[name] = image.astype(np.float32, copy=False)
                times[name].append(perf_counter() - start)
            delta = np.abs(results["skimage"] - results["native"])
            changed += np.count_nonzero(delta)
            max_error = max(max_error, float(delta.max()))
            np.testing.assert_allclose(results["native"], results["skimage"], rtol=1e-6, atol=1e-7)
            del tile

    before, after = (median(times[name]) for name in ("skimage", "native"))
    print(f"{len(times['native'])} planes, {size} x {size} output, median seconds per plane")
    print(f"skimage {before:.6f}, native {after:.6f}, speedup {before / after:.2f}x")
    print(f"Changed float32 pixels {changed}, maximum absolute difference {max_error:g}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--working-size", type=int, default=128)
    parser.add_argument("--planes", type=int, default=32)
    args = parser.parse_args()
    if args.working_size < 2 or args.planes < 1:
        parser.error("Use working size >= 2 and at least one plane")
    benchmark(args.input, args.working_size, args.planes)
