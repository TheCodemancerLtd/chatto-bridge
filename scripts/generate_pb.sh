#!/usr/bin/env bash
# Fetch Chatto's core-event proto sources and generate Python bindings.
#
# Chatto publishes `chatto.core.evt.v1.Event` messages onto the NATS `evt.>`
# (durable) and `live.evt.>` (republish) subjects. The bridge needs the
# core/evt/v1 tree to decode room events; the api/v1 / realtime/v1 trees are
# already available in `chattolib._pb`.
#
# NOTE: the envelope moved from `chatto.core.v1` to `chatto.core.evt.v1`
# during Chatto's 0.5.0 event-sourcing cutover (ADR-034). The old
# `proto/chatto/core/v1` path no longer exists upstream.
#
# Requires `protoc`, `curl`, and `jq` on PATH. Idempotent — safe to re-run:
# the vendored proto tree and generated bindings are wiped and rebuilt.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROTO_DIR="${REPO_ROOT}/proto"
OUT_DIR="${REPO_ROOT}/chatto_bridge/_pb"
# Pin to a released Chatto tag by default; `main` can break the wire contract
# mid-flight. Override with CHATTO_REF=<tag> when tracking a new release.
CHATTO_REF="${CHATTO_REF:-v0.6.1}"
BASE_URL="https://raw.githubusercontent.com/chattocorp/chatto/${CHATTO_REF}"

# Fetch the directory listing from GitHub to get all .proto files in core/evt/v1.
# This avoids maintaining a fragile manual file list.
CORE_V1_PATH="proto/chatto/core/evt/v1"
echo "Fetching .proto files from chattocorp/chatto@${CHATTO_REF}:${CORE_V1_PATH}"

FILES_JSON=$(curl -fsSL "https://api.github.com/repos/chattocorp/chatto/contents/${CORE_V1_PATH}?ref=${CHATTO_REF}")
FILE_PATHS=$(echo "${FILES_JSON}" | jq -r '.[] | select(.type == "file") | .path')

if [ -z "${FILE_PATHS}" ]; then
    echo "ERROR: No .proto files found in ${CORE_V1_PATH}. Chatto repo structure may have changed." >&2
    exit 1
fi

rm -rf "${PROTO_DIR}"
mkdir -p "${PROTO_DIR}"
while IFS= read -r path; do
    # Strip the leading "proto/" so files land under ${PROTO_DIR}/chatto/...
    # and protoc's --proto_path=${PROTO_DIR} resolves imports correctly.
    rel_path="${path#proto/}"
    dest="${PROTO_DIR}/${rel_path}"
    mkdir -p "$(dirname "${dest}")"
    curl -fsSL "${BASE_URL}/${path}" -o "${dest}"
    echo "  ${dest}"
done <<< "${FILE_PATHS}"

# Third-party dependency: Buf validation annotations, only if any fetched
# proto imports them.
if grep -rq '"buf/validate/validate.proto"' "${PROTO_DIR}" \
    && [ ! -f "${PROTO_DIR}/buf/validate/validate.proto" ]; then
    echo "Fetching buf/validate/validate.proto"
    mkdir -p "${PROTO_DIR}/buf/validate"
    curl -fsSL \
        "https://raw.githubusercontent.com/bufbuild/protovalidate/main/proto/protovalidate/buf/validate/validate.proto" \
        -o "${PROTO_DIR}/buf/validate/validate.proto"
fi

echo "Generating Python bindings into ${OUT_DIR}"
rm -rf "${OUT_DIR}"
mkdir -p "${OUT_DIR}"

# Well-known types (google/protobuf/*.proto) live next to the system protoc.
EXTRA_PROTO_PATHS=()
if [ -d /usr/include/google/protobuf ]; then
    EXTRA_PROTO_PATHS+=(--proto_path=/usr/include)
fi

mapfile -t PROTO_FILES < <(find "${PROTO_DIR}" -name '*.proto')
protoc \
    --proto_path="${PROTO_DIR}" \
    "${EXTRA_PROTO_PATHS[@]}" \
    --python_out="${OUT_DIR}" \
    "${PROTO_FILES[@]}"

# Ensure every generated directory is an importable package.
find "${OUT_DIR}" -type d -exec touch {}/__init__.py \;

echo "Done."
