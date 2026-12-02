"""The live, seeded api-proxy the browser regression pass runs against."""

import sys
from pathlib import Path

import pytest
from regression_kit import LiveAppConfig

ROOT = Path(__file__).parents[2]


@pytest.fixture(scope="session")
def live_app_config(tmp_path_factory):
    scratch = tmp_path_factory.mktemp("approval-page")
    return LiveAppConfig(
        command=[
            sys.executable,
            "-m",
            "tests.functional.seeded_server",
            "--port",
            "{port}",
            "--dir",
            str(scratch),
        ],
        ready_path="/health",
        cwd=str(ROOT),
        # The seeded server sees none of the shell's variables: no NTFY_TOKEN, no
        # APPROVAL_PASSWORD_HASH, nothing that could point it at a real deployment.
        inherit_env=False,
    )
