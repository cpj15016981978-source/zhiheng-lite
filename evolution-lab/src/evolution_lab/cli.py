import argparse
import json
from pathlib import Path
from .bootstrap import initialize
from .dataset.manifest import verify_manifest, write_manifest
from .experiment import run_benchmark, run_experiment, run_generated, run_final_report
from .four_group import run_spec
from .e02c import run_e02c
from .repository import Repository

def main():
    parser = argparse.ArgumentParser(prog="evolve-lab")
    parser.add_argument("command", choices=["init", "verify-dataset", "run-benchmark", "run-e0.2", "run-e0.2b", "run-e0.4", "run-spec", "run-e0.2c", "report", "approve", "approve-memory", "approve-skill", "promote", "rollback"])
    parser.add_argument("--root", default=".")
    parser.add_argument("--id", default="")
    parser.add_argument("--sha", default="")
    parser.add_argument("--approver", default="human")
    parser.add_argument("--n", type=int, default=3)
    args = parser.parse_args()
    root = Path(args.root).expanduser().resolve()

    if args.command == "init":
        initialize(root)
        print(f"Initialized Evolution Lab at: {root}")
    elif args.command == "verify-dataset":
        ok, errors = verify_manifest(root)
        print("DATASET OK" if ok else "DATASET INVALID")
        for error in errors:
            print("-", error)
        if not ok:
            raise SystemExit(1)
    elif args.command == "run-benchmark":
        print(json.dumps(run_benchmark(root), ensure_ascii=False, indent=2))
    elif args.command == "run-e0.2":
        print(json.dumps(run_experiment(root), ensure_ascii=False, indent=2))
    elif args.command == "run-e0.2b":
        print(json.dumps(run_generated(root), ensure_ascii=False, indent=2))
    elif args.command == "run-e0.2c":
        print(json.dumps(run_e02c(root, n=args.n), ensure_ascii=False, indent=2))
    elif args.command == "run-spec":
        print(json.dumps(run_spec(root, n=args.n), ensure_ascii=False, indent=2))
    elif args.command == "run-e0.4":
        print(json.dumps(run_final_report(root), ensure_ascii=False, indent=2))
    elif args.command in ("approve", "promote", "rollback"):
        repo = Repository(root / "data" / "evolution.db")
        if args.command == "approve":
            print(json.dumps(repo.approve_candidate(args.id, args.sha, args.approver), ensure_ascii=False))
        elif args.command == "approve-memory":
            print(json.dumps(repo.approve_memory(int(args.id), args.sha, args.approver), ensure_ascii=False))
        elif args.command == "approve-skill":
            print(json.dumps(repo.approve_skill(int(args.id), args.sha, args.approver), ensure_ascii=False))
        elif args.command == "promote":
            print(json.dumps(repo.promote_candidate(args.id), ensure_ascii=False))
        else:
            print(json.dumps(repo.rollback_release(), ensure_ascii=False))
    elif args.command == "report":
        report = root / "reports" / "e0.1-baseline.json"
        if report.exists():
            print(report.read_text(encoding="utf-8"))
        else:
            print("No report yet. Run: evolve-lab run-benchmark")
            raise SystemExit(1)

if __name__ == "__main__":
    main()
