#!/usr/bin/env python3
"""Pass staged profiles to ASHLAR, including Athena's pre-profile Orion CLI."""

import argparse
import os
import shutil
import subprocess
import sys
from copy import copy
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np


def expand(paths, count):
    if not paths:
        return [None] * count
    if len(paths) == 1:
        return paths * count
    if len(paths) != count:
        raise ValueError(f"Expected one shared profile or {count} per-cycle profiles")
    return paths


class CroppedMetadata:
    """2026.5.1 sets size after cropping, but tile_size still reports raw size."""

    def __init__(self, metadata):
        self.source = metadata

    def __getattr__(self, name):
        return getattr(self.source, name)

    def tile_size(self, series):
        return self.source.size


def corrected_reader(mosaic, reader, ffp, dfp):
    """Backport raw-frame correction for Yu-AnChen/ashlar bf8c3326 only."""
    from ashlar import reg, utils
    from ashlar.ometiff import OmeTiffReader
    from ashlar.rc.preproc_reader import PreprocBioformatsReader

    if type(reader) not in (reg.BioformatsReader, OmeTiffReader, PreprocBioformatsReader):
        raise TypeError(f"Unsupported legacy Orion reader: {type(reader)}")
    meta = reader.metadata
    dims = meta.num_channels, tuple(meta.tile_size(0))
    # Use ASHLAR's own profile loader, normalization and correction. Leave
    # correction disabled on the actual mosaic so it only happens once.
    correction = copy(mosaic)
    correction.ffp = mosaic._load_single_profile(ffp, *dims, "flat")
    correction.dfp = mosaic._load_single_profile(dfp, *dims, "dark") / np.iinfo(mosaic.dtype).max
    if any(not np.isfinite(p).all() or p.min() <= 0 for p in correction.ffp):
        raise ValueError(f"Nonfinite or nonpositive flat field: {ffp}")
    if any(not np.isfinite(p).all() for p in correction.dfp):
        raise ValueError(f"Nonfinite dark field: {dfp}")
    correction.do_correction = True

    def correct(pixels, c):
        image = correction.correct_illumination(pixels, c)
        return utils.dtype_convert(image, correction.dtype)

    if not isinstance(reader, PreprocBioformatsReader):

        def read(series, c):
            return correct(reader.read(series, c), c)

        return SimpleNamespace(path=reader.path, metadata=meta, read=read)

    # In this version the rotated reader calls super().read() before applying
    # its flips, rotation and crop. Insert correction at that exact point.
    class CorrectedBase(reg.BioformatsReader):
        def read(self, series, c):
            return correct(reg.BioformatsReader.read(reader, series, c), c)

    class CorrectedPreproc(PreprocBioformatsReader, CorrectedBase):
        def __init__(self):
            # Reuse the aligned reader's transform and positions. Its original
            # metadata remains intact for decoding the raw, uncropped field.
            vars(self).update(vars(reader))
            self.metadata = CroppedMetadata(meta)

    return CorrectedPreproc()


def legacy_main(argv, ffps, dfps):
    from ashlar import reg
    from ashlar.rc import orion

    class ProfiledWriter(reg.PyramidWriter):
        def run(self):
            if len(self.mosaics) != len(ffps) or len(ffps) != len(dfps):
                raise ValueError("Unexpected number of ASHLAR mosaics")
            for mosaic, ffp, dfp in zip(self.mosaics, ffps, dfps):
                owner = mosaic.aligner
                if isinstance(owner.reader, reg.CachingReader):
                    owner = owner.reader
                    owner._cache.clear()  # never reuse raw alignment pixels
                owner.reader = corrected_reader(mosaic, owner.reader, ffp, dfp)
            return super().run()

    # The 2026.5.1 CLI has no profile hook. Scope this override to a single
    # call and leave alignment, geometry, tissue masking and pyramid writing intact.
    with patch.object(reg, "PyramidWriter", ProfiledWriter):
        return orion.main(["rcashlar-orion", *argv])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--images", nargs="+", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--ffp", nargs="+")
    parser.add_argument("--dfp", nargs="+")
    parser.add_argument("extra", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    extra = args.extra[1:] if args.extra[:1] == ["--"] else args.extra
    ffps = expand(args.ffp, len(args.images))
    dfps = expand(args.dfp, len(args.images))
    fields = (["--ffp", *args.ffp] if args.ffp else []) + (["--dfp", *args.dfp] if args.dfp else [])

    executable = shutil.which("rcashlar-orion")
    if not executable:
        os.execvp("ashlar", ["ashlar", "-o", args.output, *args.images, *extra, *fields])

    from ashlar import __version__

    if __version__ == "2026.5.1":
        command = ["--output-path", args.output, *args.images, *extra]
        if fields:
            return legacy_main(command, ffps, dfps)
        os.execv(executable, [executable, *command])

    # The upstream Orion CLI gained --ffp/--dfp before renaming --output-path.
    help_text = subprocess.check_output([executable, "--help"], text=True)
    output = "--output-path" if "--output-path" in help_text else "--output"
    if fields and not all(flag in help_text for flag in ("--dfp", "--ffp")):
        parser.error("Use an Orion CLI with --ffp/--dfp support or the Athena 2026.5.1 image")
    os.execv(executable, [executable, output, args.output, *args.images, *extra, *fields])


if __name__ == "__main__":
    sys.exit(main())
