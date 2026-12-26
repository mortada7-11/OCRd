"""The Compose deployment in ``deploy/``, as Docker Compose resolves it, and what it pins.

Resolving needs the ``docker compose`` command but no running engine. What the containers do is
checked by ``deploy/smoke.sh``.
"""

import functools
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from api_helpers import png
from engine_spies import RecordingEngine
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from ocrd_v2 import paddle_engine

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
ONE_OFF = {"migrate", "bucket", "web-key", "smoke"}


@functools.cache
def _compose_is_missing() -> bool:
    docker = shutil.which("docker")
    # Inside WSL, this can be the Windows program, which does not get our environment variables.
    return docker is None or docker.startswith("/mnt/") or bool(
        subprocess.run([docker, "compose", "version"], capture_output=True).returncode
    )


def stack(*overrides: str, **settings: str) -> dict:
    """The resolved stack with every profile, from ``compose.yaml`` and these overrides."""
    if _compose_is_missing():
        pytest.skip("needs the docker compose command")
    environ = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("OCRD_", "OTEL_", "COMPOSE_", "CACHE_", "FORWARDED_"))
    }
    files = [f for name in ("compose.yaml", *overrides) for f in ("-f", name)]
    result = subprocess.run(
        ["docker", "compose", "--env-file", ".env.example", *files, "--profile", "*",
         "config", "--format", "json"],
        cwd=DEPLOY, env=environ | settings, capture_output=True, encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_images_are_built_here_or_pinned_by_digest():
    for name, service in stack()["services"].items():
        image = service["image"]
        assert image.startswith("ocrd-v2/") or re.search(r"@sha256:[0-9a-f]{64}$", image), name


def test_the_offline_stack_never_asks_a_registry():
    for name, service in stack("compose.offline.yaml")["services"].items():
        assert service["image"].startswith("ocrd-v2/"), name
        assert "@" not in service["image"], name  # a loaded image can lack its digest
        assert service["pull_policy"] == "never", name


def test_what_reads_documents_has_no_way_out():
    resolved = stack()
    internal = {name for name, network in resolved["networks"].items() if network.get("internal")}

    for name in ("cpu-worker", "gpu-worker", "gpu-worker-2", "vllm", "vllm-2", "postgres",
                 "valkey"):
        assert set(resolved["services"][name]["networks"]) <= internal, name


@pytest.mark.parametrize("overrides", [(), ("compose.isolated.yaml",)])
def test_the_docker_host_has_no_address_on_an_internal_network(overrides):
    """By default it has one, at which containers reach every service that listens on the host."""
    networks = stack(*overrides)["networks"]
    internal = {name: network for name, network in networks.items() if network.get("internal")}

    assert {"backend", "inference"} <= set(internal)
    for name, network in internal.items():
        for version in ("ipv4", "ipv6"):
            option = f"com.docker.network.bridge.gateway_mode_{version}"
            assert network.get("driver_opts", {}).get(option) == "isolated", name


def internal_networks(resolved: dict) -> set[str]:
    return {name for name, network in resolved["networks"].items() if network.get("internal")}


def test_services_outside_the_stack_can_be_reached_as_the_guide_says():
    guide = (ROOT / "docs" / "deployment.md").read_text(encoding="utf-8")
    lifecycle = re.search(r"docker compose run (?:--\S+ )*(\S+) storage lifecycle --apply", guide)[1]
    closed, opened = stack(), stack("compose.egress.yaml")

    assert set(closed["services"][lifecycle]["networks"]) - internal_networks(closed)
    assert "s3_credentials" in {s["source"] for s in closed["services"][lifecycle]["secrets"]}
    for worker in ("cpu-worker", "gpu-worker", "gpu-worker-2"):
        assert set(opened["services"][worker]["networks"]) - internal_networks(opened), worker


def test_workers_on_another_host_reach_the_database_the_queue_and_storage():
    resolved = stack("compose.remote-workers.yaml", OCRD_WORKERS_BIND_ADDRESS="10.8.0.1")

    for name, port in {"postgres": 5432, "valkey": 6379, "rustfs": 9000}.items():
        service = resolved["services"][name]
        assert (port, "10.8.0.1") in {(p["target"], p.get("host_ip")) for p in service["ports"]}
        assert set(service["networks"]) - internal_networks(resolved), name  # or it has no ports


def test_the_devices_and_the_vllm_key_reach_the_gpu_workers():
    services = stack(OCRD_LAYOUT_DEVICE="gpu:0", OCRD_OVERLAY_DEVICE="gpu:1")["services"]

    for name in ("gpu-worker", "gpu-worker-2"):
        environment = services[name]["environment"]
        assert environment["OCRD_LAYOUT_DEVICE"] == "gpu:0"
        assert environment["OCRD_OVERLAY_DEVICE"] == "gpu:1"
        targets = {f"/run/secrets/{secret['source']}" for secret in services[name]["secrets"]}
        assert environment["OCRD_VLLM_API_KEY_FILE"] in targets
        assert environment["OCRD_DATABASE_PASSWORD_FILE"] in targets


def test_gpu_workers_do_not_keep_the_memory_of_every_page():
    # glibc gives each thread an arena and keeps what Paddle frees there, so a worker grew with every
    # page until its limit killed it: eval/results/deployment/rtx-5090-32gb.md.
    services = stack()["services"]

    for name in ("gpu-worker", "gpu-worker-2"):
        assert services[name]["environment"]["MALLOC_ARENA_MAX"] == "2", name


def test_the_api_does_not_keep_the_memory_of_every_burst_of_requests():
    # Its threads come and go with the load, and glibc kept what each had freed. Under load, its memory
    # grew by over 100 MiB an hour: eval/results/deployment/release-0.1.0.md.
    assert stack()["services"]["api"]["environment"]["MALLOC_ARENA_MAX"] == "2"


@pytest.mark.parametrize("client", ["web", "mcp"])
def test_clients_of_the_api_reach_nothing_behind_it(client):
    services = stack()["services"]

    for name in ("postgres", "valkey", "cpu-worker", "gpu-worker", "vllm"):
        assert not set(services[client]["networks"]) & set(services[name]["networks"]), name
    assert set(services[client]["networks"]) & set(services["api"]["networks"])


@pytest.mark.parametrize(
    "overrides", [(), ("compose.fixture.yaml",), ("compose.cuda.yaml",)]
)
def test_every_service_is_confined_limited_and_checked(overrides):
    for name, service in stack(*overrides)["services"].items():
        assert service["cap_drop"] == ["ALL"], name
        assert "no-new-privileges:true" in service["security_opt"], name
        assert service.get("read_only") or name in ("vllm", "vllm-2"), name
        assert int(service["mem_limit"]) > 0 and service["pids_limit"] > 0, name
        # Otherwise a container may swap, which would write documents to the host's disk.
        assert service["memswap_limit"] == service["mem_limit"], name
        if name not in ONE_OFF:
            assert service["healthcheck"]["test"] and service["restart"] == "unless-stopped", name


def test_no_secret_is_in_the_environment():
    for name, service in stack()["services"].items():
        for variable in service.get("environment") or {}:
            secret = re.search(r"PASSWORD|SECRET|(KEY|TOKEN)$", variable)
            assert not secret or variable.endswith("_FILE"), (name, variable)


def test_settings_reach_the_services_that_read_them():
    services = stack(
        CACHE_TTL_DAYS="3",
        OCRD_MAX_PAGES="50",
        OCRD_KEY_DEFAULT_CONCURRENT_JOBS="7",
        OTEL_EXPORTER_OTLP_ENDPOINT="http://collector:4318",
        OCRD_VLLM_GPU_MEMORY_UTILIZATION="0.85",
        OCRD_VLLM_MAX_NUM_SEQS="32",
        OCRD_VL_REC_MAX_CONCURRENCY="32",
        OCRD_CPU_WORKERS="3",
        OCRD_GPU_WORKERS="2",
    )["services"]
    environment = {name: service.get("environment", {}) for name, service in services.items()}

    assert environment["api"]["CACHE_TTL_DAYS"] == "3"
    assert environment["api"]["OCRD_KEY_DEFAULT_CONCURRENT_JOBS"] == "7"
    for name in ("api", "cpu-worker", "gpu-worker"):
        assert environment[name]["OCRD_MAX_PAGES"] == "50"
        assert environment[name]["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://collector:4318"
    for name in ("web", "mcp"):
        assert environment[name]["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://collector:4318"
        assert environment[name]["OCRD_ENVIRONMENT"] == "production"
    assert environment["vllm"]["GPU_MEM_UTIL"] == "0.85"
    assert environment["vllm"]["MAX_NUM_SEQS"] == "32"
    assert environment["gpu-worker"]["OCRD_VL_REC_MAX_CONCURRENCY"] == "32"
    assert services["cpu-worker"]["deploy"]["replicas"] == 3
    assert services["gpu-worker"]["deploy"]["replicas"] == 2


def test_each_gpu_has_a_server_and_a_worker_of_its_own():
    services = stack()["services"]

    def gpus(name: str) -> list[str]:
        (device,) = services[name]["deploy"]["resources"]["reservations"]["devices"]
        return device["device_ids"]

    assert (gpus("vllm"), gpus("vllm-2")) == (["0"], ["1"])
    assert services["gpu-worker"]["environment"]["OCRD_VLLM_URL"] == "http://vllm:8000/v1"
    assert services["gpu-worker-2"]["environment"]["OCRD_VLLM_URL"] == "http://vllm-2:8000/v1"


def reserved_gpus(service: dict) -> list[str]:
    reservations = service.get("deploy", {}).get("resources", {}).get("reservations", {})
    return [gpu for device in reservations.get("devices", []) for gpu in device["device_ids"]]


def test_the_gpu_workers_need_no_gpu_by_default():
    services = stack()["services"]

    for name in ("gpu-worker", "gpu-worker-2"):
        assert reserved_gpus(services[name]) == []
        assert services[name]["image"] == "ocrd-v2/gpu-worker:dev"


@pytest.mark.parametrize("overrides", [(), ("compose.offline.yaml",)])
def test_with_cuda_each_gpu_worker_uses_the_gpu_of_its_vllm_server(overrides):
    services = stack(
        "compose.cuda.yaml", *overrides, OCRD_VLLM_GPU="2", OCRD_VLLM_2_GPU="3", OCRD_GPU_WORKERS="4"
    )["services"]

    for name, vllm, gpu in (("gpu-worker", "vllm", "2"), ("gpu-worker-2", "vllm-2", "3")):
        assert reserved_gpus(services[name]) == reserved_gpus(services[vllm]) == [gpu]
        assert services[name]["image"] == "ocrd-v2/gpu-worker-cuda:dev"
        assert services[name]["deploy"]["replicas"] == 4
        environment = services[name]["environment"]
        assert environment["OCRD_LAYOUT_DEVICE"] == environment["OCRD_OVERLAY_DEVICE"] == "gpu:0"
        assert environment["OCRD_VLLM_URL"] == f"http://{vllm}:8000/v1"


def test_with_cuda_each_device_can_be_chosen_by_itself():
    environment = stack("compose.cuda.yaml", OCRD_LAYOUT_DEVICE="cpu")["services"]["gpu-worker"][
        "environment"
    ]

    assert environment["OCRD_LAYOUT_DEVICE"] == "cpu"
    assert environment["OCRD_OVERLAY_DEVICE"] == "gpu:0"


def test_the_example_settings_are_the_variables_that_the_stack_takes():
    example = (DEPLOY / ".env.example").read_text(encoding="utf-8")
    compose = "".join(path.read_text(encoding="utf-8") for path in DEPLOY.glob("compose*.yaml"))

    named = set(re.findall(r"^(?:# )?([A-Z][A-Z0-9_]+)=", example, flags=re.MULTILINE))

    # `${NAME...}`, and variables without a value, which Compose passes on.
    taken = set(re.findall(r"\$\{([A-Z][A-Z0-9_]+)", compose))
    taken |= set(re.findall(r"^ +([A-Z][A-Z0-9_]+):$", compose, flags=re.MULTILINE))
    assert named - {"COMPOSE_PROFILES", "COMPOSE_FILE"} == taken


def test_the_bundle_has_the_files_that_its_guide_refers_to():
    script = (DEPLOY / "bundle.sh").read_text(encoding="utf-8")
    bundled = re.search(r"-cf - \\\n(.*?)\| tar", script, flags=re.DOTALL)[1].split()
    guide = ROOT / "docs" / "deployment.md"
    links = set(re.findall(r"\]\(([^)#:]+)(?:#[^)]*)?\)", guide.read_text(encoding="utf-8")))

    assert {"../README.md", "adr/0002-phase-0-engine-overlay-choice.md"} <= links
    for path in [*(guide.parent / link for link in links), ROOT / "README.md", ROOT / "NOTICE.md"]:
        file = path.resolve()
        assert file.exists(), path
        assert any(file.is_relative_to(ROOT / part) for part in bundled if part != "\\"), path


def test_the_images_get_the_notices():
    """setuptools puts them beside the package's metadata, if it finds them beside its source."""
    dockerfile = (DEPLOY / "Dockerfile").read_text(encoding="utf-8")
    ignored = (DEPLOY / "Dockerfile.dockerignore").read_text(encoding="utf-8").splitlines()

    assert re.search(r"^COPY .*\bNOTICE\.md\b.* /build/ocrd-v2/$", dockerfile, flags=re.MULTILINE)
    assert "!NOTICE.md" in ignored


def locked_packages(lock: str) -> set[tuple[str, str, bool]]:
    """The name and version of each package, and whether it has hashes."""
    text = (DEPLOY / "requirements" / lock).read_text(encoding="utf-8")
    packages = set()
    for entry in re.split(r"\n(?=\S)", text):
        # Paddle's CUDA build is not on PyPI, so the address of its wheel stands for the version.
        name, version = re.match(
            r"([a-z0-9][\w.-]*)(?:\[[^\]]*\])?(?:==| @ https://\S+/\w+-)([^\s;\\-]+)", entry
        ).groups()
        packages.add((name, version, "--hash=sha256:" in entry))
    return packages


def test_the_cuda_image_differs_from_the_default_one_only_in_paddle():
    """So whatever the benchmark finds between the two comes from Paddle or the device."""
    default, cuda = locked_packages("gpu-worker.txt"), locked_packages("gpu-worker-cuda.txt")

    assert default - cuda == {("paddlepaddle", "3.3.1", True)}
    added = cuda - default
    assert ("paddlepaddle-gpu", "3.3.1", True) in added
    assert all(hashed for *_, hashed in added)
    assert all(re.match(r"nvidia-|cuda-|paddlepaddle-gpu$", name) for name, *_ in added), added
    # The driver that vLLM's image needs supports CUDA 12.9.
    assert {v[:5] for name, v, _ in added if name.startswith("nvidia-cuda-runtime")} == {"12.9."}


@pytest.mark.parametrize(
    ("lock", "extras", "others"),
    [
        ("service.txt", ("api", "postgres", "s3"), ()),
        ("gpu-worker.txt", ("api", "postgres", "s3", "paddle"), ("paddlepaddle==3.3.1",)),
        (
            "gpu-worker-cuda.txt",
            ("api", "postgres", "s3", "paddle"),
            ("paddlepaddle-gpu==3.3.1",),
        ),
        ("web.txt", ("web",), ()),
        ("mcp.txt", ("mcp",), ()),
        ("tests.txt", ("api", "postgres", "s3", "web", "mcp", "dev"), ("mypy", "setuptools")),
    ],
)
def test_the_locked_packages_satisfy_the_project(lock, extras, others):
    """If this fails after a change to pyproject.toml, run deploy/requirements/update.sh."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    required = [*project["dependencies"], *others]
    for extra in extras:
        required += project["optional-dependencies"][extra]
    locked = {name: version for name, version, _ in locked_packages(lock)}

    for requirement in map(Requirement, required):
        if requirement.name == project["name"]:
            continue  # `dev` asks for the other extras this way
        version = locked.get(canonicalize_name(requirement.name))
        assert version is not None, f"{requirement} is not in {lock}"
        assert requirement.specifier.contains(version, prereleases=True), f"{requirement}: {version}"


def test_the_tests_run_with_what_the_images_have():
    """CI installs tests.txt, so that an unchanged commit gives the same result again."""
    tests = locked_packages("tests.txt")
    versions = {name: version for name, version, _ in tests}

    assert all(hashed for *_, hashed in tests)
    for lock in ("service.txt", "web.txt", "mcp.txt"):
        for name, version, _ in locked_packages(lock):
            assert versions.get(name) == version, f"{name} in {lock}"


def test_the_evaluation_harness_is_tested_with_locked_packages():
    project = tomllib.loads((ROOT / "eval" / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    locked = {name: version for name, version, _ in locked_packages("tests.txt")}

    for requirement in map(Requirement, project["dependencies"] + project["optional-dependencies"]["dev"]):
        assert requirement.specifier.contains(locked[canonicalize_name(requirement.name)]), requirement


def test_ci_uses_the_databases_of_the_deployment():
    def images(file: Path) -> set[str]:
        text = file.read_text(encoding="utf-8")
        return set(re.findall(r"^ +image: ((?:postgres|valkey/valkey):\S+)$", text, flags=re.MULTILINE))

    pinned = images(DEPLOY / "compose.yaml")

    assert len(pinned) == 2 and all("@sha256:" in image for image in pinned)
    assert images(ROOT / ".github" / "workflows" / "ci.yml") == pinned


def test_the_listed_models_are_the_ones_the_engine_accepts():
    pins = json.loads((ROOT / "eval" / "pins.json").read_text(encoding="utf-8"))["engines"]
    listed = {
        path: digest
        for digest, path in map(
            str.split, (DEPLOY / "models.sha256").read_text(encoding="utf-8").splitlines()
        )
    }

    vl = pins["paddleocr_vl"]
    assert listed["PaddleOCR-VL-1.8/model.safetensors"] == vl["model_weights_sha256"]
    assert vl["model_revision"] in (DEPLOY / "fetch-models.sh").read_text(encoding="utf-8")
    local = {paddle_engine._LAYOUT_MODEL: paddle_engine._LAYOUT_WEIGHTS} | paddle_engine._OVERLAY_WEIGHTS
    for model, digest in local.items():
        assert listed[f"{model}/inference.pdiparams"] == digest


def test_the_stack_uses_the_rustfs_that_the_tests_run_against():
    pinned = re.search(
        r"rustfs/rustfs:\S+@sha256:[0-9a-f]{64}",
        (ROOT / "tools" / "linux-tests" / "Dockerfile").read_text(encoding="utf-8"),
    )

    assert pinned and pinned[0] == stack()["services"]["rustfs"]["image"]


def test_prometheus_reaches_its_targets_on_the_networks_that_the_guides_name():
    config = (ROOT / "observability" / "prometheus" / "prometheus.yml").read_text(encoding="utf-8")
    targets = set(re.findall(r'targets: \["([\w-]+):\d+"\]', config)) - {"ocrd-gpu-host"}
    targets |= set(re.search(r"names: \[([^\]]+)\]", config)[1].split(", "))
    services = stack()["services"]

    assert targets == {"api", "web", "mcp", "cpu-worker", "gpu-worker", "vllm"}
    for name in targets:
        assert set(services[name]["networks"]) & {"public", "backend", "inference"}, name
    assert set(services["vllm"]["networks"]) == {"inference"}
    for guide in ("docs/deployment.md", "observability/README.md"):
        text = (ROOT / guide).read_text(encoding="utf-8")
        assert "networks `public`, `backend` and `inference`" in text, guide


def test_the_smoke_test_never_gets_an_earlier_result(client, app_headers, new_worker, monkeypatch):
    """Its first job is still there, as after a run that failed."""
    monkeypatch.setenv("SMOKE_API_URL", "http://unused.invalid")
    monkeypatch.setenv("SMOKE_OCR_TEXT", "")
    monkeypatch.setattr(sys, "dont_write_bytecode", True)  # bundle.sh copies the directory
    spec = importlib.util.spec_from_file_location("smoke", DEPLOY / "smoke.py")
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    engine = RecordingEngine()

    def call(method, path, body=None):
        content = {"json": body} if isinstance(body, dict) else {"content": body}
        response = client.request(method, path, headers=app_headers, **content)
        assert response.is_success, response.text
        if path == "/v1/jobs":
            new_worker(engine=engine).run_pending()
        return response.content

    monkeypatch.setattr(smoke, "call", call)
    document = png()

    jobs = [smoke.parse(document, "scan.png") for _ in range(2)]

    assert [job["status"] for job in jobs] == ["completed"] * 2
    assert engine.seen_pages == [0, 0]


DOCKER = """#!/bin/sh
echo "$PWD: $*" >> "$STAND_IN/calls"
case "$*" in
  *"keys token") echo ocrd_token ;;
  "compose config"*) [ ! -e "$STAND_IN/invalid" ] || { echo "invalid stack" >&2; exit 1; } ;;
esac
case "$*" in
  "compose config --images") cat "$STAND_IN/images" ;;
  "compose config --services") cat "$STAND_IN/services" ;;
  "image inspect "*) grep -qxF "$3" "$STAND_IN/loaded" ;;
  *pg_dump*) echo "the database" ;;
esac
"""
IMAGES = ["ocrd-v2/service:1", "ocrd-v2/vllm:0.19.0"]


class Bundle:
    """An unpacked bundle with a small model, and a stand-in for the ``docker`` command."""

    def __init__(self, root: Path, stand_in: Path) -> None:
        self.root, self.deploy, self.stand_in = root, root / "deploy", stand_in
        shutil.copytree(
            DEPLOY, self.deploy, ignore=shutil.ignore_patterns(".env", "secrets", "models")
        )
        (root / "images").mkdir()
        (root / "images" / "ocrd.tag").write_text("1.2.3-20270120\n", encoding="utf-8")
        weights = b"small weights"
        (self.deploy / "models" / "A").mkdir(parents=True)
        (self.deploy / "models" / "A" / "weights").write_bytes(weights)
        (self.deploy / "models.sha256").write_text(
            f"{hashlib.sha256(weights).hexdigest()}  A/weights\n", encoding="utf-8"
        )
        self.seal()
        if not stand_in.exists():
            stand_in.mkdir()
            for name, lines in {
                "images": IMAGES, "loaded": IMAGES, "services": ["vllm", "api"]
            }.items():
                (stand_in / name).write_text("".join(f"{line}\n" for line in lines))
            for name, script in {"docker": DOCKER, "sudo": '#!/bin/sh\nexec "$@"\n'}.items():
                (stand_in / name).write_text(script, encoding="utf-8")
                (stand_in / name).chmod(0o755)

    def seal(self) -> None:
        self.run(
            "find . -type f ! -name SHA256SUMS -print0 | xargs -0 sha256sum > SHA256SUMS", self.root
        )

    def run(self, script: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        environ = {
            "PATH": f"{self.stand_in}:{os.environ['PATH']}", "STAND_IN": str(self.stand_in)
        }
        return subprocess.run(
            ["bash", "-c", script], cwd=cwd, capture_output=True, text=True, env=environ
        )

    def install(self) -> subprocess.CompletedProcess[str]:
        return self.run("bash install.sh", self.deploy)

    @property
    def settings(self) -> dict[str, str]:
        lines = (self.deploy / ".env").read_text(encoding="utf-8").splitlines()
        return dict(line.split("=", 1) for line in lines if re.match(r"[A-Z]", line))


@pytest.fixture
def bundle(tmp_path):
    if sys.platform == "win32":
        pytest.skip("the scripts need bash on Linux")
    return Bundle(tmp_path / "bundle", tmp_path / "stand-in")


@pytest.mark.parametrize("line_end", ["\n", "\r\n"])
def test_a_bundle_is_named_after_the_version(tmp_path, line_end):
    """Also in a Windows checkout that WSL builds from, where pyproject.toml has CRLF."""
    if sys.platform == "win32":
        pytest.skip("the scripts need bash on Linux")
    shutil.copytree(DEPLOY, tmp_path / "deploy", ignore=shutil.ignore_patterns("models", "secrets"))
    (tmp_path / "pyproject.toml").write_text(
        f'[project]{line_end}version = "1.2.3"{line_end}', encoding="utf-8", newline=""
    )
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text('#!/bin/sh\necho "tag $OCRD_IMAGE_TAG"\nexit 1\n', encoding="utf-8")
    docker.chmod(0o755)

    result = subprocess.run(
        ["bash", tmp_path / "deploy" / "bundle.sh", tmp_path / "bundle", "ocrd"],
        capture_output=True, text=True, env={"PATH": f"{docker.parent}:{os.environ['PATH']}"},
    )

    assert re.search(r"^tag 1\.2\.3-\d{8}$", result.stdout, flags=re.MULTILINE), result


@pytest.fixture
def make_bundle(tmp_path):
    """Runs ``bundle.sh`` with these parts and a stand-in for ``docker``, which records its calls."""
    if sys.platform == "win32":
        pytest.skip("the scripts need bash on Linux")
    root, docker = tmp_path / "source", tmp_path / "bin" / "docker"
    for part in ("docs", "observability", "eval/results/deployment", "eval/results/layout-device",
                 "eval/scripts", "eval/corpus/pages", "tests/fixtures/ingestion"):
        (root / part).mkdir(parents=True)
    shutil.copytree(DEPLOY, root / "deploy", ignore=shutil.ignore_patterns("models", "secrets"))
    (root / "docs" / "adr").mkdir()
    (root / "pyproject.toml").write_text('version = "1.2.3"\n', encoding="utf-8")
    for file in ("README.md", "LICENSE", "NOTICE.md", "docs/deployment.md", "eval/pins.json",
                 "eval/scripts/serve_paddleocr_vl.sh", "tests/fixtures/ingestion/office-fr-ar.docx",
                 "eval/corpus/pages/01-french-article.png"):
        (root / file).touch()
    docker.parent.mkdir()
    docker.write_text(
        """#!/bin/sh
echo "$*" >> "$CALLS"
if [ "$1" = save ]; then echo "$*" > "$3"; fi
""",
        encoding="utf-8",
    )
    docker.chmod(0o755)

    def make(*parts: str) -> tuple[subprocess.CompletedProcess[str], Path, str]:
        bundle, calls = tmp_path / "bundle", tmp_path / "calls"
        calls.touch()
        result = subprocess.run(
            ["bash", root / "deploy" / "bundle.sh", bundle, *parts], capture_output=True, text=True,
            env={"PATH": f"{docker.parent}:{os.environ['PATH']}", "CALLS": str(calls),
                 "OCRD_IMAGE_TAG": "t"},
        )
        return result, bundle, calls.read_text(encoding="utf-8")

    return make


def test_a_bundle_can_carry_the_cuda_image(make_bundle):
    result, bundle, calls = make_bundle("ocrd", "cuda")

    assert result.returncode == 0, result.stderr
    assert re.search(r"compose\.cuda\.yaml build .*\bgpu-worker$", calls, flags=re.MULTILINE)
    saved = (bundle / "images" / "cuda.tar").read_text(encoding="utf-8")
    assert saved.split()[-1] == "ocrd-v2/gpu-worker-cuda:t"
    assert "images/cuda.tar" in (bundle / "SHA256SUMS").read_text(encoding="utf-8")


def test_a_bundle_has_the_cuda_image_only_if_asked(make_bundle):
    result, bundle, calls = make_bundle("ocrd")

    assert result.returncode == 0, result.stderr
    assert "gpu-worker-cuda" not in calls and not (bundle / "images" / "cuda.tar").exists()


def test_the_cuda_image_is_not_bundled_without_the_images_of_its_version(make_bundle):
    """install.sh sets one version for all of them."""
    result, bundle, calls = make_bundle("cuda")

    assert result.returncode == 2 and "ocrd" in result.stderr
    assert calls == ""


def test_installing_prepares_the_offline_stack_and_keeps_what_exists(bundle):
    result = bundle.install()

    assert result.returncode == 0, result.stderr
    assert "Installed" in result.stdout
    assert bundle.settings["COMPOSE_FILE"] == "compose.yaml:compose.offline.yaml"
    assert bundle.settings["OCRD_IMAGE_TAG"] == "1.2.3-20270120"
    secrets = bundle.deploy / "secrets"
    assert secrets.stat().st_mode & 0o777 == 0o700
    before = {path.name: path.read_bytes() for path in secrets.iterdir()}
    assert len(before) == 8
    assert [name for name, value in before.items() if not value] == ["vllm_api_key"]

    env_file = bundle.deploy / ".env"
    env_file.write_text("COMPOSE_FILE=compose.yaml:compose.egress.yaml\nCACHE_TTL_DAYS=3\n")
    assert bundle.install().returncode == 0

    assert bundle.settings["COMPOSE_FILE"] == (
        "compose.yaml:compose.egress.yaml:compose.offline.yaml"
    )
    assert bundle.settings["CACHE_TTL_DAYS"] == "3"
    assert before == {path.name: path.read_bytes() for path in secrets.iterdir()}


def test_a_changed_bundle_is_not_installed(bundle):
    with (bundle.deploy / "smoke.py").open("a", encoding="utf-8") as file:
        file.write("# changed on the way\n")

    result = bundle.install()

    assert result.returncode != 0
    assert not (bundle.deploy / ".env").exists()


def test_a_stack_that_compose_refuses_is_not_installed(bundle):
    (bundle.stand_in / "invalid").touch()

    result = bundle.install()

    assert result.returncode != 0
    assert "invalid stack" in result.stderr and "Installed" not in result.stdout


def test_a_missing_image_is_named(bundle):
    (bundle.stand_in / "loaded").write_text(f"{IMAGES[0]}\n")

    result = bundle.install()

    assert result.returncode != 0
    assert IMAGES[1] in result.stderr and "Installed" not in result.stdout


@pytest.mark.parametrize("services", [["vllm", "api"], ["vllm", *["x" * 60] * 5000]])
def test_missing_models_are_noticed_however_long_the_list_of_services_is(bundle, services):
    """`grep -q` stops reading at the first match, which can end what writes to it."""
    (bundle.stand_in / "services").write_text("".join(f"{name}\n" for name in services))
    shutil.rmtree(bundle.deploy / "models")
    bundle.seal()

    result = bundle.install()

    assert result.returncode != 0
    assert "OCRD_MODELS_DIR" in result.stderr and "Installed" not in result.stdout


@pytest.mark.parametrize("worker", ["gpu-worker", "gpu-worker-cuda"])
def test_the_models_of_the_gpu_workers_are_checked_when_vllm_runs_elsewhere(bundle, worker):
    """They run the layout and overlay models themselves. Only vLLM needs the one it serves."""
    with (bundle.deploy / "models.sha256").open("a", encoding="utf-8") as listed:
        listed.write(f"{'0' * 64}  PaddleOCR-VL-1.8/model.safetensors\n")
    bundle.seal()
    (bundle.stand_in / "services").write_text("gpu-worker\napi\n")
    assert bundle.install().returncode == 0  # the workers are a stand-in without models

    for name in ("images", "loaded"):
        (bundle.stand_in / name).write_text(f"ocrd-v2/service:1\nocrd-v2/{worker}:1\n")
    result = bundle.install()
    assert result.returncode == 0, result.stderr
    assert "Checking the models" in result.stdout

    shutil.rmtree(bundle.deploy / "models")
    result = bundle.install()
    assert result.returncode != 0
    assert "OCRD_MODELS_DIR" in result.stderr and "Installed" not in result.stdout

    with (bundle.deploy / ".env").open("a", encoding="utf-8") as env_file:
        env_file.write("OCRD_GPU_WORKERS=0\n")
    assert bundle.install().returncode == 0


def test_the_models_are_checked_when_only_the_second_vllm_server_runs_here(bundle):
    (bundle.stand_in / "services").write_text("vllm-2\napi\n")
    shutil.rmtree(bundle.deploy / "models")
    bundle.seal()

    assert "OCRD_MODELS_DIR" in bundle.install().stderr


@pytest.mark.parametrize("quoted", ['"{}"', "'{}'", "{}", '"{}"  # shared', "{} # shared"])
def test_models_elsewhere_are_found_as_compose_finds_them(bundle, quoted):
    """After they were moved out of the bundle, installing it again still works."""
    elsewhere = bundle.root.parent / "all models"
    assert bundle.install().returncode == 0
    (bundle.deploy / "models").rename(elsewhere)
    (bundle.deploy / ".env").write_text(
        f'COMPOSE_FILE="compose.yaml:compose.egress.yaml"\nOCRD_MODELS_DIR={quoted.format(elsewhere)}\n'
    )

    result = bundle.install()

    assert result.returncode == 0, result.stderr
    assert "Installed" in result.stdout
    assert bundle.settings["COMPOSE_FILE"] == (
        "compose.yaml:compose.egress.yaml:compose.offline.yaml"
    )
    (elsewhere / "A" / "weights").write_bytes(b"other weights")
    assert bundle.install().returncode != 0


def test_a_dump_of_the_database_stays_closed_when_installing_again(bundle):
    dump = bundle.deploy / "before-update.sql"
    dump.write_text("key hashes")
    dump.chmod(0o600)

    assert bundle.install().returncode == 0

    assert dump.stat().st_mode & 0o077 == 0


def test_the_update_commands_of_the_guide_work_as_written(bundle):
    """With a bundle that has no models, as most updates bring."""
    guide = (ROOT / "docs" / "deployment.md").read_text(encoding="utf-8")
    commands = re.search(r"```bash\n(old=.*?)```", guide, flags=re.DOTALL)[1]
    old, new = bundle, Bundle(bundle.root.parent / "new", bundle.stand_in)
    models = bundle.root.parent / "models"
    assert old.install().returncode == 0
    (old.deploy / "models").rename(models)
    with (old.deploy / ".env").open("a", encoding="utf-8") as env_file:
        env_file.write(f"OCRD_MODELS_DIR={models}\n")
    shutil.rmtree(new.deploy / "models")
    new.seal()
    (bundle.stand_in / "calls").unlink()

    paths = f"old={old.deploy} new={new.deploy}\n"
    result = new.run("umask 022\n" + paths + commands.split("\n", 1)[1], new.root.parent)

    assert result.returncode == 0, result.stderr
    calls = (bundle.stand_in / "calls").read_text().splitlines()
    dumped, stopped, started, smoke = (
        next(i for i, call in enumerate(calls) if call.startswith(f"{where}: ") and what in call)
        for where, what in (
            (old.deploy, "pg_dump"), (old.deploy, "compose down"), (new.deploy, "compose up"),
            (new.deploy, "--profile smoke run"),
        )
    )
    assert dumped < stopped < started < smoke
    dump = new.deploy / "before-update.sql"
    assert dump.read_text() == "the database\n"
    assert dump.stat().st_mode & 0o077 == 0
    assert (new.deploy / "secrets" / "postgres_password").read_bytes() == (
        old.deploy / "secrets" / "postgres_password"
    ).read_bytes()
