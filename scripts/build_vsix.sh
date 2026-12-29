#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
canvas="$root/packages/canvas-ui"
extension="$root/vscode-ext"
assets="$extension/media/canvas-ui"
version="$(node -p 'require(process.argv[1]).version' "$extension/package.json")"
name="$(node -p 'require(process.argv[1]).name' "$extension/package.json")"
vsix="out/${name}-${version}.vsix"

export NPM_CONFIG_CACHE="${NPM_CONFIG_CACHE:-/tmp/npm-cache-chip-composer}"
mkdir -p "$NPM_CONFIG_CACHE"

cd "$canvas"
if [[ ! -x node_modules/.bin/vite ]]; then
  npm ci
fi
npm run build
for file in dist/assets/index.js dist/assets/index.css; do
  if [[ ! -s "$file" ]]; then
    echo "Missing canvas asset: $file" >&2
    exit 1
  fi
done

rm -rf -- "$assets"
mkdir -p "$assets"
cp -R dist/. "$assets/"

cd "$extension"
if [[ ! -x node_modules/.bin/tsc ]]; then
  npm ci
fi
npm run compile
python3 "$root/scripts/package_backend.py"
node -e 'if (Object.keys(require("./package.json").dependencies ?? {}).length) {
  throw new Error("Bundle the extension runtime dependencies before packaging with --no-dependencies.");
}'
mkdir -p "$(dirname "$vsix")"
npx --yes @vscode/vsce package --out "$vsix" --no-dependencies </dev/null
python3 - "$vsix" "$canvas/dist" "$version" <<'PYTHON'
import sys
from pathlib import Path
from zipfile import ZipFile

archive_path, dist, version = sys.argv[1:]
dist = Path(dist)
prefix = "extension/media/canvas-ui/"
backend = "extension/resources/backend/"

with ZipFile(archive_path) as archive:
    names = set(archive.namelist())
    expected_backend = {f"{backend}rtl_studio-{version}-py3-none-any.whl", f"{backend}requirements.txt"}
    if not expected_backend <= names:
        sys.exit("The VSIX is missing its bundled backend wheel or requirements.txt.")

    assets = {prefix + path.relative_to(dist).as_posix(): path for path in dist.rglob("*") if path.is_file()}
    if not any(name.startswith(prefix + "assets/chunks/") and name.endswith(".js") for name in assets):
        sys.exit("The canvas build has no runtime chunks.")
    actual = {name for name in names if name.startswith(prefix) and not name.endswith("/")}
    if actual != set(assets):
        sys.exit(f"VSIX canvas asset mismatch. Missing: {sorted(set(assets) - actual)}. Extra: {sorted(actual - set(assets))}.")
    for name, path in assets.items():
        if archive.read(name) != path.read_bytes():
            sys.exit(f"VSIX canvas asset contents differ: {name}")
    print(f"Verified {len(assets)} canvas assets and the v{version} backend wheel in {archive_path}")
PYTHON
