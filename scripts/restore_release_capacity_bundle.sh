#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 6 ]]; then
  echo "usage: $0 RELEASE_TAG ASSET SHA256 MANIFEST_RELATIVE DOWNLOAD_DIR OUTPUT_ROOT" >&2
  exit 2
fi

release_tag=$1
asset=$2
expected_sha256=$3
manifest_relative=$4
download_dir=$5
output_root=$6

if [[ -z "${GH_TOKEN:-}" || -z "${GITHUB_REPOSITORY:-}" || -z "${GITHUB_ENV:-}" ]]; then
  echo "GH_TOKEN, GITHUB_REPOSITORY, and GITHUB_ENV are required" >&2
  exit 2
fi
if [[ -z "$release_tag" || -z "$asset" || -z "$expected_sha256" || -z "$manifest_relative" ]]; then
  echo "release tag, asset, SHA-256, and manifest path are required" >&2
  exit 2
fi
if [[ "$asset" == */* || "$asset" == *'*'* || "$asset" == *'?'* || "$asset" == *'['* ]]; then
  echo "asset must be an exact basename without glob syntax" >&2
  exit 2
fi
if [[ "$manifest_relative" == /* || "$manifest_relative" == *'..'* ]]; then
  echo "manifest path must be relative and may not contain '..'" >&2
  exit 2
fi

mkdir -p "$download_dir"
gh release download "$release_tag" \
  --repo "$GITHUB_REPOSITORY" \
  --pattern "$asset" \
  --dir "$download_dir"

archive="$download_dir/$asset"
report="$download_dir/bundle-restore.json"
python scripts/restore_capacity_bundle.py \
  --archive "$archive" \
  --expected-sha256 "$expected_sha256" \
  --output-root "$output_root" \
  --report "$report"

manifest="$output_root/$manifest_relative"
if [[ ! -f "$manifest" ]]; then
  echo "verified bundle does not contain manifest: $manifest_relative" >&2
  exit 1
fi

printf 'DEPLOYSTEGA_MANIFEST=%s\n' "$manifest" >> "$GITHUB_ENV"
printf 'DEPLOYSTEGA_BUNDLE_REPORT=%s\n' "$report" >> "$GITHUB_ENV"
