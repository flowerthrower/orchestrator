#!/usr/bin/env bash
# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

# Fetch the provider sources named in sources.lock and build the study environment.
# The site bundle's install.sh has checked out this repository and passes its directory.
#   install.sh STUDY_DIR sources   where GitHub is reachable (login node)
#   install.sh STUDY_DIR build     inside a CPU allocation with internet access
# Each step appends its duration to logs/install.tsv.
set -euo pipefail
study=$(cd "${1:?Pass the site directory}" && pwd -P)
step=${2:-}
cd "$study"
# shellcheck source=/dev/null
source "$study/site.env"
# shellcheck source=slurm-stage.sh
source "$study/orchestrator/demos/qc-afqmc/study/slurm-stage.sh"
export PATH="$HOME/.local/bin:$PATH"
mkdir -p "$study/logs" "$study/providers"
marks="$study/logs/install.tsv"
branch=study/beast-afqmc
# Build the MQT Core revision from sources.lock against this compiler SDK.
mlir_version=23.1.8
mlir_url=https://github.com/munich-quantum-software/portable-mlir-toolchain/releases/download/2026.12.21/llvm-mlir_llvmorg-23.1.8_x86_64-unknown-linux-gnu_noassert.tar.zst
mlir_sha256=7b46ca4ba874b1543511564d8cc6922243be81867d09734c9a8990acc6d647a8

# Run one step in a subshell that stops at its first failing command. Bash ignores
# "set -e" inside a function that is called on the left of "||", so no step is called that way.
timed() {
    local label=$1 start status
    shift
    start=$(date -u +%s%N)
    echo "== $label" >&2
    set +e
    (set -e; "$@")
    status=$?
    set -e
    printf '%s\t%s\t%s\t%s\t%s\n' "$label" "$start" "$(date -u +%s%N)" "$status" "$(hostname)" >> "$marks"
    return "$status"
}

need_uv() {
    local have
    have=$(uv --version | awk '{print $2}')
    if [[ $(printf '%s\n' 0.13.5 "$have" | sort -V | head -n 1) != 0.13.5 ]]; then
        echo "uv $have is older than 0.13.5, which the dependency lock needs: run 'uv self update'." >&2
        return 1
    fi
}

# Check out one provider at its locked commit, on a local branch so that uv can fetch it by name.
provider() {
    local package=$1 commit=$2 url=$3 directory origin sdk=0
    directory=$(study_provider_dir "$package")
    if [[ $package == aws-sdk-cpp ]]; then sdk=1; fi
    if [[ ! -e $directory ]]; then
        if ((sdk)); then
            # The build reads this tree directly. It needs four directories of one commit, not the history.
            git clone --no-checkout --depth 1 --filter=blob:none --sparse "$url" "$directory"
        else
            # uv fetches these commits over file:// during the build and needs complete Git objects.
            git clone --no-checkout "$url" "$directory"
        fi
    else
        origin=$(git -C "$directory" config --get remote.origin.url)
        # Reuse the study fork's checkout without rewriting its remote. Fetch only from the lock.
        if [[ $package == amazon-braket-qdmi && $origin == https://github.com/flowerthrower/amazon-braket-qdmi-device.git ]]; then
            origin=$url
        fi
        if [[ -L $directory || $origin != "$url" ]] ||
           [[ -n $(git -C "$directory" status --porcelain --untracked-files=no --ignore-submodules=all) ]]; then
            echo "$directory is not a clean checkout of $url. Move it away and run this step again." >&2
            return 1
        fi
    fi
    if ! git -C "$directory" cat-file -e "$commit^{commit}" 2> /dev/null; then
        if ((sdk)); then
            git -C "$directory" fetch --depth 1 --filter=blob:none origin "$commit"
        else
            git -C "$directory" fetch "$url" "$commit"
        fi
    fi
    if ((sdk)); then
        git -C "$directory" sparse-checkout set cmake crt toolchains src/aws-cpp-sdk-core \
            generated/src/aws-cpp-sdk-braket generated/src/aws-cpp-sdk-s3 generated/src/aws-cpp-sdk-sts
    fi
    git -C "$directory" checkout --quiet -B "$branch" "$commit"
    if ((sdk)); then git -C "$directory" submodule update --init --recursive --depth=1; fi
    [[ $(git -C "$directory" rev-parse HEAD) == "$commit" ]]
}

sources() {
    local package commit url
    need_uv
    # Descriptor 3 keeps the list away from any command that reads standard input.
    while read -r package _ commit url <&3; do
        if [[ -z $package || $package == \#* ]]; then continue; fi
        timed "sources $package" provider "$package" "$commit" "$url"
    done 3< "$study_code/sources.lock"
    timed 'sources pinned' study_source_lock > /dev/null
    echo "Sources are in place. Build next, inside a CPU allocation: bash -l ./install.sh build" >&2
}

mlir_root="$HOME/.local/opt/llvm-mlir"
compiler_sdk() {
    local root=$mlir_root sdk
    sdk="$root/$mlir_version"
    mkdir -p "$root"
    (
        flock -x 9
        if [[ ! -e $sdk ]]; then
            tmp=$(mktemp -d "$root/.$mlir_version.XXXXXXXX")
            trap 'rm -rf -- "$tmp"' EXIT
            curl -fsSL --retry 3 "$mlir_url" -o "$tmp/sdk.tar.zst"
            (cd "$tmp" && echo "$mlir_sha256  sdk.tar.zst" | sha256sum --check)
            mkdir "$tmp/sdk"
            # The archive uses a 2 GiB window; plain zstd refuses anything above 128 MiB.
            zstd -dc --long=31 "$tmp/sdk.tar.zst" | tar -xf - -C "$tmp/sdk"
            mv "$tmp/sdk" "$sdk"
        fi
    ) 9> "$root/$mlir_version.lock"
    [[ -d $sdk/lib/cmake/mlir ]]
}

installed() {
    # The runner refuses any other provider build, so find a mismatch now.
    (cd "$study_code" && "$study/orchestrator/.venv/bin/python" - << 'PY'
from programs import PROVIDERS, SOURCES, check_build

for name in ("mqt-core", *PROVIDERS.values()):
    check_build(name)
    version, revision = SOURCES[name]
    print(f"{name} {version} at {revision}")
PY
    )
}

build() {
    local core iqm braket sdk sdk_revision ssl_prefix curl_prefix
    : "${SLURM_CPUS_PER_TASK:?Run the build in an allocation: srun -p $STUDY_PARTITION -N1 -n1 -c8 --mem=16G -t 02:00:00 bash -l ./install.sh build}"
    need_uv
    timed 'build sources pinned' study_source_lock > /dev/null
    if [[ -n ${STUDY_MODULE_INIT:-} ]]; then
        # shellcheck disable=SC2086  # a space-separated list of module names
        study_modules $STUDY_MODULES_BUILD
        ssl_prefix=$(pkg-config --variable=prefix openssl)
        curl_prefix=$(pkg-config --variable=prefix libcurl)
        export CMAKE_PREFIX_PATH="$ssl_prefix:$curl_prefix${CMAKE_PREFIX_PATH:+:$CMAKE_PREFIX_PATH}"
    fi
    export CMAKE_BUILD_PARALLEL_LEVEL="$SLURM_CPUS_PER_TASK"
    if [[ -z ${MLIR_DIR:-} && -z ${LLVM_DIR:-} ]]; then
        timed 'build compiler sdk' compiler_sdk
        export LLVM_DIR="$mlir_root/$mlir_version/lib/cmake/llvm" MLIR_DIR="$mlir_root/$mlir_version/lib/cmake/mlir"
    fi
    core=$(git -C "$study/providers/core" rev-parse HEAD)
    iqm=$(git -C "$study/providers/iqm" rev-parse HEAD)
    braket=$(git -C "$study/providers/braket" rev-parse HEAD)
    sdk="$study/providers/aws-sdk-cpp"
    sdk_revision=$(git -C "$sdk" rev-parse HEAD)
    cd "$study/orchestrator"
    timed 'build environment' uv sync --locked --package qc-afqmc --python 3.14
    # Replace the release in uv.lock with the revision from sources.lock.
    timed 'build mqt-core' uv pip install --python .venv/bin/python --no-deps \
        --reinstall-package mqt-core --no-binary mqt-core "mqt-core @ git+file://$study/providers/core@$core"
    timed 'build iqm-qdmi' uv pip install --python .venv/bin/python --no-deps \
        "iqm-qdmi @ git+file://$study/providers/iqm@$iqm"
    timed 'build amazon-braket-qdmi' uv pip install --python .venv/bin/python --no-deps \
        --reinstall-package amazon-braket-qdmi --no-binary amazon-braket-qdmi \
        --config-settings-package "amazon-braket-qdmi:build-dir=build/sdk-$sdk_revision" \
        --config-settings-package "amazon-braket-qdmi:cmake.define.CMAKE_DISABLE_FIND_PACKAGE_AWSSDK=ON" \
        --config-settings-package "amazon-braket-qdmi:cmake.define.FETCHCONTENT_SOURCE_DIR_AWSSDK=$sdk" \
        "amazon-braket-qdmi @ git+file://$study/providers/braket@$braket"
    cd "$study"
    timed 'build provider revisions' installed
    uv pip freeze --python "$study/orchestrator/.venv/bin/python" > "$study/logs/install-packages.txt"
    # The same imports that every stage makes, with the libraries a job will load.
    timed 'build imports' bash -c 'study=$1; source "$study/site.env"; source "$study/orchestrator/demos/qc-afqmc/study/slurm-stage.sh"
        study_runtime && python "$study_code/preflight_probe.py" imports' _ "$study"
    echo "Built. Next: bash study.sh preflight" >&2
}

case "$step" in
    sources) sources ;;
    build) build ;;
    *) echo "Usage: install.sh STUDY_DIR sources | build" >&2; exit 2 ;;
esac
