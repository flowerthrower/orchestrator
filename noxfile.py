# Copyright (c) 2026 Munich Quantum Software Company GmbH
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0 WITH LLVM-exception
#
# Licensed under the Apache License v2.0 with LLVM Exceptions.
# See https://llvm.org/LICENSE.txt for license information.

# /// script
# requires-python = ">=3.14"
# dependencies = [
#   "nox>=2026.10.20",
#   "mqt-nox~=1.1.0",
# ]
# ///

"""Development sessions for the deployment and its documentation."""

from __future__ import annotations

import mqt.nox
import nox

nox.needs_version = ">=2026.10.20"
nox.options.default_venv_backend = "uv"


@nox.session(python="3.14", reuse_venv=True, default=True)
def lint(session: nox.Session) -> None:
    """Run the linter."""
    mqt.nox.lint(session)


@nox.session(python="3.14", reuse_venv=True)
def tests(session: nox.Session) -> None:
    """Exercise host contracts without provider credentials."""
    mqt.nox.tests(session)


@nox.session(venv_backend="none")
def integration(session: nox.Session) -> None:
    """Run the deployed Slurm/HRES and QC-AFQMC workflows."""
    session.run("uv", "run", "--script", "tests/slurm/run_integration.py")


@nox.session(python="3.14", reuse_venv=True)
def docs(session: nox.Session) -> None:
    """Build the docs.

    Use "--non-interactive" to avoid serving. Pass "-b linkcheck" to check links.
    """
    mqt.nox.docs(session, sphinx_args=("-W", "--keep-going"))
