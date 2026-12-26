"""NOTICE.md against what the package, its images and its bundle ship."""

import re
import tomllib
from importlib import metadata
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
DEPLOY = ROOT / "deploy"
NOTICE = (ROOT / "NOTICE.md").read_text(encoding="utf-8")
LOCKS = sorted(set((DEPLOY / "requirements").glob("*.txt")) - {DEPLOY / "requirements" / "tests.txt"})
"""Those of the images."""

COPYLEFT = {
    "certifi",
    "crc32c",
    "cssutils",
    "encutils",
    "pikepdf",
    "psycopg",
    "psycopg-binary",
    "pyphen",
    "python-bidi",
    "tqdm",
}
"""The locked packages under the GPL, LGPL or MPL, by their metadata on 2026-12-25. Whoever adds
another one adds it here and to NOTICE.md."""

NOT_COPYLEFT = set("""
    aiohappyeyeballs aiohttp aiosignal aistudio-sdk bce-python-sdk beautifulsoup4 cachetools
    chardet cloudpickle colorlog cssselect cuda-bindings cuda-pathfinder cuda-python einops
    et-xmlfile filelock frozenlist fsspec ftfy future hf-xet httpcore httpx huggingface-hub
    imagesize jiter joblib latex2mathml modelscope modelscope-hub more-itertools multidict
    narwhals networkx numpy nvidia-cublas-cu12 nvidia-cuda-cccl-cu12 nvidia-cuda-cupti-cu12
    nvidia-cuda-nvrtc-cu12 nvidia-cuda-runtime-cu12 nvidia-cudnn-cu12 nvidia-cufft-cu12
    nvidia-cufile-cu12 nvidia-curand-cu12 nvidia-cusolver-cu12 nvidia-cusparse-cu12
    nvidia-cusparselt-cu12 nvidia-nccl-cu12 nvidia-nvjitlink-cu12 nvidia-nvtx-cu12 openai
    opencv-contrib-python openpyxl opt-einsum paddleocr paddlepaddle paddlepaddle-gpu paddlex
    pandas premailer prettytable propcache psutil py-cpuinfo py3langid pyclipper pycryptodome
    python-docx pyyaml regex ruamel-yaml safetensors scikit-learn scipy sentencepiece setuptools
    shapely six sniffio soupsieve threadpoolctl tiktoken tokenizers ujson
    wcwidth wheel yarl
""".split())
"""The other locked packages that the test environment does not have, as in the GPU workers' images.
Their metadata on PyPI was read on 2026-12-25 (Paddle's own index has that of paddlepaddle-gpu). Before
adding a package here, read its licence there."""

EXCLUDED = ("mineru", "magic-pdf", "marker-pdf", "surya-ocr", "chandra-ocr", "pymupdf", "teleocr", "olmocr")
"""What the spec excludes ("Explicitly excluded engines", "PDF/image handling"), by package name."""


def named(package: str) -> bool:
    words = re.sub(r"[-_.]+", "-", NOTICE.lower())
    return re.search(rf"(?<![\w-]){re.escape(package)}(?![\w-])", words) is not None


def locked() -> dict[str, set[str]]:
    """The packages of each lock file."""
    return {
        lock.name: set(re.findall(r"^([a-z0-9][\w.-]*)", lock.read_text("utf-8"), re.MULTILINE))
        for lock in LOCKS
    }


def test_the_notices_name_every_direct_dependency():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    required = [*project["dependencies"], *sum(project["optional-dependencies"].values(), [])]
    names = {re.match(r"[\w.-]+", requirement)[0].lower() for requirement in required}

    assert {name for name in names - {"ocrd-v2"} if not named(name)} == set()


def test_the_notices_name_every_copyleft_package_in_the_images():
    shipped = set().union(*locked().values())

    assert COPYLEFT <= shipped, "no longer shipped"
    assert {name for name in COPYLEFT if not named(name)} == set()


def licence_of(package: str) -> str:
    """What the metadata of the installed package says about its licence; empty if it is not installed."""
    try:
        fields = metadata.metadata(package)
    except metadata.PackageNotFoundError:
        return ""
    classifiers = [c for c in fields.get_all("Classifier") or [] if c.startswith("License ::")]
    # Some put the whole text of the licence into the old field.
    return " ".join([fields.get("License-Expression") or "", (fields.get("License") or "")[:100], *classifiers])


def is_copyleft(licence: str) -> bool:
    return re.search(r"GPL|MPL|EUPL|GNU|Mozilla|copyleft", licence, re.IGNORECASE) is not None


def test_every_locked_package_was_checked_for_copyleft():
    """Also those that come with others. An unknown one fails until somebody has looked at its licence."""
    others = set().union(*locked().values()) - COPYLEFT

    assert {name for name in others if is_copyleft(licence_of(name))} == set(), "add to COPYLEFT"
    unknown = {name for name in others - NOT_COPYLEFT if not licence_of(name).strip()}
    assert unknown == set(), "install the test packages again, or read the licence on PyPI"


def test_licences_are_told_apart():
    assert is_copyleft("License :: OSI Approved :: GNU Library or Lesser General Public License (LGPL)")
    assert is_copyleft("MPL-2.0 AND MIT") and is_copyleft("Mozilla Public License 2.0 (MPL 2.0)")
    assert not is_copyleft("BSD-3-Clause AND Unlicense AND MIT") and not is_copyleft("Apache-2.0")
    assert is_copyleft(licence_of("pikepdf")) and not is_copyleft(licence_of("pytest"))


def test_the_notices_name_every_system_package_that_the_images_install():
    dockerfile = (DEPLOY / "Dockerfile").read_text(encoding="utf-8")
    installs = re.findall(r"install -y --no-install-recommends ((?:[^&]|\\\n)+)", dockerfile)
    packages = set(" ".join(installs).replace("\\", " ").split()) - {"python3-venv"}  # builder only

    assert {"python3", "libreoffice-writer-nogui", "libgomp1"} <= packages
    assert {name for name in packages if f"`{name}`" not in NOTICE} == set()


@pytest.mark.parametrize("file", [ROOT / "pyproject.toml", *LOCKS], ids=lambda path: path.name)
def test_no_excluded_engine_is_shipped(file):
    text = file.read_text(encoding="utf-8").lower()

    assert [name for name in EXCLUDED if name in text] == []


def test_the_models_travel_with_their_licence():
    """Their snapshots have no licence file, only a model card that names the licence."""
    licence = DEPLOY / "licences" / "Apache-2.0.txt"
    models = {line.split()[1].split("/")[0] for line in
              (DEPLOY / "models.sha256").read_text(encoding="utf-8").splitlines()}

    assert "Version 2.0, January 2004" in licence.read_text(encoding="utf-8")
    assert "deploy/licences/Apache-2.0.txt" in NOTICE
    assert {model for model in models if f"`{model}`" not in NOTICE} == set()
    # Beside the weights too, because operators may move that directory or copy it alone.
    script = (DEPLOY / "fetch-models.sh").read_text(encoding="utf-8")
    assert 'cp "$here/licences/Apache-2.0.txt" "$target/LICENSE"' in script


def test_the_projects_own_licence_goes_with_the_package_and_the_bundle():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    dockerfile = (DEPLOY / "Dockerfile").read_text(encoding="utf-8")
    ignored = (DEPLOY / "Dockerfile.dockerignore").read_text(encoding="utf-8").splitlines()
    bundled = re.search(r"-cf - \\\n(.*?)\| tar", (DEPLOY / "bundle.sh").read_text("utf-8"), re.DOTALL)[1]

    assert (ROOT / "LICENSE").read_text(encoding="utf-8").startswith("MIT License\n")
    assert (project["license"], project["license-files"]) == ("MIT", ["LICENSE", "NOTICE.md"])
    # setuptools puts them into the wheel, if it finds them beside its source.
    assert re.search(r"^COPY .*\bLICENSE NOTICE\.md /build/ocrd-v2/$", dockerfile, re.MULTILINE)
    assert "!LICENSE" in ignored
    assert "LICENSE" in bundled.split()
