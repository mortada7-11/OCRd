import io
import json
import os
import subprocess
import sys

import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageDraw

from ocrd_v2 import SCHEMA_VERSION, pdfa_2b_problems, validate_canonical_document
from ocrd_v2.cli import main


def write_image(path, fmt: str = "PNG", size: tuple[int, int] = (80, 60)) -> None:
    """A small scan with some ink, so it is not skipped as a blank page."""
    image = Image.new("RGB", size, (245, 240, 230))
    ImageDraw.Draw(image).text((5, 5), "Scan", fill="black")
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    path.write_bytes(buffer.getvalue())


def test_cli_parse_writes_valid_json_and_utf8_txt(tmp_path, capsys):
    image = tmp_path / "scan.png"
    write_image(image)
    json_path = tmp_path / "out" / "canonical.json"
    txt_path = tmp_path / "out" / "document.txt"

    code = main(
        [
            "parse",
            str(image),
            "--json",
            str(json_path),
            "--txt",
            str(txt_path),
        ]
    )
    assert code == 0
    document = json.loads(json_path.read_text(encoding="utf-8"))
    validate_canonical_document(document)
    assert document["schema_version"] == SCHEMA_VERSION
    assert document["source"]["mime"] == "image/png"
    assert document["engine"]["name"] == "fixture"
    txt = txt_path.read_text(encoding="utf-8")
    assert txt.startswith("===== Page 1 =====\n")
    assert "اللغة العربية جميلة" in txt
    assert txt.index("Rapport de démonstration") < txt.index("E = mc^2")


def test_cli_out_dir_and_outputs_select_only_requested_format(tmp_path, capsys):
    image = tmp_path / "my-scan.png"
    write_image(image)
    out_dir = tmp_path / "results"
    code = main(
        [
            "parse",
            str(image),
            "--out-dir",
            str(out_dir),
            "--outputs",
            "json",
            "--language",
            "ara",
            "--language",
            "fra",
        ]
    )
    assert code == 0
    assert (out_dir / "my-scan.json").exists()
    assert not (out_dir / "my-scan.txt").exists()
    document = json.loads((out_dir / "my-scan.json").read_text(encoding="utf-8"))
    validate_canonical_document(document)
    assert document["engine"]["config"]["language_hints"] == ["ara", "fra"]


def test_cli_out_dir_defaults_to_both_json_and_txt(tmp_path):
    image = tmp_path / "sample.png"
    write_image(image)
    out_dir = tmp_path / "defaults"
    assert main(["parse", str(image), "--out-dir", str(out_dir)]) == 0
    assert (out_dir / "sample.json").exists()
    assert (out_dir / "sample.txt").exists()


def test_cli_reports_invalid_vllm_url_without_writing_artifacts(tmp_path, monkeypatch, capsys):
    image = tmp_path / "scan.png"
    write_image(image)
    out_dir = tmp_path / "results"
    monkeypatch.setenv("OCRD_VLLM_URL", "http://[not-an-ip]/v1")

    assert main(["parse", str(image), "--out-dir", str(out_dir), "--engine", "paddleocr-vl"]) == 1
    assert "OCRD_VLLM_URL must be an HTTP(S) URL ending in /v1" in capsys.readouterr().err
    assert not out_dir.exists()


def test_cli_writes_markdown_with_extracted_figure_assets(tmp_path):
    image = tmp_path / "rapport.png"
    write_image(image, size=(200, 280))
    out_dir = tmp_path / "md"

    code = main(["parse", str(image), "--out-dir", str(out_dir), "--outputs", "markdown"])

    assert code == 0
    assert sorted(p.name for p in out_dir.iterdir()) == ["rapport.md", "rapport_figures"]
    markdown = (out_dir / "rapport.md").read_text(encoding="utf-8")
    assert markdown.startswith("<!-- page 1 -->\n\n## Rapport de démonstration\n")
    assert "اللغة العربية جميلة" in markdown
    assert "| Région | Pages |" in markdown
    assert "$$\nE = mc^2\n$$" in markdown
    assert "](rapport_figures/page-001-figure-01.png)" in markdown
    figure = out_dir / "rapport_figures" / "page-001-figure-01.png"
    with Image.open(figure) as crop:
        assert crop.format == "PNG"


def test_cli_explicit_markdown_path(tmp_path):
    image = tmp_path / "scan.png"
    write_image(image)
    md_path = tmp_path / "out" / "doc.md"

    assert main(["parse", str(image), "--markdown", str(md_path)]) == 0

    assert md_path.read_text(encoding="utf-8").startswith("<!-- page 1 -->")
    assert (tmp_path / "out" / "doc_figures" / "page-001-figure-01.png").exists()
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["doc.md", "doc_figures"]


def test_cli_markdown_rerun_removes_stale_figures_but_keeps_other_files(tmp_path):
    image = tmp_path / "scan.png"
    write_image(image)
    figures = tmp_path / "out" / "doc_figures"
    figures.mkdir(parents=True)
    (figures / "page-002-figure-01.png").write_bytes(b"stale figure from a previous run")
    (figures / "page-001-figure-07.png").write_bytes(b"stale figure from a previous run")
    (figures / "notes.txt").write_text("user file", encoding="utf-8")

    assert main(["parse", str(image), "--markdown", str(tmp_path / "out" / "doc.md")]) == 0

    assert sorted(p.name for p in figures.iterdir()) == ["notes.txt", "page-001-figure-01.png"]
    with Image.open(figures / "page-001-figure-01.png") as crop:
        assert crop.format == "PNG"


def extracted_pdf_text(path) -> str:
    pdf = pdfium.PdfDocument(path)
    return "\n".join(page.get_textpage().get_text_range() for page in pdf)


def test_cli_writes_searchable_pdf_with_logical_text_layer(tmp_path):
    image = tmp_path / "message.png"
    write_image(image, size=(600, 800))
    out_dir = tmp_path / "pdf"

    code = main(["parse", str(image), "--out-dir", str(out_dir), "--outputs", "pdf_searchable"])

    assert code == 0
    assert sorted(p.name for p in out_dir.iterdir()) == ["message.searchable.pdf"]
    text = extracted_pdf_text(out_dir / "message.searchable.pdf")
    assert "Rapport de démonstration" in text
    assert "اللغة العربية جميلة" in text
    assert text.index("Rapport de démonstration") < text.index("E = mc^2")
    assert pdfa_2b_problems((out_dir / "message.searchable.pdf").read_bytes()) != []


@pytest.mark.parametrize("explicit", [False, True])
def test_cli_selects_reflowed_pdf(tmp_path, explicit):
    image = tmp_path / "scan.png"
    write_image(image, size=(200, 280))
    out_dir = tmp_path / "out"
    if explicit:
        path = out_dir / "document.pdf"
        selection = ["--pdf-reflowed", str(path)]
    else:
        path = out_dir / "scan.reflowed.pdf"
        selection = ["--out-dir", str(out_dir), "--outputs", "pdf_reflowed"]

    assert main(["parse", str(image), *selection]) == 0

    assert list(out_dir.iterdir()) == [path]
    text = extracted_pdf_text(path)
    assert "Rapport de démonstration" in text
    assert "اللغة العربية جميلة" in text
    assert "Schéma de démonstration" in text


@pytest.mark.parametrize(("fmt", "dpi", "name"), [("PNG", 150, "a4-150.png"), ("JPEG", 200, "a4-200.jpg")])
def test_cli_searchable_pdf_page_has_the_scan_physical_size(tmp_path, fmt, dpi, name):
    image = tmp_path / name
    size = (round(8.27 * dpi), round(11.69 * dpi))  # A4 portrait
    buffer = io.BytesIO()
    Image.new("RGB", size, (245, 240, 230)).save(buffer, format=fmt, dpi=(dpi, dpi))
    image.write_bytes(buffer.getvalue())
    pdf_path = tmp_path / f"{name}.pdf"

    assert main(["parse", str(image), "--pdf-searchable", str(pdf_path)]) == 0

    page = pdfium.PdfDocument(pdf_path)[0]
    assert abs(page.get_width() - 595.4) < 1 and abs(page.get_height() - 841.7) < 1


def test_cli_dpi_option_sets_the_searchable_pdf_page_size_of_untagged_scans(tmp_path):
    image = tmp_path / "untagged.png"
    write_image(image, size=(1240, 1754))  # A4 at 150 dpi, no resolution metadata
    pdf_path = tmp_path / "out.pdf"

    assert main(["parse", str(image), "--pdf-searchable", str(pdf_path), "--dpi", "150"]) == 0

    page = pdfium.PdfDocument(pdf_path)[0]
    assert (round(page.get_width(), 1), round(page.get_height(), 1)) == (595.2, 841.9)


@pytest.mark.parametrize(
    ("dpi", "output"),
    [("0", "--pdf-searchable"), ("-3", "--pdf-searchable"), ("nan", "--pdf-searchable"), ("150", "--json")],
)
def test_cli_rejects_invalid_dpi_or_dpi_without_searchable_pdf(tmp_path, capsys, dpi, output):
    image = tmp_path / "scan.png"
    write_image(image)

    code = main(["parse", str(image), output, str(tmp_path / "out.file"), "--dpi", dpi])

    assert code == 2
    assert "--dpi" in capsys.readouterr().err
    assert not (tmp_path / "out.file").exists()


def test_cli_pdfa_flag_writes_pdfa_2b_searchable_pdf(tmp_path):
    image = tmp_path / "scan.png"
    write_image(image, size=(300, 400))
    pdf_path = tmp_path / "out" / "archive.pdf"

    assert main(["parse", str(image), "--pdf-searchable", str(pdf_path), "--pdfa"]) == 0

    assert pdfa_2b_problems(pdf_path.read_bytes()) == []


def test_cli_rejects_pdfa_without_searchable_pdf_output(tmp_path, capsys):
    image = tmp_path / "scan.png"
    write_image(image)

    code = main(["parse", str(image), "--out-dir", str(tmp_path / "o"), "--pdfa"])

    assert code == 2
    assert "--pdfa" in capsys.readouterr().err
    assert not (tmp_path / "o").exists()


def test_cli_handles_mislabeled_extension_and_rejects_unsupported_content(tmp_path, capsys):
    image = tmp_path / "actually-png.jpg"
    write_image(image)
    json_path = tmp_path / "document.json"
    assert main(["parse", str(image), "--json", str(json_path)]) == 0
    document = json.loads(json_path.read_text(encoding="utf-8"))
    assert document["source"]["mime"] == "image/png"
    assert any("extension" in warning for warning in document["warnings"])

    bogus = tmp_path / "fake.png"
    bogus.write_text("this is not an image", encoding="utf-8")
    code = main(["parse", str(bogus), "--json", str(tmp_path / "nope.json")])
    assert code != 0
    captured = capsys.readouterr()
    assert "JPEG, PNG" in captured.err


def cli_without(*packages: str) -> str:
    """A script that runs the CLI as if ``packages`` were not installed."""
    return f"""
import sys
from importlib.abc import MetaPathFinder

class BlockPackages(MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in {packages!r}:
            raise ModuleNotFoundError(f"No module named {{name!r}}", name=name)
        return None

sys.meta_path.insert(0, BlockPackages())
from ocrd_v2.cli import main
sys.exit(main(sys.argv[1:]))
"""


WITHOUT_API_EXTRA = cli_without(
    "fastapi", "starlette", "sqlalchemy", "alembic", "uvicorn", "dotenv", "redis", "h11",
    "boto3", "opentelemetry", "prometheus_client",
)


def test_library_and_parse_work_without_the_api_extra(tmp_path):
    image = tmp_path / "scan.png"
    write_image(image)

    result = subprocess.run(
        [sys.executable, "-c", WITHOUT_API_EXTRA, "parse", str(image), "--out-dir", str(tmp_path)],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "scan.json").exists()


@pytest.mark.parametrize(
    "command",
    [
        ["serve"],
        ["worker", "--role", "cpu"],
        ["db", "upgrade"],
        ["keys", "token"],
        ["keys", "create-admin"],
    ],
)
def test_service_commands_name_the_api_extra_when_it_is_missing(command):
    result = subprocess.run(
        [sys.executable, "-c", WITHOUT_API_EXTRA, *command], capture_output=True, text=True
    )

    assert result.returncode == 1
    assert "pip install 'ocrd-v2[api]'" in result.stderr
    assert "Traceback" not in result.stderr


WEB_EXTRA = (
    "starlette", "jinja2", "markupsafe", "python_multipart", "httpx2", "uvicorn", "dotenv",
    "opentelemetry", "prometheus_client",
)


@pytest.mark.parametrize(
    ("command", "missing"),
    [
        ("web", WEB_EXTRA),
        ("web", ("opentelemetry",)),
        ("web", ("prometheus_client",)),
        ("web", ("python_multipart", "multipart")),
        ("web", ("markupsafe",)),
        (
            "mcp",
            (
                "mcp", "starlette", "httpx2", "uvicorn", "dotenv", "opentelemetry",
                "prometheus_client",
            ),
        ),
        ("mcp", ("mcp",)),
        ("mcp", ("opentelemetry",)),
        ("mcp", ("prometheus_client",)),
    ],
)
def test_client_services_name_their_extra_when_it_is_missing(command, missing, tmp_path):
    env_file = tmp_path / ".env"
    env_file.touch()

    result = subprocess.run(
        [sys.executable, "-c", cli_without(*missing), command, "--env-file", str(env_file)],
        capture_output=True, text=True,
    )

    assert result.returncode == 1
    assert f"pip install 'ocrd-v2[{command}]'" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("command", "missing_setting", "other_extra"),
    [
        (
            "web",
            "OCRD_WEB_API_URL",
            ("fastapi", "sqlalchemy", "alembic", "redis", "h11", "boto3", "mcp"),
        ),
        ("serve", "OCRD_DATABASE_URL", ("jinja2", "python_multipart", "httpx2", "mcp")),
        # The MCP SDK itself needs python-multipart.
        (
            "mcp",
            "OCRD_MCP_API_URL",
            ("fastapi", "sqlalchemy", "alembic", "redis", "boto3", "jinja2"),
        ),
    ],
)
def test_each_service_starts_without_the_other_ones_packages(
    command, missing_setting, other_extra
):
    """Each gets as far as reading its settings, which are missing."""
    environ = {name: value for name, value in os.environ.items() if not name.startswith("OCRD_")}

    result = subprocess.run(
        [sys.executable, "-c", cli_without(*other_extra), command],
        capture_output=True, text=True, env=environ,
    )

    assert result.returncode == 1
    assert missing_setting in result.stderr
    assert "Traceback" not in result.stderr


def test_s3_storage_names_its_extra_when_it_is_missing():
    environ = os.environ | {
        "OCRD_DATABASE_URL": "sqlite://",
        "OCRD_REDIS_URL": "redis://unused.invalid",
        "OCRD_STORAGE_BACKEND": "s3",
        "OCRD_S3_BUCKET": "scans",
    }

    result = subprocess.run(
        [sys.executable, "-c", cli_without("boto3", "botocore"), "worker", "--role", "cpu"],
        capture_output=True, text=True, env=environ,
    )

    assert result.returncode == 1
    assert "pip install 'ocrd-v2[s3]'" in result.stderr
    assert "Traceback" not in result.stderr


def test_python_module_entrypoint_parses_image(tmp_path):
    image = tmp_path / "page.png"
    write_image(image)
    json_path = tmp_path / "page.json"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ocrd_v2",
            "parse",
            str(image),
            "--json",
            str(json_path),
        ],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert json_path.exists()
    validate_canonical_document(json.loads(json_path.read_text(encoding="utf-8")))
