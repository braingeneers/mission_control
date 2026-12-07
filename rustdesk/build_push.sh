#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")"
tag=${1:?Provide the immutable RustDesk state image tag}
docker buildx build --platform linux/amd64 \
    --tag "braingeneers/rustdesk-server:${tag}" --push .
