#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="${RENDER_BUILD_BIN_DIR:-${ROOT_DIR}/.bin}"
TUNNEL_CLIENT_VERSION="0.0.22"
TUNNEL_CLIENT_URL="https://persistent.oaistatic.com/tunnel-client/v${TUNNEL_CLIENT_VERSION}/tunnel-client-v${TUNNEL_CLIENT_VERSION}-linux-amd64.zip"
TUNNEL_CLIENT_SHA256="6705617905a007c3985e97833d809d451777ad6288d64d5fcbc08295db644f60"

if [[ "${RENDER_BUILD_SKIP_PIP:-0}" != "1" ]]; then
  pip install -r "${ROOT_DIR}/requirements.txt"
fi

if [[ "$(uname -s)" == "Linux" && "$(uname -m)" == "x86_64" ]]; then
  mkdir -p "${BIN_DIR}"
  python3 - "${TUNNEL_CLIENT_URL}" "${TUNNEL_CLIENT_SHA256}" "${BIN_DIR}" <<'PY'
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import urllib.request
import zipfile

url, expected_sha256, bin_dir_raw = sys.argv[1:4]
bin_dir = Path(bin_dir_raw)

with tempfile.TemporaryDirectory() as tmp:
    archive_path = Path(tmp) / "tunnel-client.zip"
    req = urllib.request.Request(url, headers={"User-Agent": "curl/8.5.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        archive_path.write_bytes(resp.read())
    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    if digest != expected_sha256:
        raise SystemExit(
            f"tunnel-client SHA256 mismatch: expected {expected_sha256}, got {digest}"
        )
    with zipfile.ZipFile(archive_path) as zf:
        for member in ("tunnel-client",):
            if member not in zf.namelist():
                raise SystemExit(f"Missing {member} in tunnel-client archive.")
            out_path = bin_dir / member
            out_path.write_bytes(zf.read(member))
            os.chmod(out_path, 0o755)
print(f"Verified and installed tunnel-client v0.0.22 into {bin_dir}")
PY
fi
