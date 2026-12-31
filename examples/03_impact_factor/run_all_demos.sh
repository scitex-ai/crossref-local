#!/usr/bin/env bash
# Run the synthetic comparison and the calculation against the configured store.
set -euo pipefail

demo_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
output_dir="${1:-$demo_dir/synthetic_out}"

python3 "$demo_dir/01_synthetic_impact_factors.py" "$output_dir/impact_factors.json"
python3 "$demo_dir/02_plot_synthetic_impact_factors.py" \
    "$output_dir/impact_factors.json" "$output_dir/impact_factors.png"
python3 "$demo_dir/../compose_readme.py" \
    "$output_dir/impact_factors.png" "$output_dir/demo.png"

python3 "$demo_dir/00_calculate_impact_factor.py" --journal "Nature" --year 2023
