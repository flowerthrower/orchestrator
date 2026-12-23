# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

"""Build the IBM QDMI implementation from its reviewed source."""

from spack.package import depends_on, version
from spack_repo.builtin.build_systems.python import PythonPackage


class PyIbmQdmi(PythonPackage):
    """Native IBM QDMI device and framework entry points."""

    homepage = "https://github.com/munich-quantum-software/ibm-qdmi-device"
    git = homepage + ".git"
    version("1.2.0", commit="69d3919fedc2c601d7a79cb1ab9ecb4d4102efda")
    depends_on("py-mqt-core@4.3:", type="run")
    depends_on("py-scikit-build-core@1.1:", type="build")
    depends_on("cmake@3.28:", type="build")
    depends_on("ninja", type="build")
    depends_on("curl", type=("build", "link"))
    depends_on("openssl", type=("build", "link"))
    depends_on("c", type="build")
    depends_on("cxx", type="build")
