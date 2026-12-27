# Orion illumination correction

Run from the Orion pipeline checkout. Start with all fields and one CPU worker to establish a reference.

```bash
nextflow run . -profile athena --input_cycle cycles.csv --outdir out \
  --illumination basicpy --stop_after registration
```

BaSiCPy estimates profiles independently for each cycle. It writes compressed float32 flat-field and dark-field OME-TIFFs (FFP and DFP) under `out/illumination_correction/basicpy/`. Dark-field estimation is off by default, so the DFP contains zeros. Use `--basicpy_darkfield` only after validating additive offsets.

The workflow keeps images and profiles together in numeric cycle order. After the metadata checks, ASHLAR can start once all the cycles for a given slide are ready. Correction happens once during assembly. The Athena image with `rcashlar-orion` 2026.5.1 lacks profile flags. For this version the launcher uses ASHLAR's correction functions on raw tiles before rotation or cropping. Other supported versions use native profile flags. Unsupported Orion CLIs fail if profiles were requested.

## Throughput and memory

With `--basicpy_reader auto`, files ending in `.pysed.ome.tif` use the native reader. It expects a single OME-TIFF with at least two equal-sized fields, one Image per field, one Z and time point, unsigned grayscale planes and unambiguous TiffData mappings. Use `--basicpy_reader tifffile` for other compatible OME-TIFFs. Auto mode keeps the original Bio-Formats wrapper for other filenames. If mapping fails, check the OME metadata or explicitly choose `--basicpy_reader bioformats` with the default CPU, tile, size and worker settings.

For a large slide, first try two workers with all fields. If reading and fitting all fields dominates the run, compare a representative subset against the full fit.

```bash
nextflow run . -profile athena --input_cycle cycles.csv --outdir sampled \
  --illumination basicpy --basicpy_workers 2 --basicpy_max_tiles 128 \
  --basicpy_sampling stratified --basicpy_seed 0 --stop_after registration
```

- `--basicpy_workers` limits concurrent channel fits per cycle. CPU concurrency is also capped by the allocated CPUs and channel count. Use one worker for lower peak memory. Different cycles can already run concurrently in Nextflow.
- `--basicpy_max_tiles 0` selects all fields. A cap of at least two selects up to that many distinct fields. The same indices are used for every channel in a cycle. The native reader logs the selected zero-based indices, decodes just those planes and resizes each to `--basicpy_working_size` (default 128) before fitting. It writes the profiles at the original field dimensions.
- `stratified` splits the stage positions into groups of similar size, falling back to acquisition order if positions are unavailable. `random` samples uniformly without replacement. The seed defaults to zero.
- Compare residual gradients, tile seams and marker intensities on representative slides, especially sparse channels. Keep all fields for small samples. Changing the cap, working size or solver can change the estimated profiles.

## Reuse and manual correction

Use Nextflow `-resume` for reruns with the same inputs and settings. To pin previously validated profiles for selected cycles, use `--illumination basicpy --basicpy_reuse_profiles` and supply both paths in the cycle sheet. Leave both cells blank for cycles to fit.

```csv
sample,cycle_number,image_tiles,dfp,ffp
A,1,/data/a1.pysed.ome.tif,/profiles/A_1-dfp.ome.tif,/profiles/A_1-ffp.ome.tif
A,2,/data/a2.pysed.ome.tif,,
```

A partial pair fails in reuse mode. Check the instrument settings, field dimensions and channel identities and order before reusing any pair. Equal dimensions alone cannot establish compatibility. Without the reuse flag BaSiCPy refits every cycle. With no `--illumination`, explicit manual profiles still go to ASHLAR. Omit both profile columns for an uncorrected run.

## Optional GPU evaluation

The default CPU path retains the LSP BaSiCPy 1.2.0 image. The optional BaSiCPy 2.0.0 PyTorch image supports the native reader. Build it on the Docker host with `docker build -t orion-basicpy:2.0.0 containers/orion-basicpy`. Put the following override in `gpu.config`.

```groovy
process {
    withName: BASICPY {
        container = 'orion-basicpy:2.0.0'
        maxForks = 1
    }
}
```

```bash
nextflow -c gpu.config run . -profile athena --input_cycle cycles.csv --outdir gpu \
  --illumination basicpy --basicpy_reader tifffile --basicpy_device gpu --stop_after registration
```

Expose a CUDA-compatible GPU to Docker. Explicit `gpu` fails when the backend cannot access a GPU. `auto` allows CPU fallback. Each GPU task fits one channel at a time. Compare against the CPU reference before deployment. The PyTorch backend has been exercised on CPU only.

## Validation

Run `python -m unittest discover -s tests/orion -v`. The fast reader tests need NumPy, scikit-image, tifffile and imagecodecs. Workflow tests need Nextflow and nf-schema. Set `ORION_TEST_REAL=1` to include the BaSiCPy CPU fit. Run `test_orion_ashlar.py` in the Orion ASHLAR 2026.5.1 environment to exercise raw decoding, rotation and cropping.

For a two-cycle test with known shading, run `python tests/orion/validate_illumination.py --docker` on a Docker host with Nextflow, nf-schema, NumPy, SciPy, tifffile and imagecodecs. This checks channel order, profile reuse and corrected versus uncorrected mosaic intensities. The script also accepts `--config` for local environments.

For CPU timing, use BaSiCPy 1.2.0 with Dask array, psutil and the native reader dependencies. On Linux, replace `0,1` with two allocated CPUs.

```bash
taskset -c 0,1 python tests/orion/benchmark_basicpy.py --channels 20 --side 8 --size 384 --sample 32
python tests/orion/benchmark_basicpy.py --input cycif-tonsil-cycle1.ome.tif
```

The benchmark times Python startup, TIFF reads, fitting and profile writes. Its reference uses the LSP solver settings with lazy TIFF reads. It excludes Java startup, Nextflow and registration. Synthetic tests report mean absolute percentage error against independent noiseless fields. For the second command, download the [nf-core tonsil fixture](https://github.com/nf-core/test-datasets/raw/modules/data/imaging/ome-tiff/cycif-tonsil-cycle1.ome.tif). It checks full-field profiles against the same reference on real data.
