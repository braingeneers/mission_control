"""Reserved data-lifecycle control-object names and archive prefixes."""

RETENTION_MARKER_NAME = "DATA_LIFECYCLE_RETENTION"
FILE_RETENTION_SUFFIX = f".{RETENTION_MARKER_NAME}"
NOBACKUP_MARKER_NAME = "NOBACKUP"

ARCHIVE_GENERATIONS_PREFIX = "__data_lifecycle_generations__/"
ARCHIVE_GENERATION_CATALOG_KEY_PREFIX = "braingeneers/services/data-lifecycle/archive-generation-catalog/"
