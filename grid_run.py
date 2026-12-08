#!/usr/bin/env python3
"""Run grid_search.sh end to end under run_monitored.py, detached, with
progress checks and an end-of-run review package.

Subcommands:
  start   [options] -- GRID_SEARCH_ARGS   launch in the background, return at once
  status  [RUN_DIR]                        progress of a run (default: newest)
  stop    [RUN_DIR]                        stop a run (its containers too)
  summarize [RUN_DIR]                      (re)build the review files
  list                                     all runs under --runs-root

Everything for one run lives in one directory, <runs-root>/<stamp>[_<name>]/:
  run_info.txt               command line, host, start time
  plan.txt                   grid_search.sh --dry-run output (the grid to run)
  driver.log                 this wrapper's own log
  monitor/                   run_monitored.py logs: .out (grid_search.sh
                             output), .metrics.tsv, .monitor.log
  grid_<stamp>/              grid_search.sh output: params.txt, manifest.tsv,
                             s<size>_i<iters>_r<rep>/ per grid point
  STATE                      running | finished (exit N)
  SUMMARY.txt                written when the run ends: params, per-point
                             results, failures, resource peaks
  combined_taxonomy.tsv      every point's taxonomy_table.tsv, one long table
  combined_accessions.tsv    every point's accession_table.tsv, one long table

Examples:
  ./grid_run.py start --name slimNT_base -- \\
      -q inputs/reads.fa -d /data/slimNT/v3.1/base/slimNT \\
      -s 100,500,1000,5000 -i 5,10,20,50 -r 3 -j 6
  ./grid_run.py status
  ./grid_run.py stop
  ./grid_run.py summarize grid_runs/20261208_101500_slimNT_base

Do not pass -o/--outdir to grid_search.sh; the run directory is used.
Uses only the Python standard library.
"""

import argparse
import csv
import datetime as dt
import glob
import os
import signal
import socket
import statistics
import subprocess
import sys
import time

REPO_DIR = os.path.dirname(os.path.abspath(__file__))
GRID_SCRIPT = os.path.join(REPO_DIR, "grid_search.sh")
MONITOR_SCRIPT = os.path.join(REPO_DIR, "run_monitored.py")
DEFAULT_RUNS_ROOT = os.path.join(os.getcwd(), "grid_runs")


def now():
    return dt.datetime.now().strftime("%F %T")


def fmt_dur(s):
    s = int(s)
    return f"{s // 3600}h{s % 3600 // 60:02d}m{s % 60:02d}s"


def read_text(path, default=""):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return default


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_pid(path):
    try:
        return int(read_text(path).strip())
    except ValueError:
        return None


# ── Locating run pieces ───────────────────────────────────────────────────

def list_runs(runs_root):
    return sorted(
        d for d in glob.glob(os.path.join(runs_root, "*"))
        if os.path.isfile(os.path.join(d, "run_info.txt"))
    )


def resolve_run(arg, runs_root):
    if arg:
        if not os.path.isfile(os.path.join(arg, "run_info.txt")):
            sys.exit(f"Error: {arg} is not a grid_run.py run directory")
        return os.path.abspath(arg)
    runs = list_runs(runs_root)
    if not runs:
        sys.exit(f"Error: no runs found under {runs_root}")
    return runs[-1]


def grid_dir(run_dir):
    found = sorted(glob.glob(os.path.join(run_dir, "grid_*")))
    return found[-1] if found else None


def monitor_file(run_dir, suffix):
    found = sorted(glob.glob(os.path.join(run_dir, "monitor", f"grid_*{suffix}")))
    return found[-1] if found else None


def read_params(gdir):
    params = {}
    for line in read_text(os.path.join(gdir, "params.txt") if gdir else "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            params[k.strip()] = v.strip()
    return params


def read_manifest(gdir):
    path = os.path.join(gdir, "manifest.tsv") if gdir else ""
    try:
        with open(path, newline="") as f:
            return list(csv.DictReader(f, delimiter="\t"))
    except OSError:
        return []


def planned_points(run_dir, gdir):
    p = read_params(gdir).get("grid_points")
    if p and p.isdigit():
        return int(p)
    first = read_text(os.path.join(run_dir, "plan.txt")).split("\n", 1)[0]
    # "# N grid points, ..."
    parts = first.split()
    if len(parts) > 1 and parts[1].isdigit():
        return int(parts[1])
    return None


def run_state(run_dir):
    state = read_text(os.path.join(run_dir, "STATE")).strip() or "unknown"
    pid = read_pid(os.path.join(run_dir, "driver.pid"))
    if state == "running" and (pid is None or not pid_alive(pid)):
        state = "died (driver no longer running; run `summarize` to review what finished)"
    return state


def point_tag(row):
    return f"s{row['sample_size']}_i{row['iterations']}_r{row['replicate']}"


# ── start ─────────────────────────────────────────────────────────────────

def cmd_start(args):
    grid_args = args.grid_args
    if grid_args and grid_args[0] == "--":
        grid_args = grid_args[1:]
    if not grid_args:
        sys.exit("Error: give grid_search.sh arguments after --")
    for a in grid_args:
        if a in ("-o", "--outdir", "-n", "--dry-run", "-h", "--help"):
            sys.exit(f"Error: do not pass {a} to grid_search.sh through grid_run.py")
    for script in (GRID_SCRIPT, MONITOR_SCRIPT):
        if not os.access(script, os.X_OK):
            sys.exit(f"Error: {script} not found or not executable")

    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    name = f"{stamp}_{args.name}" if args.name else stamp
    run_dir = os.path.join(os.path.abspath(args.runs_root), name)
    if os.path.exists(run_dir):
        sys.exit(f"Error: {run_dir} already exists")

    # Validate the arguments with a dry run before detaching.
    dry = subprocess.run([GRID_SCRIPT, *grid_args, "--dry-run"],
                         capture_output=True, text=True)
    if dry.returncode != 0:
        sys.stderr.write(dry.stderr or dry.stdout)
        sys.exit("Error: grid_search.sh rejected the arguments (nothing started)")

    os.makedirs(os.path.join(run_dir, "monitor"))
    with open(os.path.join(run_dir, "plan.txt"), "w") as f:
        f.write(dry.stdout)
        if dry.stderr:
            f.write("\n# stderr:\n" + dry.stderr)
    with open(os.path.join(run_dir, "run_info.txt"), "w") as f:
        f.write(f"started:   {dt.datetime.now().isoformat(timespec='seconds')}\n")
        f.write(f"host:      {socket.gethostname()}\n")
        f.write(f"cwd:       {os.getcwd()}\n")
        f.write(f"grid args: {' '.join(grid_args)}\n")
        f.write(f"interval:  {args.interval:g}s\n")
    with open(os.path.join(run_dir, "STATE"), "w") as f:
        f.write("running\n")

    log = open(os.path.join(run_dir, "driver.log"), "ab")
    driver = subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "_drive",
         "--interval", str(args.interval), run_dir, "--", *grid_args],
        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    with open(os.path.join(run_dir, "driver.pid"), "w") as f:
        f.write(f"{driver.pid}\n")

    total = planned_points(run_dir, None)
    print(f"Grid run started in the background ({total or '?'} grid points).")
    print(f"  run dir:  {run_dir}")
    print(f"  status:   {sys.argv[0]} status {run_dir}")
    print(f"  stop:     {sys.argv[0]} stop {run_dir}")
    print(f"  review:   {run_dir}/SUMMARY.txt (written when the run ends)")


# ── _drive (the detached process) ─────────────────────────────────────────

def cmd_drive(args):
    run_dir = args.run_dir
    grid_args = args.grid_args[1:] if args.grid_args[:1] == ["--"] else args.grid_args
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    def log(msg):
        print(f"[{now()}] {msg}", flush=True)

    cmd = [sys.executable, MONITOR_SCRIPT, "--interval", str(args.interval),
           "--logdir", os.path.join(run_dir, "monitor"),
           "grid", "--", *grid_args, "--outdir", run_dir]
    log("Launching: " + " ".join(cmd))
    child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL)

    stopped = []

    def forward(signum, _frame):
        stopped.append(signum)
        log(f"Received {signal.Signals(signum).name}; stopping the grid")
        try:
            child.send_signal(signal.SIGTERM)
        except ProcessLookupError:
            pass

    signal.signal(signal.SIGTERM, forward)
    signal.signal(signal.SIGINT, forward)
    rc = child.wait()
    log(f"run_monitored.py exited {rc}")

    with open(os.path.join(run_dir, "STATE"), "w") as f:
        f.write(f"{'stopped' if stopped else 'finished'} (exit {rc})\n")
    try:
        write_review(run_dir, rc)
        log(f"Review written: {os.path.join(run_dir, 'SUMMARY.txt')}")
    except Exception as e:  # keep the run's exit status even if review fails
        log(f"Writing the review failed: {e!r}")
    try:
        os.remove(os.path.join(run_dir, "driver.pid"))
    except OSError:
        pass
    sys.exit(rc)


# ── status ────────────────────────────────────────────────────────────────

def running_containers(gdir):
    if not gdir:
        return None
    grid_id = os.path.basename(gdir)[len("grid_"):]
    try:
        res = subprocess.run(
            ["docker", "ps", "--filter", f"label=censuscope-grid={grid_id}",
             "--format", "{{.Names}}\t{{.RunningFor}}"],
            capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    out = []
    for line in res.stdout.splitlines():
        name, _, running_for = line.partition("\t")
        out.append((name.split(f"csgrid_{grid_id}_", 1)[-1], running_for))
    return sorted(out)


def cmd_status(args):
    run_dir = resolve_run(args.run_dir, args.runs_root)
    gdir = grid_dir(run_dir)
    rows = read_manifest(gdir)
    total = planned_points(run_dir, gdir)
    state = run_state(run_dir)
    failed = [r for r in rows if r.get("exit_code") != "0"]

    started = os.path.getmtime(os.path.join(run_dir, "run_info.txt"))
    end_marker = os.path.join(run_dir, "STATE")
    end = time.time() if state.startswith("running") else os.path.getmtime(end_marker)
    elapsed = end - started

    print(f"Run:       {run_dir}")
    print(f"State:     {state}")
    print(f"Elapsed:   {fmt_dur(elapsed)}")
    if total:
        pct = 100.0 * len(rows) / total
        print(f"Progress:  {len(rows)}/{total} grid points done ({pct:.0f}%), {len(failed)} failed")
    else:
        print(f"Progress:  {len(rows)} grid points done, {len(failed)} failed")

    if state.startswith("running") and not gdir:
        print("Running:   starting up (grid_search.sh has not created its directory yet)")
    elif state.startswith("running"):
        jobs = read_params(gdir).get("jobs", "?")
        walls = [int(r["wall_seconds"]) for r in rows if r.get("wall_seconds", "").isdigit()]
        if total and walls and jobs.isdigit():
            remaining = total - len(rows)
            eta = statistics.mean(walls) * remaining / int(jobs)
            print(f"ETA:       ~{fmt_dur(eta)} (rough; the largest grid points run first, "
                  f"so this tends to overestimate)")
        conts = running_containers(gdir)
        if conts is None:
            print("Running:   (could not query docker)")
        else:
            print(f"Running:   {len(conts)} container(s)")
            for tag, running_for in conts:
                print(f"             {tag:<24} {running_for}")

    if failed:
        print("Failed:")
        for r in failed:
            print(f"             {point_tag(r):<24} exit {r['exit_code']}  "
                  f"(log: {os.path.join(gdir, point_tag(r), 'stdout.log')})")

    mlog = monitor_file(run_dir, ".monitor.log")
    if mlog:
        lines = read_text(mlog).splitlines()
        samples = [l for l in lines if l.startswith("[") and "] +" in l]
        warnings = [l for l in lines if l.strip().startswith("WARNING:")]
        if samples:
            print(f"Last sample: {samples[-1]}")
        if warnings:
            print(f"Warnings:  {len(warnings)} so far; latest: {warnings[-1].strip()}")
        print(f"Monitor:   {mlog}")

    summary = os.path.join(run_dir, "SUMMARY.txt")
    if os.path.isfile(summary):
        print(f"Review:    {summary}")


# ── stop ──────────────────────────────────────────────────────────────────

def cmd_stop(args):
    run_dir = resolve_run(args.run_dir, args.runs_root)
    pid = read_pid(os.path.join(run_dir, "driver.pid"))
    if pid is None or not pid_alive(pid):
        sys.exit(f"Not running: {run_dir} ({run_state(run_dir)})")
    os.kill(pid, signal.SIGTERM)
    print(f"Sent SIGTERM to the run (driver PID {pid}). Its containers are stopped,")
    print("then SUMMARY.txt is written for the grid points that finished.")


# ── list ──────────────────────────────────────────────────────────────────

def cmd_list(args):
    runs = list_runs(args.runs_root)
    if not runs:
        print(f"No runs under {args.runs_root}")
        return
    for run_dir in runs:
        gdir = grid_dir(run_dir)
        rows = read_manifest(gdir)
        total = planned_points(run_dir, gdir)
        print(f"{os.path.basename(run_dir):<40} {len(rows)}/{total or '?'} done  "
              f"{run_state(run_dir)}")


# ── Review files ──────────────────────────────────────────────────────────

def combine(gdir, rows, filename, out_path):
    """Merge one results table from every grid point into a long TSV.
    Returns {tag: [data rows]} for the points that had the file."""
    per_point = {}
    header = None
    with open(out_path, "w", newline="") as out:
        writer = csv.writer(out, delimiter="\t")
        for r in sorted(rows, key=lambda r: (int(r["sample_size"]), int(r["iterations"]),
                                             int(r["replicate"]))):
            res = r.get("results_dir", "NA")
            path = os.path.join(res, filename)
            if res == "NA" or not os.path.isfile(path):
                continue
            with open(path, newline="") as f:
                reader = csv.reader(f, delimiter="\t")
                file_header = next(reader, None)
                if file_header is None:
                    continue
                if header is None:
                    header = file_header
                    writer.writerow(["sample_size", "iterations", "replicate", *header])
                elif file_header != header:
                    print(f"Warning: {path} has a different header; columns kept in file order",
                          file=sys.stderr)
                data = [row for row in reader if row]
                per_point[point_tag(r)] = data
                for row in data:
                    writer.writerow([r["sample_size"], r["iterations"], r["replicate"], *row])
        if header is None:
            writer.writerow(["sample_size", "iterations", "replicate"])
    return per_point


def top_taxon(data):
    best = None
    for row in data:
        try:
            pct = float(row[2])
        except (IndexError, ValueError):
            continue
        if best is None or pct > best[0]:
            best = (pct, row[1])
    return f"{best[1]} ({best[0]:.4f})" if best else "-"


def tail(path, n):
    lines = read_text(path).rstrip("\n").splitlines()
    return lines[-n:]


def write_review(run_dir, rc=None):
    gdir = grid_dir(run_dir)
    rows = read_manifest(gdir)
    total = planned_points(run_dir, gdir)
    tax = combine(gdir, rows, "taxonomy_table.tsv",
                  os.path.join(run_dir, "combined_taxonomy.tsv"))
    combine(gdir, rows, "accession_table.tsv",
            os.path.join(run_dir, "combined_accessions.tsv"))

    ok = [r for r in rows if r.get("exit_code") == "0"]
    failed = [r for r in rows if r.get("exit_code") != "0"]
    missing = (total - len(rows)) if total else 0

    L = []
    bar = "═" * 72
    L += [bar, f"CensuScope grid run summary  ({now()})", bar, ""]
    L += [f"Run directory: {run_dir}"]
    L += read_text(os.path.join(run_dir, "run_info.txt")).rstrip("\n").splitlines()
    if rc is not None:
        L += [f"finished:  {now()} (run_monitored.py exit {rc})"]
    L += [f"state:     {run_state(run_dir)}", ""]

    L += ["Outcome", "-------"]
    L += [f"  {len(ok)} succeeded, {len(failed)} failed, "
          f"{missing} not run (of {total or '?'} planned)"]
    if failed or missing:
        L += ["  RESULT: INCOMPLETE"]
    else:
        L += ["  RESULT: ALL GRID POINTS SUCCEEDED"]
    L += [""]

    L += ["Parameters (grid_search.sh params.txt)", "---------------------------------------"]
    L += ["  " + l for l in read_text(os.path.join(gdir, "params.txt") if gdir else "")
          .rstrip("\n").splitlines()] or ["  (none: grid_search.sh did not start)"]
    L += [""]

    L += ["Grid points", "-----------"]
    L += [f"  {'size':>8} {'iters':>6} {'rep':>4} {'exit':>5} {'wall':>10} {'taxa':>6}  top taxon (fraction)"]
    for r in sorted(rows, key=lambda r: (int(r["sample_size"]), int(r["iterations"]),
                                         int(r["replicate"]))):
        tag = point_tag(r)
        data = tax.get(tag)
        wall = fmt_dur(int(r["wall_seconds"])) if r.get("wall_seconds", "").isdigit() else "?"
        L += [f"  {r['sample_size']:>8} {r['iterations']:>6} {r['replicate']:>4} "
              f"{r['exit_code']:>5} {wall:>10} {len(data) if data is not None else '-':>6}  "
              f"{top_taxon(data) if data else '-'}"]
    L += [""]

    # Mean wall time per (size, iterations), over successful replicates.
    groups = {}
    for r in ok:
        if r.get("wall_seconds", "").isdigit():
            groups.setdefault((int(r["sample_size"]), int(r["iterations"])), []).append(
                int(r["wall_seconds"]))
    if groups:
        L += ["Mean wall time per grid cell (successful replicates)",
              "----------------------------------------------------"]
        for (s, i), walls in sorted(groups.items()):
            L += [f"  size {s:>8}  iters {i:>5}  n={len(walls)}  {fmt_dur(statistics.mean(walls))}"]
        L += [""]

    if failed:
        L += ["Failures (last lines of each point's stdout.log)",
              "------------------------------------------------"]
        for r in failed:
            log = os.path.join(gdir, point_tag(r), "stdout.log")
            L += [f"  {point_tag(r)}: exit {r['exit_code']}  ({log})"]
            L += ["    | " + l for l in tail(log, 8)]
        L += [""]

    mlog = monitor_file(run_dir, ".monitor.log")
    if mlog:
        lines = read_text(mlog).splitlines()
        n_warn = sum(1 for l in lines if l.strip().startswith("WARNING:"))
        if "Peaks:" in lines:
            i = lines.index("Peaks:")
            L += ["Resource peaks (run_monitored.py)", "---------------------------------"]
            L += [l for l in lines[i + 1:] if l.startswith("  ")]
        L += [f"  resource warnings during the run: {n_warn}", ""]

    out = monitor_file(run_dir, ".out")
    L += ["Files", "-----"]
    L += [f"  combined taxonomy:   {os.path.join(run_dir, 'combined_taxonomy.tsv')}",
          f"  combined accessions: {os.path.join(run_dir, 'combined_accessions.tsv')}",
          f"  manifest:            {os.path.join(gdir, 'manifest.tsv') if gdir else '-'}",
          f"  per-point results:   {gdir + '/s<size>_i<iters>_r<rep>/' if gdir else '-'}",
          f"  grid_search output:  {out or '-'}",
          f"  monitor log:         {mlog or '-'}",
          f"  metrics (TSV):       {monitor_file(run_dir, '.metrics.tsv') or '-'}"]
    if out:
        L += ["", "Last lines of grid_search.sh output", "-----------------------------------"]
        L += ["  " + l for l in tail(out, 5)]

    with open(os.path.join(run_dir, "SUMMARY.txt"), "w") as f:
        f.write("\n".join(L) + "\n")


def cmd_summarize(args):
    run_dir = resolve_run(args.run_dir, args.runs_root)
    if run_state(run_dir).startswith("running"):
        print("Note: the run is still going; this is a partial review.", file=sys.stderr)
    write_review(run_dir)
    print(read_text(os.path.join(run_dir, "SUMMARY.txt")), end="")


# ── Main ──────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs-root", default=DEFAULT_RUNS_ROOT,
                        help="parent directory of run directories (default: ./grid_runs)")
    sub = parser.add_subparsers(dest="cmd", required=True,
                                metavar="{start,status,stop,summarize,list}")

    p = sub.add_parser("start", help="launch a grid run in the background")
    p.add_argument("--name", help="label appended to the run directory name")
    p.add_argument("--interval", type=float, default=60,
                   help="seconds between resource samples (default: 60)")
    p.add_argument("grid_args", nargs=argparse.REMAINDER,
                   help="-- then grid_search.sh arguments")
    p.set_defaults(func=cmd_start)

    for name, func, helptext in (
        ("status", cmd_status, "show progress"),
        ("stop", cmd_stop, "stop a run"),
        ("summarize", cmd_summarize, "write SUMMARY.txt and combined TSVs now"),
    ):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("run_dir", nargs="?", help="run directory (default: newest)")
        p.set_defaults(func=func)

    p = sub.add_parser("list", help="list runs")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("_drive")  # internal: the detached process
    p.add_argument("--interval", type=float, default=60)
    p.add_argument("run_dir")
    p.add_argument("grid_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_drive)

    args = parser.parse_args()
    args.runs_root = os.path.abspath(args.runs_root)
    if getattr(args, "interval", 1) <= 0:
        parser.error("--interval must be positive")
    args.func(args)


if __name__ == "__main__":
    main()
