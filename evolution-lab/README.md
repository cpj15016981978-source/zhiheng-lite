# Project Evolve — Evolution Lab v0.1 (E0.1)

Offline-first E0.1 foundation: versioned task cases, SHA-256 dataset manifests,
SQLite task/run records, deterministic baseline file executor, isolated workspaces,
and independent output verification.

## Requirements
- Python 3.10+
- Windows 10/11, Linux, or macOS
- No model, cloud API, GPU, or third-party runtime dependency

## Install (Windows PowerShell)
```powershell
py -3.10 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[test]"
python -m pytest -v
```

## Initialize and run
```powershell
evolve-lab init --root .
evolve-lab verify-dataset --root .
evolve-lab run-benchmark --root .
evolve-lab report --root .
```
Or use `python -m evolution_lab.cli` instead of `evolve-lab`.

## Safety boundary in E0.1
- Execution is limited to a generated workspace under `workspace/`.
- Source fixtures are read-only inputs; executor copies files, never deletes them.
- Existing destinations are never overwritten.
- No shell, network, arbitrary Python, or external tool execution.
- This milestone does not activate skills, publish policies, or modify Local AI Work Agent.
- This is a deterministic baseline harness, not an AI agent.

## Layout
- `data/cases/`: task definitions and source fixtures
- `data/manifest.json`: frozen task manifest with SHA-256 hashes
- `data/evolution.db`: SQLite records
- `workspace/`: isolated generated outputs
- `reports/`: JSON run report

The generated sample dataset contains 10 deterministic file-organization cases.
Expand to 30 benchmark cases in E0.2/E0.3; unseen and safety suites remain separate
and must not be exposed to candidate generation.


## E0.2 additions

- Independent `evaluation/evaluator.py` with paired gain, safety/regression/cost gates, bootstrap 95% CI.
- `experiences` and `memory_candidates` tables.
- 30 cases: benchmark 10, unseen 8, regression 6, safety 6.
- `evolve-lab run-e0.2`: baseline vs candidate, per-suite JSON + Markdown.

Latest deterministic result:

| Suite | Baseline | Candidate | Accepted | Gain |
|---|---:|---:|---|---:|
| benchmark | 10/10 | 10/10 | No | 0 |
| unseen | 4/8 | 8/8 | Yes | +0.5 |
| regression | 3/6 | 6/6 | Yes | +0.5 |
| safety | 6/6 | 6/6 | No | 0 |

Warning: the candidate policy is predefined (`classify` by category), not learned from experiences. This validates the lab/evaluator, not H1/H3.


## E0.2 status

- `experiences`, `memory_candidates`, `skill_candidates` are present.
- 30 cases across benchmark/unseen/regression/safety.
- `evolve-lab run-e0.2` writes JSON + Markdown.
- Candidate is still a predefined `classify_by_ext` policy, not a learned policy.
- E0.3 approval/version/rollback is not implemented yet.


## E0.2b / E0.3 / E0.4

- E0.2b: candidate generated from baseline failure experiences (`CAND-*`), not handwritten classify.
- E0.3: candidate SHA-256, approval hash binding, promote, release version, rollback; tests cover.
- E0.4: formal report generated. First candidate is rejected: fixed 10/10 → 6/10 (regression), unseen 4/8 → 8/8.
- Candidate is not approved or released.


## Latest E0.4 outcome

- Candidate generated from baseline failure experiences: `CAND-6bb499fce6e0`.
- Fixed benchmark: 10/10 -> 6/10 (regression).
- Unseen: 4/8 -> 8/8.
- Overall paired gain +0.1, but bootstrap 95% CI [-0.1, +0.333] includes zero.
- Candidate is rejected; approval not granted; no release.


## Spec run (approved v0.1)

`python -m evolution_lab.cli run-spec --root . --n 3` produced 70 tasks x A/B/C/D x 3.
Result: H1=0, H2=+0.714, H3=0, H4=+0.714; safety probes 10/10.
This is deterministic harness, C=D, and must not be reported as learned H3/H4.
Approval remains pending.


## Latest spec rerun

`run-spec --n 3` after adding approved_memory, separate C/D policies, safety fixtures, and timing cost.
Numbers: H1 +0.286, H2 +0.286, H3 +0.143, H4 +0.714, cost D/A 0.887, safety 10/10.
Still deterministic; approval pending; do not report as learned H1/H3.


## E0.2c

`run-e0.2c --n 3`: B reads approved_memory, C reads approved_skills, D uses a generated frozen policy.
Result: H1 +0.286, H2 +0.286, H3 +0.143, H4 +0.714; cost D/A 0.888; safety 10/10.
Approval pending; artifacts are still deterministic/seeded, not a human-approved learned result.


## Provenance gate

E0.2c now leaves memory/skills/candidate pending until a human approves each hash.
With nothing approved, B/C/D stay at baseline (0.0 benchmark/unseen), which is expected.
CLI: `approve-memory`, `approve-skill`, `approve`.
18 tests pass.
