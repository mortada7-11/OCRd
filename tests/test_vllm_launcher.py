"""The script that starts the pinned vLLM server, with stand-ins for vLLM and its weights."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the launcher needs bash on Linux")

ROOT = Path(__file__).resolve().parents[1]
WEIGHTS = b"stand-in weights"


@pytest.fixture
def launch(tmp_path):
    """Run the launcher against a `vllm` command that prints its arguments."""
    pins = json.loads((ROOT / "eval" / "pins.json").read_text(encoding="utf-8"))
    pins["engines"]["paddleocr_vl"]["model_weights_sha256"] = hashlib.sha256(WEIGHTS).hexdigest()
    scripts = tmp_path / "eval" / "scripts"
    scripts.mkdir(parents=True)
    (tmp_path / "eval" / "pins.json").write_text(json.dumps(pins), encoding="utf-8")
    script = shutil.copy(ROOT / "eval" / "scripts" / "serve_paddleocr_vl.sh", scripts)
    models = tmp_path / "models"
    models.mkdir()
    (models / "model.safetensors").write_bytes(WEIGHTS)

    def launch(*, version="0.19.0", python_beside_vllm=True, **environ):
        packages = tmp_path / "packages" / f"vllm-{version}.dist-info"
        packages.mkdir(parents=True)
        (packages / "METADATA").write_text(f"Name: vllm\nVersion: {version}\n", encoding="utf-8")
        vllm_bin, python_bin = tmp_path / "vllm-bin", tmp_path / "python-bin"
        for directory in (vllm_bin, python_bin):
            directory.mkdir()
        (vllm_bin / "vllm").write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
        (vllm_bin / "vllm").chmod(0o755)
        name = vllm_bin / "python" if python_beside_vllm else python_bin / "python3"
        name.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
        name.chmod(0o755)
        return subprocess.run(
            ["bash", script],
            capture_output=True,
            text=True,
            env={
                "PATH": f"{vllm_bin}:{python_bin}:{os.defpath}",
                "PYTHONPATH": str(packages.parent),
                "VLLM19_BIN": "vllm",
                "PADDLEOCR_VL_MODEL_DIR": str(models),
                **environ,
            },
        )

    return launch


@pytest.mark.parametrize("python_beside_vllm", [True, False])
def test_the_launcher_finds_python_in_a_virtualenv_and_in_the_vllm_image(
    launch, python_beside_vllm
):
    """The image has `vllm` in /usr/local/bin and only /usr/bin/python3."""
    result = launch(
        python_beside_vllm=python_beside_vllm, GPU_MEM_UTIL="0.85", MAX_NUM_SEQS="32",
        MAX_MODEL_LEN="8192",
    )

    assert result.returncode == 0, result.stderr
    arguments = result.stdout.splitlines()
    options = dict(zip(arguments, arguments[1:]))
    assert options["--served-model-name"].endswith("+gpu=0.85+seqs=32+batch=16384")
    assert options["--gpu-memory-utilization"] == "0.85"
    assert options["--max-num-seqs"] == "32"
    assert options["--max-model-len"] == "8192"


def test_the_launcher_refuses_another_vllm_version(launch):
    result = launch(version="0.20.0")

    assert result.returncode != 0
    assert "Expected vllm==0.19.0; found 0.20.0" in result.stderr
