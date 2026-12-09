#!/bin/bash

set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# True if $1 is a mount point (i.e. a host directory was mounted there).
is_mounted() {
    awk -v d="$1" '$5 == d { found = 1 } END { exit !found }' /proc/self/mountinfo
}

case "${1:-}" in
    build-taxonomy)
        # Download NCBI taxonomy data and build taxonomy.db into the mounted
        # volume: /app/taxonomy if mounted, else /app/blastdb (older single-
        # directory setups). CENSUSCOPE_DATADIR overrides both.
        shift
        if [[ -z "${CENSUSCOPE_DATADIR:-}" ]]; then
            if is_mounted /app/taxonomy; then
                CENSUSCOPE_DATADIR=/app/taxonomy
            elif is_mounted /app/blastdb; then
                CENSUSCOPE_DATADIR=/app/blastdb
            else
                echo "Error: nothing is mounted at /app/taxonomy, so taxonomy.db would be" >&2
                echo "       lost when the container exits. Add -v <host-dir>:/app/taxonomy." >&2
                exit 1
            fi
        fi
        export CENSUSCOPE_DATADIR
        mkdir -p "$CENSUSCOPE_DATADIR"
        echo "Downloading taxonomy data to $CENSUSCOPE_DATADIR/CensuScopeDB/ ..."
        "$SCRIPT_DIR/lib/download_data.sh" "$@"
        echo "Building taxonomy.db ..."
        "$SCRIPT_DIR/lib/build_database.sh"
        ;;

    build-blast)
        # Build a nucleotide BLAST database from a FASTA file.
        # Usage: build-blast <fasta-file> <db-output-prefix>
        # Example: build-blast /app/blastdb/reference.fasta /app/blastdb/reference
        shift
        FASTA="${1:-}"
        DBOUT="${2:-}"
        if [[ -z "$FASTA" || -z "$DBOUT" ]]; then
            echo "Usage: build-blast <fasta-file> <db-output-prefix>" >&2
            exit 1
        fi
        exec makeblastdb -in "$FASTA" -dbtype nucl -parse_seqids -out "$DBOUT"
        ;;

    check)
        # Verify tools, taxonomy.db, BLAST database(s), and output-dir
        # permissions without running anything.
        # Usage: check [blast-db-prefix]
        shift
        exec "$SCRIPT_DIR/lib/check_setup.sh" "$@"
        ;;

    "")
        echo "Usage: $(basename "$0") <command> [options]" >&2
        echo "" >&2
        echo "Commands:" >&2
        echo "  build-taxonomy [--force]               Download NCBI data and build taxonomy.db" >&2
        echo "  build-blast <fasta> <db-prefix>        Build a BLAST nucleotide database" >&2
        echo "  check [blast-db-prefix]                Verify setup without running anything" >&2
        echo "  <censuscope args>                      Run CensuScope directly" >&2
        echo "" >&2
        echo "Environment:" >&2
        echo "  CENSUSCOPE_DATADIR   Override the output directory for build-taxonomy" >&2
        echo "                       (default: /app/taxonomy if mounted, else /app/blastdb)" >&2
        exit 1
        ;;

    *)
        exec python3 "$SCRIPT_DIR/lib/censuscope.py" "$@"
        ;;
esac
