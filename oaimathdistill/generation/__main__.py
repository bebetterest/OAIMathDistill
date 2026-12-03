"""Generation, review, export, candidate exclusion, and run recovery commands."""

import argparse
import json
from pathlib import Path
import sys

from .backends import BackendError
from .methods import load_methods
from .runner import Plan, compact_run, export_run, run
from .artifacts import artifact_names, read_artifact
from .execution import recover_stale_run, run_status
from .exclusions import exclude_candidate


def preview_summary(value):
    overview = value["overview"]
    lines = [f"Output: {value['output']}", f"Fingerprint: {value['fingerprint']}",
             f"Output status: {overview['output_status']}",
             f"Jobs: {overview['jobs']} | Candidate limit: {overview['candidate_limit']} | Concurrency: {overview['concurrency']}",
             f"Generation: {overview['generation_backend']} | Review: {overview['review_backend']}"]
    limit = overview["maximum_calls_before_retries"]
    lines.append(f"Application calls before retries: at most {limit}" if limit is not None else
                 "Application call bound: custom methods determine their own calls")
    for name, backend in overview["backends"].items():
        timeout = "unlimited" if backend['timeout'] == 0 else f"{backend['timeout']}s"
        details = f"Backend {name}: {backend['kind']}, model={backend['model']}, timeout={timeout}"
        if backend.get("proxy_mode") is not None:
            details += f", proxy_mode={backend['proxy_mode']}"
        if backend.get("thinking") is not None:
            details += f", thinking={json.dumps(backend['thinking'], separators=(',', ':'))}"
        if backend.get("reasoning_effort") is not None:
            details += f", reasoning_effort={backend['reasoning_effort']}"
        lines.append(details)
    lines.append(f"Selected sources: {overview['sources']} | Job order: {overview['job_order']} | Random prompt seeds: {overview['prompt_seed']}")
    lines.append(f"Call artifact storage: {overview.get('artifacts', 'files')}")
    if overview.get("reused_generation_calls"):
        lines.append(f"Completed generation calls available for explicit reuse: {overview['reused_generation_calls']}")
    lines.append(f"Automatic retries per failed call: {overview.get('call_retries', 0)}; "
                 f"initial retry delay: {overview.get('retry_delay', 2)}s (exponential, capped at 60s).")
    if overview.get("stop_after_failures"):
        lines.append(f"Stop after {overview['stop_after_failures']} consecutive execution failures; rejected/empty samples do not count.")
    lines.append("Method jobs: " + ", ".join(f"{name}={count}" for name, count in overview["method_jobs"].items()))
    for name, selection in overview["source_selection"].items():
        lines.append(f"Selection {name}: offset={selection['offset']}, units={selection['selected_units']}, "
                     f"papers={selection['selected_manuscripts']}, order={selection['ordering']}")
    lines.extend(["", "METHOD\tSOURCE\tINPUT\tUNIT\tCHARS\tFORM\tLIMIT"])
    for job in value["jobs"][:20]:
        unit = (job.get("selection") or {}).get("unit_kind", "explicit")
        lines.append(f"{job['method']}\t{job['source_id']}\t{job['input_mode']}\t{unit}\t{job['source_characters']}\t{job['params'].get('form', '-')}\t{job['params']['count']}")
    if len(value["jobs"]) > 20:
        lines.append(f"Showing the first 20 of {len(value['jobs'])} jobs; omit --summary for the full plan.")
    lines.append("Source sizes are raw TeX/text characters including location labels, not model tokens.")
    lines.extend(["", "Zero candidates is valid. This preview made no model calls and wrote no files.",
                  "Omit --summary to inspect the complete prompts and output schemas."])
    if overview["output_status"] in {"fingerprint_mismatch", "occupied", "invalid_manifest"}:
        lines.append("Choose a fresh output directory with --output runs/new-name before running.")
    elif overview["output_status"] == "stale_lock":
        lines.append("The lock owner has stopped. Inspect status OUTPUT and use --recover-stale to record and clear stale state.")
    elif overview["output_status"] in {"locked", "locked_unknown"}:
        lines.append("This directory is locked. Inspect its owner before running or exporting.")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="List built-in methods and optional external method files")
    listing.add_argument("--method-file", type=Path, action="append", default=[])
    for name in ("preview", "run"):
        command = commands.add_parser(name)
        command.add_argument("--config", type=Path,
                             default=Path(__file__).resolve().parents[2] / "configs/generation/default.toml",
                             help=("TOML configuration (default: DeepSeek Flash API with thinking, "
                                   "first 1000 retained units)"))
        command.add_argument("--output", type=Path)
        if name == "run":
            command.add_argument("--retry-failed", action="store_true", help="Retry unfinished calls, preserving completed steps")
        else:
            command.add_argument("--summary", action="store_true", help="Show a concise job/backend/call overview without prompts")
    batch = commands.add_parser("batch", help="Prepare, submit, or collect OpenAI Batch API requests")
    batch.add_argument("action", choices=("prepare", "submit", "collect"))
    batch.add_argument("--config", type=Path, required=True)
    batch.add_argument("--output", type=Path, required=True)
    exporter = commands.add_parser("export")
    exporter.add_argument("output", type=Path)
    status = commands.add_parser("status", help="Inspect actual run ownership without model calls")
    status.add_argument("output", type=Path)
    status.add_argument("--recover-stale", action="store_true", help="Record and clear verified stale ownership; never starts generation")
    exclusion = commands.add_parser("exclude", help="Exclude one candidate from future exports, preserving its original records")
    exclusion.add_argument("output", type=Path)
    exclusion.add_argument("candidate_id")
    exclusion.add_argument("--reason", required=True)
    exclusion.add_argument("--evidence-scope", required=True)
    compactor = commands.add_parser("compact", help="Losslessly compact finished call records without model calls")
    compactor.add_argument("output", type=Path)
    inspector = commands.add_parser("artifact", help="List or print logical files in a call attempt")
    inspector.add_argument("attempt", type=Path)
    inspector.add_argument("name", nargs="?")
    args = parser.parse_args()
    try:
        if args.command == "list":
            for name, method in load_methods(args.method_file).items():
                print(f"{name}\t{method.description}")
            return 0
        if args.command == "artifact":
            if args.name is None:
                print("\n".join(artifact_names(args.attempt.resolve())))
            else:
                sys.stdout.buffer.write(read_artifact(args.attempt.resolve(), args.name))
            return 0
        if args.command == "status":
            result = recover_stale_run(args.output.resolve()) if args.recover_stale else run_status(args.output.resolve())
        elif args.command == "exclude":
            result = exclude_candidate(args.output.resolve(), args.candidate_id, args.reason, args.evidence_scope)
            result = {"candidate_id": args.candidate_id, "exclusion": result,
                      "next_step": "Run export on this directory to rebuild existing training files with this exclusion."}
        elif args.command == "compact":
            result = compact_run(args.output.resolve())
        elif args.command == "batch":
            from .batch import batch_run

            result = batch_run(Plan(args.config, args.output), args.action)
        elif args.command == "export":
            result = export_run(args.output.resolve())
        else:
            plan = Plan(args.config, args.output)
            result = plan.preview(include_prompts=not args.summary) if args.command == "preview" else run(plan, retry_failed=args.retry_failed)
        print(preview_summary(result) if args.command == "preview" and args.summary else
              json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if args.command in {"run", "export"} and result.get("job_statuses", {}).get("failed", 0) else 0
    except KeyboardInterrupt:
        print("Interrupted; completed call checkpoints are retained.", file=sys.stderr)
        return 130
    except (BackendError, ValueError, OSError, KeyError, TypeError) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
