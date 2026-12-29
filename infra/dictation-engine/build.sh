#!/usr/bin/env bash
# Build the local speech engine from the archived sources of tinyasr, in a container without
# network. The archive is ours (kept with the project, never fetched at build time):
#   git -C <clone of https://github.com/dkaraush/tinyasr> archive --format=tar \
#     --prefix=tinyasr-c2e03f26/ c2e03f26442ab2e4b9e14c3919a85eede2f86d84 > tinyasr-c2e03f26.tar
# Usage: build.sh SOURCES.tar OUT_DIR
# OUT_DIR then holds bin/, models/ and the third-party licence: what install.sh takes.
# After a change here or in src/, write the new sums:
#   (cd OUT_DIR && find bin models licences -type f | LC_ALL=C sort | xargs sha256sum) > release.sha256
set -Eeuo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sources="$(realpath "${1:?archive of the tinyasr sources}")"
out="$(realpath -m "${2:?output directory}")"
sum=1197003035d0887e93de9977516f7ea33ecc6b7f3165bfa0e919c9ad9451d494
image="${DICTATION_ENGINE_RUST_IMAGE:-rust@sha256:caa025454039d15b7ee1b7b546feda744fd691614fb9a9299c92b33459e0d7de}"
echo "$sum  $sources" | sha256sum -c --quiet -
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/crate/vendor" "$out/bin" "$out/models" "$out/licences"
cp -r "$here/Cargo.toml" "$here/Cargo.lock" "$here/src" "$work/crate/"
tar xf "$sources" -C "$work" --exclude='*.wasm' --exclude='benchmark.*' --exclude='*/models/*'
mv "$work/tinyasr-c2e03f26" "$work/crate/vendor/tinyasr"
docker run --rm --network none -v "$work/crate:/w" -w /w "$image" \
  env RUSTFLAGS="-C target-feature=+crt-static" \
  cargo build --release --offline --locked --target x86_64-unknown-linux-gnu
# Static: the service runs it with its release directory as its only file system.
install -m 755 "$work/crate/target/x86_64-unknown-linux-gnu/release/atlas-dictation-engine" "$out/bin/"
install -m 644 "$work/crate/vendor/tinyasr/LICENSE" "$out/licences/tinyasr-LICENSE"
# The models are unpacked straight from the archive (1.5 GB); tinypar only breaks paragraphs.
export OUT="$out/models"
# shellcheck disable=SC2016 # expanded by the command tar starts for each file
tar xf "$sources" --wildcards --exclude='*.tpar.gz' '*/models/*.gz' \
  --to-command='name="$(basename "${TAR_FILENAME%.gz}")"; gunzip > "$OUT/$name" && chmod 644 "$OUT/$name"'
(cd "$out" && sha256sum -c --quiet "$here/release.sha256") && echo "built and verified: $out"
