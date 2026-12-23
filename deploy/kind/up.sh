#!/usr/bin/env bash
# Creates a kind cluster with the platform on it. Needs docker, kind, kubectl, helm and the built image.
# USER_API_KEY and ADMIN_API_KEY must be set; the proof script uses the same two.
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${USER_API_KEY:?}" "${ADMIN_API_KEY:?}"
image=model-canary-platform:local

kind create cluster --name canary --config deploy/kind/cluster.yaml --wait 120s
kind load docker-image "$image" --name canary

kubectl create namespace canary
# Kubernetes itself now refuses any pod that breaks the strictest built-in security profile.
kubectl label namespace canary pod-security.kubernetes.io/enforce=restricted

password="$(openssl rand -hex 16)"
kubectl -n canary create secret generic canary-secrets \
  --from-literal=USER_API_KEY="$USER_API_KEY" \
  --from-literal=ADMIN_API_KEY="$ADMIN_API_KEY" \
  --from-literal=POSTGRES_PASSWORD="$password" \
  --from-literal=DATABASE_URL="postgresql+asyncpg://canary:$password@canary-postgres:5432/canary"

helm install canary deploy/helm -n canary -f deploy/kind/values.yaml --set image.tag=local --wait --timeout 4m
kubectl -n canary get pods,hpa,pdb,networkpolicy
