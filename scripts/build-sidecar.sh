#!/usr/bin/env bash
# Build udl as a PyInstaller onefile binary named for Tauri externalBin.
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
core="$root/core"
outdir="$root/app/src-tauri/binaries"
tmpdir="$root/.temp/pyinstaller"

mkdir -p "$outdir" "$tmpdir"

target="${1:-}"
if [[ -z "$target" ]]; then
  case "$(uname -s)-$(uname -m)" in
    Darwin-arm64) target="aarch64-apple-darwin" ;;
    Darwin-x86_64) target="x86_64-apple-darwin" ;;
    Linux-x86_64) target="x86_64-unknown-linux-gnu" ;;
    Linux-aarch64) target="aarch64-unknown-linux-gnu" ;;
    MINGW*|MSYS*|CYGWIN*) target="x86_64-pc-windows-msvc" ;;
    *)
      echo "Unknown host; pass target triple explicitly" >&2
      exit 1
      ;;
  esac
fi

export PATH="${HOME}/.local/bin:${PATH}"
cd "$core"
# include optional MCP SDK so packaged `udl mcp` works for AI clients
uv sync --extra dev --extra mcp
uv run pyinstaller \
  --noconfirm \
  --clean \
  --distpath "$tmpdir/dist" \
  --workpath "$tmpdir/build" \
  "$root/packaging/udl.spec"

if [[ "$target" == *windows* ]]; then
  src="$tmpdir/dist/udl.exe"
  dest="$outdir/udl-${target}.exe"
else
  src="$tmpdir/dist/udl"
  dest="$outdir/udl-${target}"
fi

# ask the packaged file itself, away from the user's real data and keychain. It
# unpacks into the temporary folder, whose path holds the user name on Windows
echo "Checking the bundled parts of $src"
check_root="$(mktemp -d)"
trap 'rm -rf "$check_root"' EXIT
check_name="中文 使用者"
check_home="$check_root/$check_name"
mkdir "$check_home"
if command -v cygpath >/dev/null; then # Git Bash: hand udl.exe a Windows path
  check_home="$(cygpath -w "$check_home")"
fi
check_status=0
check_output="$(
  unset SSL_CERT_FILE CURL_CA_BUNDLE REQUESTS_CA_BUNDLE
  HOME="$check_home" \
    TMPDIR="$check_home" TEMP="$check_home" TMP="$check_home" \
    UDL_DATA_DIR="$check_home/data" \
    UDL_DB="$check_home/udl.sqlite3" \
    UDL_CONFIG="$check_home/config.json" \
    PYTHON_KEYRING_BACKEND=keyring.backends.null.Keyring \
    "$src" check-bundle 2>&1
)" || check_status=$?
echo "$check_output"
if [[ $check_status -ne 0 ]]; then
  echo "ERROR: the packaged udl is missing parts (see FAILED above); not using this build" >&2
  exit 1
fi
if ! grep "certificate file" <<<"$check_output" | grep -qF "$check_name"; then
  echo "ERROR: udl did not unpack into '$check_home', so the check proves too little" >&2
  exit 1
fi

cp -f "$src" "$dest"
chmod +x "$dest" || true
echo "Sidecar ready: $dest"
ls -la "$outdir"
