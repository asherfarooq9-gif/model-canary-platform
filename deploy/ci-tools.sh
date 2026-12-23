#!/usr/bin/env bash
# Installs pinned tools on a CI machine: ci-tools.sh kind helm terraform tflint
# Every download is checked against a checksum before it is used.
set -euo pipefail

bin="$HOME/.local/bin"
work="$(mktemp -d)"
mkdir -p "$bin"

fetch() { # url sha256 file
  curl -fsSL --retry 3 -o "$work/$3" "$1"
  echo "$2  $work/$3" | sha256sum --check --quiet
}

for tool in "$@"; do
  case "$tool" in
    kind)
      fetch https://github.com/kubernetes-sigs/kind/releases/download/v0.33.0/kind-linux-amd64 \
        aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d kind
      install "$work/kind" "$bin/kind" ;;
    helm)
      fetch https://get.helm.sh/helm-v4.3.3-linux-amd64.tar.gz \
        6cdf79e68da335e67f615c89c9ff090ff4733dbfef5ee8fd5f93ffbdd7460656 helm.tar.gz
      tar -xzf "$work/helm.tar.gz" -C "$work"
      install "$work/linux-amd64/helm" "$bin/helm" ;;
    terraform)
      fetch https://releases.hashicorp.com/terraform/1.17.3/terraform_1.17.3_linux_amd64.zip \
        c020da3e2b9e6ab1484119034bfe4233aa2b1669fc10e2455edded020ccd0510 terraform.zip
      unzip -qo "$work/terraform.zip" terraform -d "$bin" ;;
    tflint)
      fetch https://github.com/terraform-linters/tflint/releases/download/v0.66.0/tflint_linux_amd64.zip \
        22be11cadc25cd02401e94c0ccc91aa63467debb8485c2a755d98f4c0a9d1e2e tflint.zip
      unzip -qo "$work/tflint.zip" tflint -d "$bin" ;;
    *) echo "unknown tool: $tool" >&2; exit 2 ;;
  esac
done
rm -rf "$work"
if [ -n "${GITHUB_PATH:-}" ]; then echo "$bin" >> "$GITHUB_PATH"; fi
