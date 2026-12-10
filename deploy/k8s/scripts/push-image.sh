#!/usr/bin/env bash
# Build the server image and push it to the node's local registry.
#
# The tag is the commit, so a pushed tag never changes meaning and the
# Deployment's IfNotPresent pull cannot keep running an older build under
# the same name. A dirty tree is refused for the same reason.
#
# Usage:  deploy/k8s/scripts/push-image.sh
# Env:    ARXMCP_REGISTRY  registry host:port (default localhost:5000)
set -euo pipefail

REGISTRY="${ARXMCP_REGISTRY:-localhost:5000}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
DOCKERFILE="$REPO_ROOT/deploy/Dockerfile.server"

if [ -n "$(git -C "$REPO_ROOT" status --porcelain)" ]; then
  echo "ERROR: the working tree has uncommitted changes; commit them first." >&2
  exit 1
fi
TAG="git-$(git -C "$REPO_ROOT" rev-parse --short=12 HEAD)"
IMAGE="$REGISTRY/arxmcp-server:$TAG"

if ! curl -fsS -o /dev/null "http://$REGISTRY/v2/"; then
  echo "ERROR: no registry answering at http://$REGISTRY/v2/" >&2
  exit 1
fi

docker build -f "$DOCKERFILE" -t "$IMAGE" "$REPO_ROOT"
docker push "$IMAGE"

echo
echo "Pushed $IMAGE. Pin it in the overlay that deploys deploy/k8s:"
echo "  kustomize edit set image localhost:5000/arxmcp-server=$IMAGE"
