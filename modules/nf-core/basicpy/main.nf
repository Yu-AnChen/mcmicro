process BASICPY {
    tag "$meta.id"
    label 'process_single'

    container "docker.io/labsyspharm/basicpy-docker-mcmicro:1.2.0-patch5"

    input:
    tuple val(meta), path(image)

    output:
    tuple val(meta), path("*-dfp.ome.tif"), path("*-ffp.ome.tif"), emit: profiles
    path "versions.yml"                                          , emit: versions

    when:
    task.ext.when == null || task.ext.when

    script:
    // Exit if running this module with -profile conda / -profile mamba
    if (workflow.profile.tokenize(',').intersect(['conda', 'mamba']).size() >= 1) {
        error "Basicpy module does not support Conda. Please use Docker / Singularity instead."
    }
    def args    = task.ext.args   ?: ''
    def prefix  = task.ext.prefix ?: "${meta.id}"
    def reader = params.basicpy_reader ?: 'auto'
    def useNative = reader == 'tifffile' || (reader == 'auto' && image.name.toLowerCase().endsWith('.pysed.ome.tif'))
    def dark = params.basicpy_darkfield ? '--darkfield' : ''
    def q = { s -> "'" + s.toString().replace("'", "'\\''") + "'" }
    def command
    if (useNative) {
        def workers = Math.min(params.basicpy_workers as int, task.cpus as int)
        command = "orion_basicpy.py -i ${q(image)} -o . --prefix ${q(prefix)}" +
            " --max-tiles ${params.basicpy_max_tiles as int} --sampling ${q(params.basicpy_sampling)}" +
            " --seed ${params.basicpy_seed as int} --workers ${workers} --device ${q(params.basicpy_device)}" +
            " --working-size ${params.basicpy_working_size as int} ${dark} ${args}"
    } else {
        if (params.basicpy_max_tiles || (params.basicpy_workers ?: 1) != 1 || (params.basicpy_working_size ?: 128) != 128 || (params.basicpy_device ?: 'cpu') != 'cpu') {
            error 'Sampling, channel workers, working size and device selection require the native Orion reader. Set --basicpy_reader tifffile for compatible OME-TIFFs.'
        }
        command = "/opt/main.py -i ${q(image)} -o . --output-flatfield ${q(prefix)} --output-darkfield ${q(prefix)} ${dark} ${args}"
    }
    """
    export OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 OMP_NUM_THREADS=1
    ${command}

    cat <<-END_VERSIONS > versions.yml
    "${task.process}":
        basicpy: \$(python3 -c "from importlib.metadata import version; print(version('basicpy'))")
    END_VERSIONS
    """

    stub:
    // Exit if running this module with -profile conda / -profile mamba
    if (workflow.profile.tokenize(',').intersect(['conda', 'mamba']).size() >= 1) {
        error "Basicpy module does not support Conda. Please use Docker / Singularity instead."
    }
    def prefix  = task.ext.prefix ?: "${meta.id}"
    def VERSION = "1.2.0" // WARN: Version information not provided by tool on CLI. Please update this string when bumping
    """
    touch ${prefix}-dfp.ome.tif
    touch ${prefix}-ffp.ome.tif

    cat <<-END_VERSIONS > versions.yml
    "${task.process}":
        basicpy: $VERSION
    END_VERSIONS
    """
}
