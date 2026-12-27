include { BASICPY } from '../../../modules/nf-core/basicpy/main'

workflow ORION_ILLUMINATION {
    take:
    samplesheet

    main:
    ch_versions = channel.empty()
    // Count input rows before estimation. A finished slide need not wait for
    // BaSiCPy tasks from unrelated samples to close the output channel.
    counts = samplesheet
        .map { meta, image, dfp, ffp -> tuple(meta.id, meta.cycle_number) }
        .groupTuple()
        .map { id, numbers ->
            if (numbers.toSet().size() != numbers.size()) {
                error "Duplicate cycle numbers for sample ${id}"
            }
            tuple(id, numbers.size())
        }

    if (params.illumination == 'basicpy') {
        split = samplesheet.branch { meta, image, dfp, ffp ->
            cached: params.basicpy_reuse_profiles && (dfp || ffp)
            estimate: true
        }
        cached = split.cached.map { meta, image, dfp, ffp ->
            if (!dfp || !ffp) {
                error "incomplete illumination profile pair for ${meta.id} cycle ${meta.cycle_number}"
            }
            tuple(meta, image, file(dfp, checkIfExists: true), file(ffp, checkIfExists: true))
        }
        estimate = split.estimate.map { meta, image, dfp, ffp -> tuple(meta, image) }
        BASICPY(estimate)
        ch_versions = BASICPY.out.versions
        profiles = estimate
            .join(BASICPY.out.profiles, failOnDuplicate: true, failOnMismatch: true)
            .mix(cached)
    } else {
        profiles = samplesheet
    }

    ch_slides = profiles
        .map { meta, image, dfp, ffp -> tuple(meta.id, meta, image, dfp, ffp) }
        .combine(counts, by: 0)
        .map { id, meta, image, dfp, ffp, n ->
            tuple(groupKey(id, n), [meta, image, dfp, ffp])
        }
        .groupTuple()
        .map { key, cycles ->
            cycles.sort { a, b -> a[0].cycle_number <=> b[0].cycle_number }
            def meta = cycles[0][0].subMap('id', 'pixel_size')
            if (cycles.any { it[0].pixel_size != meta.pixel_size }) {
                error "Inconsistent pixel size for sample ${meta.id}"
            }
            // Never turn a single missing cycle's profile into a broadcast.
            def profilesFor = { index ->
                def files = cycles.collect { it[index] ?: [] }.flatten()
                if (files && files.size() != cycles.size()) {
                    error "incomplete illumination profiles for sample ${meta.id}"
                }
                files
            }
            tuple(meta, cycles.collect { it[1] }, profilesFor(2), profilesFor(3))
        }

    emit:
    slides = ch_slides
    versions = ch_versions
}
