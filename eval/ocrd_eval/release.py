"""The evaluation of a release: the production adapter over the corpus, in the image that is deployed.

A one-off container of the deployment's `gpu-worker` service reads the corpus, with that service's
settings and beside its vLLM server. The GPU's memory is sampled here, on the host, because the
default image has no access to the GPU.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from .runners.base import read_run_json, write_run_json
from .vram import VramSampler

EVAL = Path(__file__).resolve().parents[1]
DEPLOY = EVAL.parent / "deploy"


def start(command: list[str], directory: Path) -> None:
    subprocess.run(command, cwd=directory, check=True)


def run_release(out_dir: Path | str, *, label: str, passes: int) -> list[Path]:
    """The run files of the adapter: its primary text and its overlay."""
    raw = (Path(out_dir) / "raw").resolve()
    raw.mkdir(parents=True, exist_ok=True)
    mode = raw.stat().st_mode
    raw.chmod(0o777)  # the container has a user of its own
    runs = [raw / f"{label}-{layer}.run.json" for layer in ("primary", "overlay")]
    for path in runs:  # from an earlier run: rewritten below as our user, which the container cannot overwrite
        path.unlink(missing_ok=True)
    command = ["docker", "compose", "run", "--rm", "--no-deps", "-T"]
    command += ["--entrypoint", "python", "-e", "PYTHONPATH=/eval"]
    command += ["-v", f"{EVAL.as_posix()}:/eval:ro", "-v", f"{raw.as_posix()}:/out", "gpu-worker"]
    command += ["/eval/workers/adapter_devices_worker.py", "--corpus-dir", "/eval/corpus"]
    command += ["--out-dir", "/out", "--label", label, "--passes", str(passes)]
    sampler = VramSampler().start()
    try:
        start(command, DEPLOY)
    finally:
        seen = sampler.stop()
        raw.chmod(mode)
    for path in runs:
        run = read_run_json(path)
        if (run.get("vram") or {}).get("peak_mib") is None:
            path.unlink()  # it belongs to the container's user
            write_run_json(path, run | {"vram": seen})
    return runs
