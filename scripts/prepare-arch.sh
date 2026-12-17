#!/usr/bin/env bash
# Create portable, offline makepkg inputs for exactly one clean, committed tree.
set -euo pipefail
if [[ $# -ne 1 ]]; then
    printf 'Usage: bash scripts/prepare-arch.sh NEW_OUTPUT_DIRECTORY\n' >&2
    exit 2
fi
repo=$(git rev-parse --show-toplevel)
out=$(realpath -m -- "$1")
if [[ -e "$out" || "$out" == "$repo" || "$out" == "$repo/"* ]]; then
    echo 'Choose a new directory outside the source checkout.' >&2
    exit 2
fi
cd "$repo"
if [[ -n $(git status --porcelain=v1 --untracked-files=all) ]]; then
    echo 'Commit or isolate local changes before preparing a candidate.' >&2
    exit 1
fi
sha=$(git rev-parse --verify HEAD)
count=$(git rev-list --count "$sha")
semver=$(sed -n 's/^version = "\([0-9.]*\)"/\1/p' Cargo.toml)
[[ "$semver" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
revision="$semver.r$count.g${sha:0:12}"
epoch=$(git show -s --format=%ct "$sha")
mkdir -p -- "$out"
git archive --format=tar --prefix=sky-insight/ --output="$out/sky-insight-source.tar" "$sha" -- \
    Cargo.toml Cargo.lock README.md src ui tests packaging/arch \
    docs/DEPENDENCIES.md docs/METRICS.md docs/SESSION.md
cargo vendor --frozen --versioned-dirs "$out/vendor" > "$out/vendor-config.txt"
tar -C "$out" --sort=name --mtime="@$epoch" --numeric-owner --owner=0 --group=0 \
    --mode='u+rwX,go+rX,go-w' -cf "$out/sky-insight-vendor.tar" vendor
srcsha=$(sha256sum "$out/sky-insight-source.tar" | cut -d' ' -f1)
vendsha=$(sha256sum "$out/sky-insight-vendor.tar" | cut -d' ' -f1)
sed -e "s/^pkgver=.*/pkgver=$revision/" -e "s/SOURCE_SHA256/$srcsha/" \
    -e "s/VENDOR_SHA256/$vendsha/" packaging/arch/PKGBUILD > "$out/PKGBUILD"
cd "$out"
printf 'commit=%s\npkgver=%s\nsource_date_epoch=%s\n' "$sha" "$revision" "$epoch" > candidate.txt
sha256sum PKGBUILD sky-insight-{source,vendor}.tar > SHA256SUMS
sha256sum -c SHA256SUMS
printf 'Prepare a clean Arch guest with base-devel, Rust and the runtime dependencies.\n'
printf 'In the output directory, run makepkg as an unprivileged user.\n'
