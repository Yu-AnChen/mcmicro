// The Python smoke tests launch this workflow with the pipeline's own config.
include { samplesheetToList } from 'plugin/nf-schema'
include { ORION_ILLUMINATION } from '../../subworkflows/local/orion_illumination'

workflow {
    def schema = "${projectDir}/../../assets/schema_input_cycle.json"
    rows = channel.fromList(samplesheetToList(params.input_cycle, schema))
    ORION_ILLUMINATION(rows)

    ORION_ILLUMINATION.out.slides.view { meta, images, dfps, ffps ->
        def files = [images, dfps, ffps].collect { group ->
            group.collect { path -> file(path, checkIfExists: true).name }
        }
        "SLIDE " + groovy.json.JsonOutput.toJson([meta.id, *files])
    }
    ORION_ILLUMINATION.out.versions.count().view { n -> "FITS $n" }
}
