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

The native reader reduces each plane on the CPU before either CPU or GPU fitting. For 8-bit and 16-bit unsigned images at least twice the working size on both axes, it combines Gaussian antialiasing with linear interpolation. It reuses the same weights across fields and channels and computes only the output samples. This keeps the pixel centres, reflected boundaries and intensity range of the original scikit-image resize. Floating-point summation order can differ. Images already at the working size skip interpolation, and other shapes and types use scikit-image.

This optimization requires no new flags or tile sampling. The full-resolution output dimensions, channel order and correction settings stay the same. An all-zero dark field is written directly. To check a slide, compare the decoded FFP and DFP planes with the previous version using identical inputs, working size and field selection. Use separate output directories and omit `-resume` when timing both runs.

To isolate resizing, run the following command in the native reader environment. It checks up to 32 evenly spaced planes against scikit-image after conversion to the float32 fitting precision. It reports median time per plane excluding decoding, fitting and output. The plane limit here applies only to the benchmark.

```bash
python tests/orion/benchmark_resize.py slide.pysed.ome.tif --working-size 128 --planes 32
```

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

## BaSiCPy GPU jobs

`--basicpy_gpu_jobs N` limits how many independent cycles Nextflow can fit at once across all slides in **one run**. The default is **2**. Use a positive integer. Each GPU job fits one channel at a time. A single cycle still runs as one job, even for a 20-channel slide.

- `--basicpy_device cpu` remains the default. Only `--basicpy_workers` controls parallel channel fits within a CPU task. The GPU job limit leaves CPU scheduling unchanged.
- `--basicpy_device gpu` requires a working GPU. `auto` also uses the job limit because Nextflow schedules tasks before the backend can detect a GPU, even if it falls back to CPU.
- The limit applies per Nextflow run. It does not reserve GPU memory or coordinate separate launches. If you used the earlier `gpu.config`, remove the fixed `maxForks = 1` override or use the supplied config below.

### Athena setup

From the Orion checkout, build the optional BaSiCPy 2.0.0 PyTorch image once and confirm that Docker can see the RTX 3070. The local tag matches [the GPU config](../conf/athena-basicpy-gpu.config) and prevents Nextflow from adding its default registry. No registry server is needed.

```bash
docker build -t 127.0.0.1/orion-basicpy:2.0.0 containers/orion-basicpy
docker run --rm --gpus all 127.0.0.1/orion-basicpy:2.0.0 \
  python -c 'import torch; print(torch.cuda.get_device_name(0))'
```

### Benchmark 1, 2 and 3 jobs on Athena

1. Use the same `cycles.csv` with at least three independent cycles to fit, ideally six similar single-cycle slides. Keep Cellpose and other GPU work idle. Run each trial separately. Use fresh output directories, omit `-resume` and leave profile reuse disabled.
2. In a second terminal, monitor the 8 GB GPU during each trial. Stop the monitor with Ctrl+C afterward and change the log filename for the next trial.

   ```bash
   nvidia-smi --query-gpu=timestamp,memory.used,memory.total,utilization.gpu \
     --format=csv -l 1 | tee gpu-1.csv
   ```

3. Start with `jobs=1`. Repeat with `jobs=2`, then `jobs=3` if memory permits. Keep the 128-tile cap, sampling seed and working size fixed. This command stops after registration, before segmentation.

   ```bash
   jobs=1
   time nextflow -c conf/athena-basicpy-gpu.config run . -profile athena \
     --input_cycle cycles.csv --outdir "athena-jobs-${jobs}" \
     --illumination basicpy --basicpy_reader tifffile --basicpy_device gpu \
     --basicpy_gpu_jobs "${jobs}" --basicpy_max_tiles 128 \
     --basicpy_sampling stratified --basicpy_seed 0 --basicpy_working_size 128 \
     --stop_after registration
   ```

4. Open each output directory's `pipeline_info/execution_timeline_*.html`. Check that the expected number of `BASICPY` tasks overlapped. Measure elapsed time from the first fit starting to the last fit finishing. Divide the number of fitted cycles by this interval in hours. Record this throughput separately from the full registration run's wall time. Host CPU and RAM availability can also limit overlap.
5. Compare peak GPU memory, utilization, failed or retried tasks and the per-cycle profiles against the one-job run. Check corrected intensities and tile seams on the same channels. Stop increasing concurrency if memory runs low or a fit fails. Prefer the fastest repeatable setting with spare GPU memory. For similar results, use fewer jobs.

The two-job default still needs validation on the 8 GB card. Repeat the one-job check before fitting all tiles (`--basicpy_max_tiles 0`) on larger slides.

## Validation

Run `python -m unittest discover -s tests/orion -v`. The fast reader tests need NumPy, scikit-image, tifffile and imagecodecs. Workflow tests need Nextflow and nf-schema. Set `ORION_TEST_REAL=1` to include the BaSiCPy CPU fit. Run `test_orion_ashlar.py` in the Orion ASHLAR 2026.5.1 environment to exercise raw decoding, rotation and cropping.

For a two-cycle test with known shading, run `python tests/orion/validate_illumination.py --docker` on a Docker host with Nextflow, nf-schema, NumPy, SciPy, tifffile and imagecodecs. This checks channel order, profile reuse and corrected versus uncorrected mosaic intensities. The script also accepts `--config` for local environments.

For CPU timing, use BaSiCPy 1.2.0 with Dask array, psutil and the native reader dependencies. On Linux, replace `0,1` with two allocated CPUs.

```bash
taskset -c 0,1 python tests/orion/benchmark_basicpy.py --channels 20 --side 8 --size 384 --sample 32
python tests/orion/benchmark_basicpy.py --input cycif-tonsil-cycle1.ome.tif
```

The benchmark times Python startup, TIFF reads, fitting and profile writes. Its reference uses the LSP solver settings with lazy TIFF reads. It excludes Java startup, Nextflow and registration. Synthetic tests report mean absolute percentage error against independent noiseless fields. For the second command, download the [nf-core tonsil fixture](https://github.com/nf-core/test-datasets/raw/modules/data/imaging/ome-tiff/cycif-tonsil-cycle1.ome.tif). It checks full-field profiles against the same reference on real data.
