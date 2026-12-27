#!/usr/bin/env python3
"""Estimate profiles from Orion OME fields without stacking full-resolution pixels."""

import argparse
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from importlib.metadata import version
from pathlib import Path
from threading import RLock
from xml.etree import ElementTree as ET

import numpy as np
import tifffile
from scipy.sparse import csr_matrix
from skimage.transform import resize

log = logging.getLogger("orion_basicpy")


@lru_cache(maxsize=8)
def _reduction_matrix(length, size):
    """Combine skimage's Gaussian antialiasing and linear sampling for one axis."""
    scale = length / size
    sigma = (scale - 1) / 2
    radius = int(4 * sigma + 0.5)  # scipy.ndimage.gaussian_filter default truncation
    offsets = np.arange(-radius, radius + 1)
    kernel = np.exp(-0.5 / sigma**2 * offsets**2)
    kernel /= kernel.sum()

    # Sample at output pixel centres (grid_mode=True). Each output uses a
    # weighted sum of the kernels at its two neighbouring input pixels.
    centres = (np.arange(size) + 0.5) * scale - 0.5
    left = np.floor(centres).astype(np.intp)
    fraction = (centres - left)[:, None]
    weights = np.zeros((size, kernel.size + 1))
    weights[:, :-1] = (1 - fraction) * kernel
    weights[:, 1:] += fraction * kernel

    # skimage's reflect mode mirrors about the edge pixel without repeating it.
    # CSR construction sums taps that reflect onto the same input pixel.
    period = 2 * (length - 1)
    indices = (left[:, None] + np.arange(-radius, radius + 2)) % period
    indices = np.minimum(indices, period - indices)
    rows = np.repeat(np.arange(size), weights.shape[1])
    return csr_matrix((weights.ravel(), (rows, indices.ravel())), shape=(size, length))


def reduce_tile(tile, size):
    """Resize an unsigned plane for fitting, reusing weights across fields and channels."""
    h, w = tile.shape
    if h == w == size:
        return tile
    if min(h, w) < 2 * size or tile.dtype not in (np.uint8, np.uint16):
        return resize(tile, (size, size), preserve_range=True)

    # Keep float64 precision until assignment to the float32 fitting stack.
    # Reduce height first so only the smaller intermediate needs transposing.
    reduced = _reduction_matrix(h, size) @ tile
    result = (_reduction_matrix(w, size) @ reduced.T).T
    return np.clip(result, tile.min(), tile.max(), out=result)


def expand_profile(profile, shape):
    """Avoid interpolating the all-zero dark field when estimation is disabled."""
    if not profile.any():
        return np.zeros(shape, dtype=np.float32)
    return resize(profile, shape).astype(np.float32, copy=False)


def read_layout(tif):
    """Use explicit OME plane mappings. Never guess channel order from page count."""
    if not tif.ome_metadata:
        raise ValueError("Expected an OME-TIFF with one Image per field")
    root = ET.fromstring(tif.ome_metadata)
    fields, positions = [], []
    shape = None
    seen = set()
    for pixels in root.findall("{*}Image/{*}Pixels"):
        dims = tuple(int(pixels.attrib["Size" + ax]) for ax in "CYX")
        if shape is None:
            shape = dims
        if min(dims) < 1 or dims != shape or any(pixels.get("Size" + ax) != "1" for ax in "TZ"):
            raise ValueError("Expected equal-sized single-Z, single-timepoint fields")
        channels = [None] * shape[0]
        for data in pixels.findall("{*}TiffData"):
            uuid = data.find("{*}UUID")
            if uuid is not None and uuid.text != root.get("UUID"):
                raise ValueError("External TIFF planes are unsupported")
            if any(int(data.get("First" + ax, 0)) != 0 for ax in "TZ"):
                raise ValueError("Unexpected OME timepoint or Z plane")
            start = int(data.get("IFD", 0))
            first = int(data.get("FirstC", 0))
            count = int(data.get("PlaneCount", 1 if "IFD" in data.attrib else len(tif.pages)))
            if first < 0 or start < 0 or count < 1 or first + count > len(channels):
                raise ValueError("Invalid OME TiffData channel range")
            for offset in range(count):
                page = start + offset
                if page in seen or page >= len(tif.pages) or channels[first + offset] is not None:
                    raise ValueError("Duplicate or invalid OME plane mapping")
                seen.add(page)
                channels[first + offset] = page
        if None in channels:
            raise ValueError("Incomplete OME channel mapping")
        fields.append(channels)
        plane = pixels.find("{*}Plane")
        if plane is not None and all("Position" + a in plane.attrib for a in "XY"):
            positions.append([float(plane.get("Position" + a)) for a in "XY"])
    if len(fields) < 2:
        raise ValueError("BaSiCPy requires at least two independent raw fields")
    xy = np.asarray(positions) if len(positions) == len(fields) else None
    return shape, np.asarray(fields), xy


def sample_fields(n, xy, limit, method, seed):
    """Take one field per equal-population spatial stratum, shared across channels."""
    indices = np.arange(n)
    if limit == 0 or limit >= n:
        return indices
    rng = np.random.default_rng(seed)
    if method == "random":
        return np.sort(rng.choice(indices, limit, replace=False))
    if xy is None or not np.isfinite(xy).all() or not np.ptp(xy, axis=0).any():
        log.warning("No usable stage positions. Stratifying by acquisition order.")
        xy = indices[:, None]

    def split(ids, count):
        if count == 1:
            return [rng.choice(ids)]
        axis = np.ptp(xy[ids], axis=0).argmax()
        ids = ids[np.argsort(xy[ids, axis], kind="stable")]
        left = count // 2
        cut = len(ids) * left // count
        return split(ids[:cut], left) + split(ids[cut:], count - left)

    return np.sort(split(indices, limit))


def configure_device(device):
    release = version("basicpy")
    if release == "2.0.0":
        import torch

        use_cuda = device != "cpu" and torch.cuda.is_available()
        if device == "gpu" and not use_cuda:
            raise RuntimeError("GPU requested but PyTorch cannot use CUDA")
        torch.set_num_threads(1)
        return "cuda" if use_cuda else "cpu"
    if release != "1.2.0":
        raise RuntimeError(f"Unsupported BaSiCPy version {release}")
    # Import after setting the platform so CPU runs cannot reserve a shared GPU.
    if device == "cpu":
        os.environ["JAX_PLATFORMS"] = "cpu"
    os.environ.setdefault("XLA_PYTHON_CLIENT_PREALLOCATE", "false")
    import jax

    backend = jax.default_backend()
    if device == "gpu" and backend != "gpu":
        raise RuntimeError("GPU requested but no JAX GPU is available in this container")
    return backend


def fit_channel(channel, tif, pages, shape, lock, args, backend):
    from basicpy import BaSiC

    size = args.working_size
    data = np.empty((len(pages), size, size), dtype=np.float32)
    for i, index in enumerate(pages):
        # TIFF metadata and pixel reads share a seekable handle. Release
        # descriptors and raw planes as we go, keeping just the reduced stack.
        with lock:
            page = tif.pages[int(index)]
        if page.shape != shape or page.dtype.kind != "u":
            raise ValueError(f"Expected grayscale integer planes of shape {shape}")
        tile = page.asarray(maxworkers=1, lock=lock)
        data[i] = reduce_tile(tile, size)
        del tile
    if not data.any():
        raise ValueError(f"All sampled tiles are zero in channel {channel + 1}")
    # v1 can skip its internal resize. v2 expects an explicit working size.
    settings = {"working_size": None}
    if version("basicpy") == "2.0.0":
        if args.darkfield and args.fitting_mode == "approximate":
            raise ValueError("Use LADMAP for darkfield estimation with BaSiCPy 2.0.0")
        settings = {"working_size": size, "device": backend}
    model = BaSiC(
        **settings,
        fitting_mode=args.fitting_mode,
        get_darkfield=args.darkfield,
        smoothness_flatfield=args.smoothness_flatfield,
        smoothness_darkfield=args.smoothness_darkfield,
        sparse_cost_darkfield=args.sparse_cost_darkfield,
        max_reweight_iterations=args.max_reweight_iterations,
        sort_intensity=args.sort_intensity,
    )
    model.fit(data)
    flat, dark = model.flatfield, model.darkfield
    if not np.all(np.isfinite(flat) & (flat > 0)) or not np.isfinite(dark).all():
        raise ValueError(f"Invalid illumination profile for channel {channel + 1}")
    log.info("Finished channel %d", channel + 1)
    return flat, dark


def run(args):
    backend = configure_device(args.device)
    with tifffile.TiffFile(args.input) as tif:
        try:
            (nc, h, w), fields, xy = read_layout(tif)
        except (ValueError, KeyError, ET.ParseError) as exc:
            raise ValueError(
                f"Cannot map OME planes in {args.input}: {exc}. "
                "Check the file or use --basicpy_reader bioformats with default fitting options."
            ) from exc
        selected = sample_fields(len(fields), xy, args.max_tiles, args.sampling, args.seed)
        workers = min(args.workers, nc) if backend == "cpu" else 1
        log.info("BaSiCPy %s on %s", version("basicpy"), backend)
        log.info("Using %d/%d fields, %d channels, %d workers", len(selected), len(fields), nc, workers)
        if len(selected) != len(fields):
            log.info("Selected zero-based fields %s", selected.tolist())
        lock = RLock()
        with ThreadPoolExecutor(max_workers=workers) as executor:
            jobs = [
                executor.submit(fit_channel, c, tif, p, (h, w), lock, args, backend)
                for c, p in enumerate(fields[selected].T)
            ]
            profiles = [job.result() for job in jobs]

    # Keep only reduced profiles in memory. Write each plane in acquisition order.
    args.output.mkdir(parents=True, exist_ok=True)
    for i, suffix in enumerate(("ffp", "dfp")):
        path = args.output / f"{args.prefix}-{suffix}.ome.tif"
        planes = (expand_profile(pair[i], (h, w)) for pair in profiles)
        tifffile.imwrite(
            path,
            planes,
            shape=(nc, h, w),
            dtype=np.float32,
            metadata={"axes": "CYX"},
            ome=True,
            photometric="minisblack",
            compression="adobe_deflate",
            predictor=True,
            maxworkers=1,
        )


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("-i", "--input", type=Path, required=True)
    p.add_argument("-o", "--output", type=Path, required=True)
    p.add_argument("--prefix", required=True)
    p.add_argument("--max-tiles", type=int, default=0, help="0 fits every field")
    p.add_argument("--sampling", choices=["stratified", "random"], default="stratified")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--working-size", type=int, default=128)
    p.add_argument("-d", "--device", choices=["auto", "cpu", "gpu"], default="cpu")
    p.add_argument("-df", "--darkfield", action="store_true")
    p.add_argument("-sf", "--smoothness_flatfield", type=float, default=2.5)
    p.add_argument("-sd", "--smoothness_darkfield", type=float, default=5.0)
    p.add_argument("-sc", "--sparse_cost_darkfield", type=float, default=0.01)
    p.add_argument("-mi", "--max_reweight_iterations", type=int, default=20)
    p.add_argument("-s", "--sort_intensity", action="store_true")
    p.add_argument("-f", "--fitting_mode", choices=["ladmap", "approximate"], default="ladmap")
    args = p.parse_args(argv)
    if (
        args.max_tiles < 0
        or args.max_tiles == 1
        or args.workers < 1
        or args.working_size < 2
        or args.seed < 0
    ):
        p.error("Select zero or at least two fields, positive workers, size >= 2 and seed >= 0")
    if not args.prefix or Path(args.prefix).name != args.prefix:
        p.error("The output prefix must be a file name")
    return args


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run(parse_args())
