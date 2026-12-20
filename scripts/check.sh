#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
cargo fmt --all --check
cargo clippy --workspace --all-targets --all-features --locked -- -D warnings
cargo test --workspace --locked
cargo test --workspace --no-default-features --locked
cargo build --release --locked
export SKY_INSIGHT_ENGINE="${CARGO_TARGET_DIR:-target}/release/sky-insight-engine"
python3 -B -m unittest discover -s tests -v
python3 -B tests/check_stream.py
if command -v ruff >/dev/null; then
    ruff check --no-cache ui tests
else
    printf 'Not run: Ruff is unavailable.\n'
fi
bash -n packaging/arch/PKGBUILD
bash -n scripts/prepare-arch.sh
if command -v desktop-file-validate >/dev/null; then
    desktop-file-validate packaging/arch/*.desktop
fi
if [[ -n "${SKY_INSIGHT_TEST_DISPLAY:-}" ]]; then
    python3 -B tests/gtk_chinese.py
    python3 -B tests/gtk_history_events.py
    python3 -B tests/gtk_archive_navigation.py
    python3 -B tests/gtk_workers.py
    python3 -B tests/gtk_smoke.py
else
    printf 'Not run: GUI test requires an isolated SKY_INSIGHT_TEST_DISPLAY.\n'
fi
git diff --check
