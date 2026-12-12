#!/usr/bin/env bash
# Build the release artifact: frontend -> wheel (UI inside) -> checksum + locks -> install check.
# Output: dist/jma-<version>-py3-none-any.whl, dist/SHA256SUMS, dist/uv.lock, dist/pnpm-lock.yaml,
#         docs/release/install-check.json
set -euo pipefail
cd "$(dirname "$0")/.."
(cd frontend && pnpm install --frozen-lockfile && pnpm build)
mkdir -p dist docs/release
rm -f dist/*.whl dist/SHA256SUMS
uv build --wheel --out-dir dist
cp uv.lock dist/uv.lock
cp frontend/pnpm-lock.yaml dist/pnpm-lock.yaml
(cd dist && shasum -a 256 *.whl uv.lock pnpm-lock.yaml > SHA256SUMS && shasum -a 256 -c SHA256SUMS)
uv run python scripts/install_check.py dist/*.whl | tee docs/release/install-check.json
echo "release: OK"
