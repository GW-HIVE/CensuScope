#!/bin/bash
#
# Build BLAST nucleotide indexes (makeblastdb) for the slimNT release
# variants, using the censuscope Docker image. Fire and forget: by default the
# script checks its inputs, detaches, prints where its log is, and returns.
#
# Layout (default root /data/slimNT/v3.1):
#
#   <root>/base/<name>.fa             input FASTA(s) (.fa, .fasta, .fna)
#   <root>/base/<name>.n*             BLAST DB, written next to its FASTA
#   <root>/base/.<name>.complete      written after the DB is built and verified
#   <root>/annotated/...              same, for the annotated variant
#   <root>/logs/index_<stamp>.log     run log; the last line is the RESULT
#   <root>/logs/index_<stamp>/        one makeblastdb log per database
#   <root>/logs/index_latest.log      symlink to the newest run log
#
# Each variant directory can then be mounted as /app/blastdb, e.g.
#   ./grid_search.sh --database /data/slimNT/v3.1/base/<name> ...
# (grid_search.sh also expects a taxonomy.db in that directory.)
#
# A database is skipped when its .complete marker exists and the FASTA has
# not changed since; use --force to rebuild anyway. An interrupted build
# leaves a .building marker and is rebuilt on the next run.
#
# Examples:
#   ./build_slimnt_index.sh                  # both variants, detached
#   ./build_slimnt_index.sh --dry-run        # show what would be built
#   ./build_slimnt_index.sh annotated        # one variant
#   ./build_slimnt_index.sh --foreground     # stay attached, echo the log
#
# Check on it / stop it:
#   tail -f /data/slimNT/v3.1/logs/index_latest.log
#   tail -1 /data/slimNT/v3.1/logs/index_latest.log      # RESULT: ...
#   kill "$(cat /data/slimNT/v3.1/logs/index.pid)"

set -Eeuo pipefail
shopt -s nullglob

usage() {
    cat <<'EOF'
Usage: build_slimnt_index.sh [options] [VARIANT ...]

Runs makeblastdb (via the censuscope Docker image) on every FASTA in
<root>/<VARIANT>/. VARIANT defaults to: base annotated

Options:
  -r, --root DIR      slimNT release directory (default: /data/slimNT/v3.1)
  -l, --logdir DIR    Log directory (default: <root>/logs)
  -I, --image NAME    Docker image (default: censuscope)
      --force         Rebuild databases that are already built
      --foreground    Run attached and echo the log (default: detach)
  -n, --dry-run       Show what would be built or skipped, then exit
  -h, --help          Show this help
EOF
}

die()  { echo "Error: $*" >&2; exit 1; }
warn() { echo "Warning: $*" >&2; }
need_arg() { [[ $# -ge 2 && -n "$2" ]] || die "option $1 requires a value"; }
ts() { date '+%F %T'; }
fmt_dur() { printf '%dh%02dm%02ds' $(( $1 / 3600 )) $(( $1 % 3600 / 60 )) $(( $1 % 60 )); }

# ── Defaults and arguments ────────────────────────────────────────────────

ROOT="/data/slimNT/v3.1"
LOG_ROOT=""
IMAGE="censuscope"
FORCE=0
FOREGROUND=0
DRY_RUN=0
VARIANTS=()
ORIG_ARGS=("$@")

while (( $# )); do
    case "$1" in
        -r|--root)      need_arg "$@"; ROOT="$2"; shift 2 ;;
        -l|--logdir)    need_arg "$@"; LOG_ROOT="$2"; shift 2 ;;
        -I|--image)     need_arg "$@"; IMAGE="$2"; shift 2 ;;
        --force)        FORCE=1; shift ;;
        --foreground)   FOREGROUND=1; shift ;;
        -n|--dry-run)   DRY_RUN=1; shift ;;
        -h|--help)      usage; exit 0 ;;
        -*)             usage >&2; die "unknown option: $1" ;;
        *)              VARIANTS+=("${1%/}"); shift ;;
    esac
done
(( ${#VARIANTS[@]} )) || VARIANTS=(base annotated)

[[ -d "$ROOT" ]] || die "slimNT root not found: $ROOT"
ROOT="$(realpath "$ROOT")"
LOG_ROOT="$(realpath -m "${LOG_ROOT:-$ROOT/logs}")"
PID_FILE="$LOG_ROOT/index.pid"

# ── Discover FASTAs ───────────────────────────────────────────────────────

TASKS=()   # "variant<TAB>name<TAB>fasta"
for v in "${VARIANTS[@]}"; do
    dir="$ROOT/$v"
    [[ -d "$dir" ]] || die "variant directory not found: $dir"
    [[ "$v" =~ ^[A-Za-z0-9._-]+$ ]] || die "invalid variant name '$v'"
    found=0
    for f in "$dir"/*.{fa,fasta,fna}.{gz,bz2,xz,zst}; do
        warn "skipping compressed file (makeblastdb needs uncompressed FASTA): $f"
    done
    for f in "$dir"/*.{fa,fasta,fna}; do
        [[ -f "$f" ]] || continue
        name="$(basename "$f")"; name="${name%.*}"
        [[ "$name" =~ ^[A-Za-z0-9._-]+$ ]] || die "invalid FASTA name '$name' in $dir (letters, digits, . _ - only)"
        for t in ${TASKS[@]+"${TASKS[@]}"}; do
            [[ "$t" == "$v"$'\t'"$name"$'\t'* ]] \
                && die "two FASTAs in $dir map to the same database '$name'"
        done
        TASKS+=("$v"$'\t'"$name"$'\t'"$f")
        found=1
    done
    (( found )) || die "no FASTA (.fa, .fasta, .fna) found in $dir"
    (( DRY_RUN )) || [[ -w "$dir" ]] || die "no write permission in $dir (databases are written next to the FASTA)"
done

# ── State ─────────────────────────────────────────────────────────────────

# BLAST DB files for prefix $1: single-volume (name.nsq) and multi-volume
# (name.00.nsq, name.nal). All makeblastdb nucleotide extensions are n + 2 chars.
db_files() { local p=$1; printf '%s\n' "$p".n?? "$p".[0-9][0-9].n??; }

state_of() {   # dir name fasta
    local dir=$1 name=$2 fasta=$3 marker="$1/.$2.complete"
    if (( FORCE )); then echo "build (forced)"
    elif [[ -e "$dir/.$name.building" ]]; then echo "build (previous build incomplete)"
    elif [[ -f "$marker" ]]; then
        if [[ "$fasta" -nt "$marker" ]] \
           || [[ "$(sed -n 's/^size=//p' "$marker")" != "$(stat -c %s "$fasta")" ]]; then
            echo "build (FASTA changed since last build)"
        elif [[ -z "$(db_files "$dir/$name")" ]]; then
            echo "build (marker present but DB files missing)"
        else
            echo "skip (built)"
        fi
    elif [[ -n "$(db_files "$dir/$name")" ]]; then
        echo "build (existing DB files have no marker; rebuilding)"
    else
        echo "build (new)"
    fi
}

print_plan() {
    local t v name fasta
    for t in "${TASKS[@]}"; do
        IFS=$'\t' read -r v name fasta <<< "$t"
        printf '  %-40s %s\n' "$v/$name" "$(state_of "$ROOT/$v" "$name" "$fasta")"
    done
}

if (( DRY_RUN )); then
    echo "slimNT root: $ROOT"
    print_plan
    exit 0
fi

# ── Pre-flight (both the launching and the detached process run this) ────

command -v docker > /dev/null || die "docker not found"
docker image inspect "$IMAGE" > /dev/null 2>&1 \
    || die "docker image '$IMAGE' not found (build it with: docker build -t $IMAGE .)"
mkdir -p "$LOG_ROOT" || die "cannot create log directory $LOG_ROOT"
[[ -w "$LOG_ROOT" ]] || die "no write permission in log directory $LOG_ROOT"
if [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null \
   && [[ "$(cat "$PID_FILE")" != "$$" ]]; then
    die "another index build is running (PID $(cat "$PID_FILE"); $PID_FILE)"
fi

STAMP="${SLIMNT_INDEX_STAMP:-$(date +%Y%m%d_%H%M%S)}"
LOG="$LOG_ROOT/index_${STAMP}.log"
STEP_LOG_DIR="$LOG_ROOT/index_${STAMP}"

# ── Detach ────────────────────────────────────────────────────────────────

if (( ! FOREGROUND )); then
    SLIMNT_INDEX_STAMP="$STAMP" SLIMNT_INDEX_DETACHED=1 setsid nohup "$0" --foreground "${ORIG_ARGS[@]}" \
        >> "$LOG" 2>&1 < /dev/null &
    child=$!
    # Give the detached copy a moment, so a failure in it shows up here.
    for _ in 1 2 3 4 5; do
        sleep 1
        [[ -f "$PID_FILE" ]] && break
        kill -0 "$child" 2>/dev/null || break
    done
    if ! kill -0 "$child" 2>/dev/null && ! grep -q '^RESULT:' "$LOG" 2>/dev/null; then
        die "the detached build exited immediately; see $LOG"
    fi
    echo "Index build started in the background (${#TASKS[@]} database(s))."
    echo "  log:     $LOG"
    echo "  follow:  tail -f $LOG_ROOT/index_latest.log"
    echo "  result:  tail -1 $LOG_ROOT/index_latest.log"
    echo "  stop:    kill \"\$(cat $PID_FILE)\""
    exit 0
fi

# ── Foreground / detached run ─────────────────────────────────────────────

mkdir -p "$STEP_LOG_DIR"
ln -sfn "$(basename "$LOG")" "$LOG_ROOT/index_latest.log"
if [[ -n "${SLIMNT_INDEX_DETACHED:-}" ]]; then
    exec >> "$LOG" 2>&1
else
    exec > >(tee -a "$LOG") 2>&1
fi
echo $$ > "$PID_FILE"

LABEL="censuscope-index=$STAMP"
PIDS=()

finish() {   # rc message
    echo
    echo "RESULT: $2"
    rm -f "$PID_FILE"
    exit "$1"
}

on_signal() {
    echo "[$(ts)] Interrupted; stopping makeblastdb containers..."
    (( ${#PIDS[@]} )) && kill "${PIDS[@]}" 2>/dev/null
    docker ps -q --filter "label=$LABEL" | xargs -r docker kill > /dev/null
    finish 130 "INTERRUPTED (partial databases are marked .building and will be rebuilt)"
}
trap on_signal INT TERM HUP
trap 'rm -f "$PID_FILE"' EXIT

IMAGE_ID="$(docker image inspect --format '{{.Id}}' "$IMAGE")"

echo "slimNT BLAST index build"
echo "  date:      $(date -Is)"
echo "  host:      $(hostname)"
echo "  image:     $IMAGE (${IMAGE_ID:0:19})"
echo "  root:      $ROOT"
echo "  log:       $LOG"
echo "  step logs: $STEP_LOG_DIR/"
echo "  free disk: $(df -h --output=avail "$ROOT" | tail -1 | tr -d ' ')"
echo "  blast:     $(docker run --rm --entrypoint makeblastdb "$IMAGE" -version 2>/dev/null | head -1 || echo unknown)"
echo
echo "Plan:"
print_plan

build_one() {   # variant name fasta
    local v=$1 name=$2 fasta=$3 dir="$ROOT/$1"
    : > "$dir/.$name.building" || return
    rm -f "$dir/.$name.complete" $(db_files "$dir/$name") "$dir/$name".n??-lock || return
    docker run --rm --label "$LABEL" --user "$(id -u):$(id -g)" \
        -v "$dir:/app/blastdb" "$IMAGE" \
        build-blast "/app/blastdb/$(basename "$fasta")" "/app/blastdb/$name" || return
    echo
    echo "Verifying with blastdbcmd -info"
    docker run --rm --label "$LABEL" --entrypoint blastdbcmd \
        -v "$dir:/app/blastdb:ro" "$IMAGE" -db "/app/blastdb/$name" -info || return
    {
        echo "built=$(date -Is)"
        echo "image=$IMAGE_ID"
        echo "fasta=$fasta"
        echo "size=$(stat -c %s "$fasta")"
    } > "$dir/.$name.complete" || return
    rm -f "$dir/.$name.building"
}

run_step() {   # label log command...
    local label=$1 log=$2; shift 2
    local start rc=0
    trap - INT TERM HUP
    echo "[$(ts)] START $label  ->  $log"
    start=$(date +%s)
    "$@" > "$log" 2>&1 || rc=$?
    echo "[$(ts)] END   $label: exit $rc, $(fmt_dur $(( $(date +%s) - start )))"
    exit "$rc"
}

# Builds run concurrently: makeblastdb is mostly single-threaded and IO-bound.
echo
START=$(date +%s)
n_built=0
for t in "${TASKS[@]}"; do
    IFS=$'\t' read -r v name fasta <<< "$t"
    [[ "$(state_of "$ROOT/$v" "$name" "$fasta")" == build* ]] || continue
    run_step "$v/$name" "$STEP_LOG_DIR/${v}__${name}.log" build_one "$v" "$name" "$fasta" &
    PIDS+=($!)
    n_built=$(( n_built + 1 ))
done
(( n_built )) || echo "[$(ts)] Nothing to build."
for p in ${PIDS[@]+"${PIDS[@]}"}; do
    wait "$p" 2>/dev/null || true
done

# ── Summary ───────────────────────────────────────────────────────────────

echo
echo "════════════════════════════════════════════════════════════════════"
echo "[$(ts)] Summary ($(fmt_dur $(( $(date +%s) - START ))))"
echo "════════════════════════════════════════════════════════════════════"
failed=0
for t in "${TASKS[@]}"; do
    IFS=$'\t' read -r v name fasta <<< "$t"
    dir="$ROOT/$v"
    if [[ -f "$dir/.$name.complete" && ! -e "$dir/.$name.building" ]]; then
        size="$(du -ch $(db_files "$dir/$name") | tail -1 | cut -f1)"
        echo "  OK      $v/$name  ($size)  ->  --database $dir/$name"
        [[ -f "$dir/taxonomy.db" ]] \
            || echo "          note: no taxonomy.db in $dir (needed by CensuScope runs)"
    else
        echo "  FAILED  $v/$name  (see $STEP_LOG_DIR/${v}__${name}.log)"
        tail -n 5 "$STEP_LOG_DIR/${v}__${name}.log" 2>/dev/null | sed 's/^/          | /'
        failed=$(( failed + 1 ))
    fi
done

if (( failed )); then
    finish 1 "FAILED ($failed of ${#TASKS[@]} database(s)) - log: $LOG"
fi
finish 0 "SUCCESS (${#TASKS[@]} database(s), $n_built built this run) - log: $LOG"
