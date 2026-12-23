#!/bin/sh
# Render every node's machine config with throwaway secrets and let Talos
# check it. Offline.
set -e
cd "$(dirname "$0")/.."
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
talhelper validate talconfig
talhelper gensecret > "$out/talsecret.yaml"
talhelper genconfig --offline-mode --no-gitignore --secret-file "$out/talsecret.yaml" --out-dir "$out/config" > /dev/null
for config in "$out"/config/*.yaml; do
  talosctl validate --strict --mode cloud --config "$config"
done
