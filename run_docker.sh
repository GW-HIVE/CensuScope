#!/bin/bash

# Convenience wrapper for running CensuScope via Docker.
#
# ── First-time setup ──────────────────────────────────────────────────────
#
# 1. Build taxonomy.db (one-time, ~30–60 min depending on connection).
#    Downloads NCBI data and builds the database inside the container,
#    writing taxonomy.db to ./taxonomy/ on the host:
#
#   mkdir -p taxonomy
#   docker run --rm --user "$(id -u):$(id -g)" \
#     -v "$(pwd)/taxonomy:/app/blastdb" censuscope build-taxonomy
#
# 2. Build a BLAST database from your reference FASTA (one-time):
#
#   docker run --rm --user "$(id -u):$(id -g)" \
#     -v "$(pwd)/blastdb:/app/blastdb" censuscope \
#     build-blast /app/blastdb/reference.fasta /app/blastdb/reference
#
# ── Run ───────────────────────────────────────────────────────────────────
# Update paths and arguments below, then run this script.
#
#   TAXONOMY_DIR — host directory containing taxonomy.db
#   BLASTDB_DIR  — host directory containing the BLAST database files
#   INPUT_DIR    — host directory containing your input FASTQ or FASTA file
#   OUTPUT_DIR   — host directory where CensuScope writes its output
#
# The two database directories may be the same; they are mounted separately
# (read-only) at /app/taxonomy and /app/blastdb.

TAXONOMY_DIR="$(pwd)/taxonomy"
BLASTDB_DIR="$(pwd)/blastdb"
BLASTDB_PREFIX="BLASTDB_PREFIX"
INPUT_DIR="$(pwd)/inputs"
QUERY_FILE="QUERY.FILE"
OUTPUT_DIR="$(pwd)/temp_dirs"

mkdir -p "$OUTPUT_DIR"

docker run --rm --user "$(id -u):$(id -g)" \
  -v "$TAXONOMY_DIR:/app/taxonomy:ro" \
  -v "$BLASTDB_DIR:/app/blastdb:ro" \
  -v "$INPUT_DIR:/app/inputs:ro" \
  -v "$OUTPUT_DIR:/app/temp_dirs" \
  censuscope \
  --iterations 5 \
  --sample-size 10 \
  --tax-depth species \
  --query_path "/app/inputs/$QUERY_FILE" \
  --database "/app/blastdb/$BLASTDB_PREFIX" \
  --taxonomy-db /app/taxonomy/taxonomy.db
