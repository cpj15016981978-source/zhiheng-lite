#!/usr/bin/env bash
set -euo pipefail

case "$(uname -s)" in
    Linux) ;;
    *) echo "R4 Linux regression requires Linux" >&2; exit 2 ;;
esac
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
data=$(mktemp -d "${TMPDIR:-/tmp}/r4-linux-regression.XXXXXXXX")
trap 'rm -rf -- "$data"' EXIT
export PAI_DATA_DIR="$data" PYTHONDONTWRITEBYTECODE=1
cd -- "$root"
python3 -m unittest discover -s tests -p 'test_r4_*.py' -q
python3 -m unittest discover -s tests -p 'test_job_*.py' -q
