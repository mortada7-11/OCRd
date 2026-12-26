"""DOC/DOCX ingestion through sandboxed LibreOffice.

Most tests drive the public parse seam with a stand-in ``soffice`` that follows
LibreOffice's command-line contract: it reads ``-env:UserInstallation``,
``--convert-to`` and ``--outdir`` and writes ``<input stem>.pdf`` there. Tests
marked ``needs_soffice`` run the real LibreOffice in bubblewrap when installed;
sandbox tests run when the sandbox tool can start on this host.
"""

import http.server
import io
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import uuid
import zipfile
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import pytest
from engine_spies import RecordingEngine

from ocrd_v2 import (
    EncryptedInputError,
    IngestLimits,
    InputLimitError,
    InvalidInputError,
    OfficeConversionError,
    OfficeConversionTimeoutError,
    OfficeConverter,
    OfficeConverterUnavailableError,
    UnsupportedInputError,
    parse_image_with_pages,
)
from ocrd_v2.cli import main
from ocrd_v2.office_ingest import profile_registry

TESTS = Path(__file__).resolve().parent
FIXTURES = TESTS / "fixtures" / "ingestion"  # rebuilt by tools/build_ingestion_fixtures.py
HOSTILE = FIXTURES / "hostile"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
WORD_MAIN_PART = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
OOR = "{http://openoffice.org/2001/registry}"
SYSTEM_PYTHON = Path("/usr/bin/python3")  # visible inside sandboxes, unlike a virtualenv
POSIX = pytest.mark.skipif(os.name != "posix", reason="runs stand-in executables via shebang")

FAKE_SOFFICE = textwrap.dedent(
    """
    import json, os, subprocess, sys, time
    from pathlib import Path
    from urllib.parse import urlparse
    from urllib.request import url2pathname

    MODE, RECORD, PDF, VERSION = {mode!r}, {record!r}, {pdf!r}, {version!r}
    args = sys.argv[1:]
    if "--version" in args:
        with open(RECORD + ".versions", "a", encoding="utf-8") as handle:
            handle.write(" ".join(args) + "\\n")
        print(VERSION)
        sys.exit(0)
    profile = Path(url2pathname(urlparse(
        next(a for a in args if a.startswith("-env:UserInstallation=")).split("=", 1)[1]
    ).path))
    out_dir = Path(args[args.index("--outdir") + 1])
    source = Path(args[-1])
    record = {{
        "args": args,
        "env": dict(os.environ),
        "profile": str(profile),
        "registry": (profile / "user" / "registrymodifications.xcu").read_text(encoding="utf-8"),
        "input": str(source),
        "input_size": source.stat().st_size,
    }}
    if MODE == "hang":  # a grandchild tagged with the record path, like soffice.bin
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", RECORD])
    with open(RECORD, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\\n")
    if MODE in ("pdf", "pdf-then-crash"):
        (out_dir / (source.stem + ".pdf")).write_bytes(Path(PDF).read_bytes())
    if MODE == "pdf-then-crash":
        sys.exit(134)
    elif MODE == "fail":
        sys.stderr.write(f"Error: source file could not be loaded: {{source}}\\n")
        sys.exit(1)
    elif MODE == "hang":
        time.sleep(60)
    elif MODE == "no-pdf":
        pass
    """
)


TESTED_VERSION = "LibreOffice 24.2.7.2 420(Build:2)"  # `soffice --version` on Ubuntu 24.04


def fake_soffice(
    tmp_path: Path, mode: str, pdf: Path | None = None, version: str = TESTED_VERSION
) -> tuple[Path, Path]:
    """Write a stand-in soffice script; returns (script, JSON-lines record of each conversion).

    ``--version`` prints ``version`` and is logged to ``<record>.versions`` instead.
    """
    script, record = tmp_path / f"fake-soffice-{mode}.py", tmp_path / f"record-{mode}.jsonl"
    script.write_text(
        FAKE_SOFFICE.format(mode=mode, record=str(record), pdf=str(pdf or ""), version=version),
        encoding="utf-8",
    )
    return script, record


def version_checks(record: Path) -> int:
    versions = Path(f"{record}.versions")
    return len(versions.read_text(encoding="utf-8").splitlines()) if versions.exists() else 0


def make_executable(path: Path, interpreter: str, body: str) -> Path:
    path.write_text(f"#!{interpreter}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def runs(record: Path) -> list[dict]:
    if not record.exists():
        return []
    return [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]


def converter_for(script: Path, **kwargs) -> OfficeConverter:
    return OfficeConverter(soffice=(sys.executable, str(script)), sandbox="external", **kwargs)


def zip_bytes(parts: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def content_types(main_type: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/word/document.xml" ContentType="{main_type}"/></Types>'
    )


def registry_values(xcu: str) -> dict[tuple[str, str], str]:
    root = ElementTree.fromstring(xcu)
    return {
        (item.get(OOR + "path"), prop.get(OOR + "name")): prop.findtext("value")
        for item in root.iter("item")
        for prop in item.iter("prop")
    }


def processes_with(marker: str) -> list[int]:
    """Live (non-zombie) process IDs whose command line contains ``marker``."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes()
            state = (entry / "stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            continue
        if marker.encode() in cmdline and state != "Z":
            found.append(int(entry.name))
    return found


def wait_until_gone(marker: str, seconds: float = 5) -> list[int]:
    deadline = time.monotonic() + seconds
    while (alive := processes_with(marker)) and time.monotonic() < deadline:
        time.sleep(0.05)
    return alive


# --- Conversion contract with a stand-in soffice ------------------------------------


def test_docx_is_converted_to_pdf_and_parsed_like_a_pdf(tmp_path):
    script, _ = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")
    engine = RecordingEngine()

    parsed = parse_image_with_pages(
        FIXTURES / "office-fr-ar.docx", engine=engine, office_converter=converter_for(script)
    )

    document = parsed.document
    assert document.source.mime == DOCX_MIME
    assert document.source.name == "office-fr-ar.docx"
    assert document.source.size_bytes == (FIXTURES / "office-fr-ar.docx").stat().st_size
    assert engine.seen_pages == []  # the converted PDF's native text needs no OCR
    assert document.engine.name == "pdfium"
    assert document.pages[0].blocks[0].text == "Rapport trimestriel"
    assert document.engine.config["office_conversion"] == {
        "converter": "libreoffice",
        "producer": "WeasyPrint 69.0",  # the stand-in returns the WeasyPrint fixture PDF
    }


def test_libreoffice_runs_headless_in_a_private_job_directory_without_service_secrets(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OCRD_VLLM_API_KEY", "service-secret")
    script, record = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")
    converter = converter_for(script)

    for _ in range(2):
        parse_image_with_pages(FIXTURES / "office-fr-ar.docx", office_converter=converter)

    first, second = runs(record)
    assert first["profile"] != second["profile"]
    for run in (first, second):
        args = run["args"]
        assert "--headless" in args
        assert args[args.index("--convert-to") + 1].startswith("pdf")
        job_dir = Path(run["input"]).parent
        assert Path(run["input"]).name == "input.docx"  # never the uploaded filename
        assert run["input_size"] == (FIXTURES / "office-fr-ar.docx").stat().st_size
        assert Path(run["profile"]).is_relative_to(job_dir)
        assert Path(run["env"]["HOME"]).is_relative_to(job_dir)
        assert Path(run["env"]["TMPDIR"]).is_relative_to(job_dir)
        assert "OCRD_VLLM_API_KEY" not in run["env"]
        assert not job_dir.exists()  # removed after the conversion


def test_each_job_profile_disables_macros_vba_and_link_loading(tmp_path):
    script, record = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")

    parse_image_with_pages(FIXTURES / "office-fr-ar.docx", office_converter=converter_for(script))

    scripting = "/org.openoffice.Office.Common/Security/Scripting"
    update = "/org.openoffice.Office.Writer/Content/Update"
    vba = "/org.openoffice.Office.Writer/Filter/Import/VBA"
    expected = {
        (scripting, "DisableMacrosExecution"): "true",
        (scripting, "MacroSecurityLevel"): "3",  # highest
        (scripting, "BlockUntrustedRefererLinks"): "true",
        (scripting, "DisableActiveContent"): "true",
        (vba, "Load"): "false",
        (vba, "Executable"): "false",
        (update, "Link"): "2",  # never
        (update, "Field"): "false",
    }
    (run,) = runs(record)
    values = registry_values(run["registry"])
    assert {key: values.get(key) for key in expected} == expected


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs Linux /proc")
def test_conversion_timeout_stops_libreoffice_and_its_children(tmp_path):
    script, record = fake_soffice(tmp_path, "hang")
    started = time.monotonic()

    with pytest.raises(OfficeConversionTimeoutError, match=r"timed out after 1 s.*OCRD_SOFFICE_TIMEOUT"):
        parse_image_with_pages(
            FIXTURES / "office-fr-ar.docx", office_converter=converter_for(script, timeout=1)
        )

    assert time.monotonic() - started < 15
    (run,) = runs(record)
    assert not Path(run["input"]).parent.exists()
    assert wait_until_gone(str(record)) == []


def test_libreoffice_failure_reports_exit_code_and_its_message_without_temp_paths(tmp_path):
    script, _ = fake_soffice(tmp_path, "fail")

    with pytest.raises(OfficeConversionError) as caught:
        parse_image_with_pages(FIXTURES / "office-fr-ar.docx", office_converter=converter_for(script))

    message = str(caught.value)
    assert "could not convert the DOCX document" in message
    assert "exit code 1" in message
    assert "corrupt, password-protected" in message
    assert f"Error: source file could not be loaded: <job>{os.sep}input.docx" in message
    assert "ocrd-office-" not in message


def test_libreoffice_exiting_cleanly_without_a_pdf_is_a_conversion_error(tmp_path):
    script, _ = fake_soffice(tmp_path, "no-pdf")

    with pytest.raises(OfficeConversionError, match="DOC document.*exit code 0, no PDF written"):
        parse_image_with_pages(FIXTURES / "office-mixed.doc", office_converter=converter_for(script))


def test_missing_libreoffice_is_an_operator_error():
    converter = OfficeConverter(soffice="ocrd-no-such-soffice", sandbox="external")

    with pytest.raises(OfficeConverterUnavailableError, match="not found.*OCRD_SOFFICE_PATH"):
        parse_image_with_pages(FIXTURES / "office-fr-ar.docx", office_converter=converter)


@POSIX
def test_default_sandbox_is_bubblewrap_and_never_falls_back_silently(tmp_path, monkeypatch):
    script, record = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")
    tools = tmp_path / "bin"
    tools.mkdir()
    make_executable(tools / "unshare", "/bin/sh", "exec \"$@\"\n")  # present, but not a sandbox mode
    monkeypatch.setenv("PATH", str(tools))
    converter = OfficeConverter(soffice=(sys.executable, str(script)))

    with pytest.raises(OfficeConverterUnavailableError, match="bwrap was not found.*OCRD_OFFICE_SANDBOX=external"):
        parse_image_with_pages(FIXTURES / "office-fr-ar.docx", office_converter=converter)

    assert runs(record) == []
    assert version_checks(record) == 0


@POSIX
def test_a_sandbox_that_cannot_start_is_an_operator_error_not_a_bad_document(tmp_path, monkeypatch):
    script, _ = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")
    tools = tmp_path / "bin"
    tools.mkdir()
    # bubblewrap's message when unprivileged user namespaces are forbidden.
    make_executable(
        tools / "bwrap", "/bin/sh",
        'echo "bwrap: setting up uid map: Permission denied" >&2\nexit 1\n',
    )
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    converter = OfficeConverter(soffice=(sys.executable, str(script)), sandbox="bwrap")

    with pytest.raises(OfficeConverterUnavailableError, match="bwrap sandbox.*could not start.*uid map"):
        parse_image_with_pages(FIXTURES / "office-fr-ar.docx", office_converter=converter)


def test_converter_settings_come_from_the_environment():
    converter = OfficeConverter.from_env(
        {
            "OCRD_SOFFICE_PATH": "/opt/libreoffice/program/soffice",
            "OCRD_SOFFICE_TIMEOUT": "45",
            "OCRD_OFFICE_SANDBOX": "external",
            "OCRD_SOFFICE_MAX_MEMORY_BYTES": "3000000000",
            "OCRD_SOFFICE_MAX_PDF_BYTES": "100000000",
            "OCRD_SOFFICE_WORKSPACE_BYTES": "500_000_000",
        }
    )

    assert converter == OfficeConverter(
        soffice="/opt/libreoffice/program/soffice",
        timeout=45.0,
        sandbox="external",
        max_memory_bytes=3_000_000_000,
        max_pdf_bytes=100_000_000,
        workspace_bytes=500_000_000,
    )
    assert OfficeConverter.from_env({}) == OfficeConverter(
        soffice="soffice",
        timeout=120.0,
        sandbox="auto",
        max_memory_bytes=2 << 30,
        max_pdf_bytes=512 << 20,
        workspace_bytes=1 << 30,
    )


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({"OCRD_SOFFICE_TIMEOUT": "soon"}, "OCRD_SOFFICE_TIMEOUT must be a number"),
        ({"OCRD_SOFFICE_TIMEOUT": "0"}, "timeout must be positive"),
        ({"OCRD_OFFICE_SANDBOX": "docker"}, "unknown LibreOffice sandbox 'docker'"),
        # Removed: it could not hide the host filesystem.
        ({"OCRD_OFFICE_SANDBOX": "unshare"}, "unknown LibreOffice sandbox 'unshare'.*auto, bwrap, external"),
        ({"OCRD_SOFFICE_MAX_MEMORY_BYTES": "2G"}, "OCRD_SOFFICE_MAX_MEMORY_BYTES must be a whole number"),
        ({"OCRD_SOFFICE_WORKSPACE_BYTES": "-1"}, "workspace_bytes must be positive"),
    ],
)
def test_invalid_converter_settings_are_operator_errors(environ, message):
    with pytest.raises(OfficeConverterUnavailableError, match=message):
        OfficeConverter.from_env(environ)


@pytest.mark.parametrize(
    ("version", "message"),
    [
        ("LibreOffice 24.2.6.2 420(Build:2)", r"LibreOffice 24\.2\.6\.2 is older than the minimum supported 24\.2\.7"),
        ("LibreOffice 7.6.7.2 60(Build:2)", r"LibreOffice 7\.6\.7\.2 is older than the minimum supported 24\.2\.7"),
        ("Collabora Office 24.04.12.3", "could not determine the LibreOffice version.*Collabora Office"),
    ],
    ids=["previous-patch-release", "7.6", "unrecognized"],
)
def test_libreoffice_below_the_minimum_version_is_refused_before_converting(tmp_path, version, message):
    script, record = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf", version=version)

    with pytest.raises(OfficeConverterUnavailableError, match=message):
        parse_image_with_pages(FIXTURES / "office-fr-ar.docx", office_converter=converter_for(script))

    assert runs(record) == []


def test_libreoffice_version_is_checked_once_per_soffice_command_and_sandbox(tmp_path):
    script, record = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")
    converter = converter_for(script)

    assert converter.version() == "24.2.7.2"
    parse_image_with_pages(FIXTURES / "office-fr-ar.docx", office_converter=converter)
    # A new converter with the same command and sandbox, as from_env() makes per document.
    parse_image_with_pages(FIXTURES / "office-fr-ar.docx", office_converter=converter_for(script))

    assert len(runs(record)) == 2
    assert version_checks(record) == 1


@pytest.mark.parametrize(
    ("output", "version"),
    [
        ("LibreOffice 24.2.7.2 420(Build:2)", "24.2.7.2"),
        ("LibreOffice 26.8.1.2 30(Build:2)", "26.8.1.2"),
        ("LibreOfficeDev 27.2.0.0.alpha0+ 5a1b(Build:0)", "27.2.0.0"),
    ],
)
def test_supported_libreoffice_versions_are_accepted(tmp_path, output, version):
    script, _ = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf", version=output)

    assert converter_for(script).version() == version


def test_converted_pdf_over_the_size_limit_is_rejected_before_it_is_read(tmp_path):
    pdf = FIXTURES / "born-digital-fr-ar.pdf"
    script, _ = fake_soffice(tmp_path, "pdf", pdf)
    converter = converter_for(script, max_pdf_bytes=pdf.stat().st_size - 1)

    with pytest.raises(InputLimitError, match="OCRD_SOFFICE_MAX_PDF_BYTES") as caught:
        parse_image_with_pages(FIXTURES / "office-fr-ar.docx", office_converter=converter)

    assert caught.value.code == "converted_pdf_too_large"


def test_crashed_conversion_is_a_conversion_error_even_with_a_large_partial_pdf(tmp_path):
    pdf = FIXTURES / "born-digital-fr-ar.pdf"
    script, _ = fake_soffice(tmp_path, "pdf-then-crash", pdf)
    converter = converter_for(script, max_pdf_bytes=pdf.stat().st_size - 1)

    with pytest.raises(OfficeConversionError, match=r"exit code 134\)") as caught:
        parse_image_with_pages(FIXTURES / "office-fr-ar.docx", office_converter=converter)

    assert not isinstance(caught.value, InputLimitError)


def test_converted_pdf_with_too_many_pages_is_rejected_before_rendering(tmp_path):
    script, _ = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")  # two pages
    engine = RecordingEngine()

    with pytest.raises(InputLimitError) as caught:
        parse_image_with_pages(
            FIXTURES / "office-fr-ar.docx",
            engine=engine,
            office_converter=converter_for(script),
            limits=IngestLimits(max_pages=1),
        )

    assert caught.value.code == "too_many_pages"
    assert engine.seen_pages == []


@POSIX
def test_cli_reports_a_failed_conversion(tmp_path, monkeypatch, capsys):
    script, _ = fake_soffice(tmp_path, "fail")
    make_executable(script, sys.executable, script.read_text(encoding="utf-8"))
    monkeypatch.setenv("OCRD_SOFFICE_PATH", str(script))
    monkeypatch.setenv("OCRD_OFFICE_SANDBOX", "external")

    code = main(["parse", str(FIXTURES / "office-fr-ar.docx"), "--out-dir", str(tmp_path / "out")])

    assert code == 1
    assert "LibreOffice could not convert the DOCX document" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


# --- Sniffing ---------------------------------------------------------------------------


def test_word_documents_are_identified_by_content_not_extension(tmp_path):
    script, record = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")
    docx = tmp_path / "report.pdf"
    docx.write_bytes((FIXTURES / "office-fr-ar.docx").read_bytes())
    doc = tmp_path / "scan.docx"
    doc.write_bytes((FIXTURES / "office-mixed.doc").read_bytes())

    as_docx = parse_image_with_pages(docx, office_converter=converter_for(script)).document
    as_doc = parse_image_with_pages(doc, office_converter=converter_for(script)).document

    assert as_docx.source.mime == DOCX_MIME
    assert as_docx.warnings == [f"filename extension .pdf suggests application/pdf but content is {DOCX_MIME}"]
    assert as_doc.source.mime == "application/msword"
    assert as_doc.warnings == [f"filename extension .docx suggests {DOCX_MIME} but content is application/msword"]
    assert [Path(run["input"]).name for run in runs(record)] == ["input.docx", "input.doc"]


@pytest.mark.parametrize(
    ("content", "label"),
    [
        (
            zip_bytes({"[Content_Types].xml": content_types(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml")}),
            "ZIP-based document that is not a Word DOCX file",
        ),
        (
            zip_bytes({"[Content_Types].xml": content_types(
                "application/vnd.ms-word.document.macroEnabled.main+xml")}),
            "macro-enabled Office document",
        ),
        (zip_bytes({"notes.txt": "hello"}), "ZIP archive"),
        ((HOSTILE / "workbook.xls").read_bytes(), "OLE2 compound file that is not a Word DOC file"),
        # The old byte-search sniffing took this for a DOC.
        (
            (HOSTILE / "nested-word-document.xls").read_bytes(),
            "OLE2 compound file that is not a Word DOC file",
        ),
    ],
    ids=["xlsx", "docm", "plain-zip", "ole2-workbook", "ole2-nested-word-document"],
)
def test_other_office_containers_are_rejected_before_conversion(tmp_path, content, label):
    script, record = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")
    path = tmp_path / "upload.docx"
    path.write_bytes(content)

    with pytest.raises(UnsupportedInputError) as caught:
        parse_image_with_pages(path, office_converter=converter_for(script))

    assert f"({label}" in str(caught.value)
    assert "PDF, DOC, or DOCX" in str(caught.value)
    assert runs(record) == []


@pytest.mark.parametrize("name", ["password.doc", "password.docx"])
def test_password_protected_word_documents_are_rejected_before_conversion(tmp_path, name):
    script, record = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")

    with pytest.raises(EncryptedInputError, match="password-protected.*remove the password and upload it again") as caught:
        parse_image_with_pages(HOSTILE / name, office_converter=converter_for(script))

    assert caught.value.code == "encrypted_input"
    assert runs(record) == []


def test_doc_whose_text_names_an_encryption_stream_is_still_a_doc(tmp_path):
    # The old byte-search sniffing rejected this as password-protected.
    script, record = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")

    document = parse_image_with_pages(
        HOSTILE / "mentions-encrypted-package.doc", office_converter=converter_for(script)
    ).document

    assert document.source.mime == "application/msword"
    assert len(runs(record)) == 1


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\xff" * 2000, "OLE2.*corrupt"),
        ((FIXTURES / "office-mixed.doc").read_bytes()[:3000], "OLE2.*corrupt"),
        ((FIXTURES / "office-fr-ar.docx").read_bytes()[:600], "ZIP.*corrupt or truncated"),
    ],
    ids=["ole2-garbage", "truncated-doc", "truncated-docx"],
)
def test_corrupt_word_containers_are_invalid_input(tmp_path, content, message):
    script, record = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")
    path = tmp_path / "upload.doc"
    path.write_bytes(content)

    with pytest.raises(InvalidInputError, match=message):
        parse_image_with_pages(path, office_converter=converter_for(script))

    assert runs(record) == []


def docx_with_parts(parts: dict[str, bytes], *, compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    """A Word DOCX package with ``parts`` added beside its content types."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        archive.writestr("[Content_Types].xml", content_types(WORD_MAIN_PART))
        for name, content in parts.items():
            archive.writestr(name, content)
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("content", "limits", "code"),
    [
        (
            docx_with_parts({f"word/media/{n}.png": b"x" for n in range(20)}),
            IngestLimits(max_zip_entries=20),
            "zip_too_many_entries",
        ),
        (
            docx_with_parts({"word/media/a.bin": bytes(600), "word/media/b.bin": bytes(600)}, compression=zipfile.ZIP_STORED),
            IngestLimits(max_zip_uncompressed_bytes=1000),
            "zip_too_large",
        ),
        (
            docx_with_parts({"word/media/zeros.bin": bytes(2 << 20)}),  # about 1000:1
            IngestLimits(),
            "zip_ratio_too_high",
        ),
        (
            docx_with_parts({"word/document.xml": b"<w:document/>".ljust(5000)}, compression=zipfile.ZIP_STORED),
            IngestLimits(max_xml_part_bytes=4999),
            "xml_part_too_large",
        ),
    ],
    ids=["entries", "total-size", "compression-ratio", "xml-part"],
)
def test_docx_expansion_limits_are_enforced_before_conversion(tmp_path, content, limits, code):
    script, record = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")
    path = tmp_path / "upload.docx"
    path.write_bytes(content)

    with pytest.raises(InputLimitError) as caught:
        parse_image_with_pages(path, office_converter=converter_for(script), limits=limits)

    assert caught.value.code == code
    assert runs(record) == []


def test_docx_with_a_huge_central_directory_is_rejected_before_it_is_parsed(tmp_path):
    # An end-of-central-directory record declaring a 2 GiB directory of 10 million entries.
    content = docx_with_parts({})
    eocd = content.rindex(b"PK\x05\x06")
    forged = (
        content[: eocd + 8]
        + (10_000_000 & 0xFFFF).to_bytes(2, "little") * 2
        + (2 << 30).to_bytes(4, "little")
        + content[eocd + 16 :]
    )
    script, record = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")
    path = tmp_path / "upload.docx"
    path.write_bytes(forged)

    with pytest.raises(InputLimitError) as caught:
        parse_image_with_pages(path, office_converter=converter_for(script))

    assert caught.value.code == "zip_too_many_entries"
    assert runs(record) == []


def with_zip64_end_records(content: bytes, entries: int, *, markers: bool = False) -> bytes:
    """``content`` with ZIP64 end records declaring ``entries`` inserted before its classic one.

    With ``markers``, the classic record defers to the ZIP64 one, as in a real ZIP64 file.
    """
    eocd = content.rindex(b"PK\x05\x06")
    directory = content[eocd + 12 : eocd + 20]  # size and offset, 4 bytes each
    record = (
        b"PK\x06\x06" + (44).to_bytes(8, "little") + (45).to_bytes(2, "little") * 2 + bytes(8)
        + entries.to_bytes(8, "little") * 2 + directory[:4] + bytes(4) + directory[4:] + bytes(4)
    )
    locator = b"PK\x06\x07" + bytes(4) + eocd.to_bytes(8, "little") + (1).to_bytes(4, "little")
    classic = content[eocd:]
    if markers:
        classic = classic[:8] + b"\xff" * 12 + classic[20:]
    return content[:eocd] + record + locator + classic


def test_docx_with_genuine_zip64_end_records_is_accepted(tmp_path):
    script, record = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")
    path = tmp_path / "upload.docx"
    path.write_bytes(with_zip64_end_records(docx_with_parts({"word/document.xml": b"<w:document/>"}), 2, markers=True))

    assert parse_image_with_pages(path, office_converter=converter_for(script)).document.source.mime == DOCX_MIME
    assert len(runs(record)) == 1


def test_docx_whose_zip64_record_declares_millions_of_entries_is_rejected_before_it_is_parsed(tmp_path):
    # The classic end record is honest; the ZIP64 record, which zipfile prefers, is not.
    forged = with_zip64_end_records(docx_with_parts({}), 5_000_000)
    script, record_log = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")
    path = tmp_path / "upload.docx"
    path.write_bytes(forged)

    with pytest.raises(InputLimitError) as caught:
        parse_image_with_pages(path, office_converter=converter_for(script))

    assert caught.value.code == "zip_too_many_entries"
    assert "5,000,000 entries" in str(caught.value)
    assert runs(record_log) == []


def test_xml_part_cap_applies_to_parts_declared_xml_whatever_their_name(tmp_path):
    types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        f'<Override PartName="/word/document.dat" ContentType="{WORD_MAIN_PART}"/></Types>'
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("[Content_Types].xml", types)
        archive.writestr("word/document.dat", b"<w:document/>".ljust(5000))
    script, record = fake_soffice(tmp_path, "pdf", FIXTURES / "born-digital-fr-ar.pdf")
    path = tmp_path / "upload.docx"
    path.write_bytes(buffer.getvalue())

    with pytest.raises(InputLimitError) as caught:
        parse_image_with_pages(path, office_converter=converter_for(script), limits=IngestLimits(max_xml_part_bytes=4999))

    assert caught.value.code == "xml_part_too_large"
    assert runs(record) == []


# --- Real sandboxes ---------------------------------------------------------------------


def standin(body: str, version: str = TESTED_VERSION) -> tuple[str, ...]:
    """A system-Python soffice stand-in that answers ``--version`` like LibreOffice.

    For a conversion it runs ``body``, which can use ``args`` and ``out`` (the PDF
    path LibreOffice would write).
    """
    preamble = textwrap.dedent(
        f"""
        import sys
        from pathlib import Path
        args = sys.argv[1:]
        if "--version" in args:
            print({version!r})
            sys.exit(0)
        out = Path(args[args.index("--outdir") + 1]) / (Path(args[-1]).stem + ".pdf")
        """
    )
    return (str(SYSTEM_PYTHON), "-I", "-c", preamble + textwrap.dedent(body))


def standin_report(sandbox: str, body: str, **settings) -> object:
    """Run a stand-in whose ``body`` stores a JSON-serializable ``report``; return the report."""
    converter = OfficeConverter(
        soffice=standin(body + "\nout.write_bytes(b'%PDF-' + __import__('json').dumps(report).encode())\n"),
        sandbox=sandbox,
        **settings,
    )
    return json.loads(converter.convert(b"input", DOCX_MIME).pdf[len(b"%PDF-") :])


def sandbox_starts(sandbox: str) -> bool:
    """Whether ``sandbox`` is installed and can create its namespaces on this host."""
    if shutil.which(sandbox) is None or not SYSTEM_PYTHON.exists():
        return False
    converter = OfficeConverter(soffice=standin("out.write_bytes(b'%PDF-')"), sandbox=sandbox)
    try:
        converter.convert(b"probe", DOCX_MIME)
    except OfficeConverterUnavailableError:
        return False
    return True


needs_bwrap = pytest.mark.skipif(
    not sandbox_starts("bwrap"), reason="bubblewrap is not available or cannot start here"
)
LINUX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prlimit is Linux-only")


@pytest.fixture
def request_log():
    """A local HTTP server; yields (base URL, list of requested paths)."""
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 (http.server API)
            hits.append(self.path)
            self.send_response(404)
            self.end_headers()

        def log_message(self, *args) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", hits
    server.shutdown()
    server.server_close()


# Stands in for soffice inside the sandbox: writes a PDF only if it can neither reach
# the host network nor see the test process (the service, whose environment holds secrets).
SANDBOX_PROBE = """
import os, socket
try:
    socket.create_connection(("127.0.0.1", {port}), timeout=3).close()
except OSError:
    pass
else:
    sys.exit("reached the host network")
try:
    service = open("/proc/{host_pid}/cmdline", "rb").read()
except OSError:
    service = b""
if service == {host_cmdline!r}:  # the sandbox's own PIDs can reuse the number
    sys.exit("can see the service process")
out.write_bytes(b"%PDF-1.4 isolated")
"""


@needs_bwrap
def test_sandbox_gives_the_converter_no_network_and_no_view_of_the_service(request_log):
    base_url, hits = request_log
    probe = SANDBOX_PROBE.format(
        port=int(base_url.rsplit(":", 1)[1]),
        host_pid=os.getpid(),
        host_cmdline=Path(f"/proc/{os.getpid()}/cmdline").read_bytes(),
    )
    converter = OfficeConverter(soffice=standin(probe), sandbox="bwrap")

    conversion = converter.convert((FIXTURES / "office-fr-ar.docx").read_bytes(), DOCX_MIME)

    assert conversion.pdf == b"%PDF-1.4 isolated"
    assert hits == []


@needs_bwrap
def test_timeout_kills_everything_inside_the_sandbox():
    marker = f"ocrd-hang-{uuid.uuid4().hex}"
    hang = f"""
import subprocess, time
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", {marker!r}])
time.sleep(60)
"""
    converter = OfficeConverter(soffice=standin(hang), sandbox="bwrap", timeout=2)
    started = time.monotonic()

    with pytest.raises(OfficeConversionTimeoutError):
        converter.convert(b"input", DOCX_MIME)

    assert time.monotonic() - started < 20
    assert wait_until_gone(marker) == []


# Read-only host paths LibreOffice needs, found by converting the office fixtures.
ALLOWED_ROOT = {"usr", "bin", "sbin", "lib", "lib32", "lib64", "libx32", "etc", "var", "dev", "proc"}
ALLOWED_IN = {
    "/etc": {"fonts", "ld.so.cache", "libreoffice"},
    "/var": {"cache"},
    "/var/cache": {"fontconfig"},
}
# Mount points bubblewrap's --dev and --proc create, with their file system types.
SANDBOX_DEVICES = {f"/dev/{name}" for name in ("null", "zero", "full", "random", "urandom", "tty")}
# When these are writable (e.g. running as root), --proc re-mounts them read-only.
SANDBOX_PROC_COVERS = {f"/proc/{name}" for name in ("sys", "sysrq-trigger", "irq", "bus")}
ALLOWED_MOUNTS = {"/etc/fonts", "/etc/ld.so.cache", "/etc/libreoffice", "/var/cache/fontconfig", "/dev/pts"}
LISTING = """
import os
job = os.getcwd()
report = {"job": job, "listing": {}, "mounts": {}}
for directory in ["/", "/etc", "/var", "/var/cache", os.path.dirname(job)]:
    try:
        report["listing"][directory] = sorted(os.listdir(directory))
    except FileNotFoundError:
        report["listing"][directory] = []
for line in open("/proc/self/mountinfo"):
    left, right = line.split(" - ", 1)
    report["mounts"][left.split()[4]] = right.split()[0]
"""


def mount_points(mountinfo: str) -> set[str]:
    return {line.split()[4] for line in mountinfo.splitlines()}


def check_sandbox_mounts(report: dict, *extra: str) -> None:
    """Every mount inside the sandbox is allowlisted, or one of ``extra`` (host paths)."""
    job = report["job"]
    mounts = report["mounts"]
    # A recursive bind of /usr brings the host's own mounts below it, and nothing else.
    host_usr = {m for m in mount_points(Path("/proc/self/mountinfo").read_text()) if m == "/usr" or m.startswith("/usr/")}
    allowed = ALLOWED_MOUNTS | SANDBOX_DEVICES | SANDBOX_PROC_COVERS | host_usr | {"/", "/usr", "/dev", "/proc", job, f"{job}/.seed", f"{job}/.export", *extra}
    assert set(mounts) - allowed == set()
    # Fresh file systems, not the host's: --dev, not --dev-bind; a private /proc; a tmpfs job directory.
    assert {path: mounts[path] for path in ("/", "/dev", "/proc", job)} == {
        "/": "tmpfs", "/dev": "tmpfs", "/proc": "proc", job: "tmpfs"
    }


@needs_bwrap
def test_bubblewrap_exposes_only_allowlisted_host_paths():
    report = standin_report("bwrap", LISTING)

    job = Path(report["job"])
    listing = report["listing"]
    assert set(listing["/"]) <= ALLOWED_ROOT | {job.parts[1]}  # plus the job directory's root
    for directory, allowed in ALLOWED_IN.items():
        assert set(listing[directory]) <= allowed, directory
    assert listing[str(job.parent)] == [job.name]  # no other jobs, no other temporary files
    check_sandbox_mounts(report)


@needs_bwrap
def test_bubblewrap_exposes_a_libreoffice_installed_outside_usr_and_nothing_beside_it(tmp_path):
    install = tmp_path / "libreoffice"
    (install / "program").mkdir(parents=True)
    soffice = install / "program" / "soffice"
    shutil.copy2(SYSTEM_PYTHON, soffice)  # a Python outside /usr stands in for soffice
    beside = tmp_path / "beside-the-install"
    beside.touch()
    body = LISTING + f"report['beside'] = os.path.exists({str(beside)!r})\n"
    command = standin(body + "out.write_bytes(b'%PDF-' + __import__('json').dumps(report).encode())\n")

    converter = OfficeConverter(soffice=(str(soffice), *command[1:]), sandbox="bwrap")
    report = json.loads(converter.convert(b"input", DOCX_MIME).pdf[len(b"%PDF-") :])

    check_sandbox_mounts(report, str(install))
    assert report["beside"] is False


LIMITS = """
import resource
report = {
    name: resource.getrlimit(getattr(resource, name))
    for name in ("RLIMIT_CPU", "RLIMIT_AS", "RLIMIT_FSIZE")
}
"""


@LINUX
@pytest.mark.parametrize("sandbox", ["bwrap", "external"])
def test_converter_runs_under_cpu_memory_and_file_size_limits(sandbox):
    if sandbox == "bwrap" and not sandbox_starts("bwrap"):
        pytest.skip("bubblewrap is not available or cannot start here")
    if not SYSTEM_PYTHON.exists():
        pytest.skip("needs /usr/bin/python3")

    report = standin_report(
        sandbox, LIMITS, timeout=29.5, max_memory_bytes=1 << 30, workspace_bytes=64 << 20
    )

    assert report == {
        "RLIMIT_CPU": [30, 30],  # the timeout, rounded up to whole seconds
        "RLIMIT_AS": [1 << 30, 1 << 30],
        "RLIMIT_FSIZE": [64 << 20, 64 << 20],
    }


WORKSPACE = """
import errno, os
stat = os.statvfs(".")
try:
    with open("filler", "wb") as handle:
        handle.write(bytes(2 << 20))
    filled = "wrote 2 MiB"
except OSError as exc:
    filled = errno.errorcode[exc.errno]
finally:
    os.remove("filler")
report = {"size": stat.f_blocks * stat.f_frsize, "filler": filled}
"""


@needs_bwrap
def test_bubblewrap_job_directory_is_a_size_capped_tmpfs():
    report = standin_report("bwrap", WORKSPACE, workspace_bytes=1 << 20)

    assert report == {"size": 1 << 20, "filler": "ENOSPC"}


@needs_bwrap
def test_oversized_pdf_is_still_rejected_when_only_part_of_it_leaves_the_sandbox():
    # Only max_pdf_bytes + 1 bytes are copied to the host; that is enough to see the excess.
    oversized = "out.write_bytes(b'%PDF-' + bytes(50_000))"
    converter = OfficeConverter(soffice=standin(oversized), sandbox="bwrap", max_pdf_bytes=1000)

    with pytest.raises(InputLimitError, match="more than 1000 bytes") as caught:
        converter.convert(b"input", DOCX_MIME)

    assert caught.value.code == "converted_pdf_too_large"


@needs_bwrap
def test_libreoffice_version_is_read_inside_the_sandbox(tmp_path):
    host_only = tmp_path / "visible-only-on-the-host"
    host_only.touch()
    # Reports a release below the minimum wherever the host's files are visible.
    script = (
        f"import os; print('LibreOffice 7.6.7.2' if os.path.exists({str(host_only)!r})"
        " else 'LibreOffice 24.2.7.2')"
    )
    converter = OfficeConverter(soffice=(str(SYSTEM_PYTHON), "-I", "-c", script), sandbox="bwrap")

    assert converter.version() == "24.2.7.2"


@needs_bwrap
def test_old_libreoffice_is_refused_by_the_check_inside_the_sandbox():
    converter = OfficeConverter(
        soffice=standin("out.write_bytes(b'%PDF-')", version="LibreOffice 7.6.7.2 60(Build:2)"),
        sandbox="bwrap",
    )

    with pytest.raises(OfficeConverterUnavailableError, match=r"7\.6\.7\.2 is older than the minimum"):
        converter.convert(b"input", DOCX_MIME)


needs_soffice = pytest.mark.skipif(
    shutil.which("soffice") is None or not sandbox_starts("bwrap"),
    reason="needs LibreOffice (soffice) and a working bubblewrap",
)


@needs_soffice
def test_real_libreoffice_reports_its_version_from_inside_the_sandbox():
    # The check is that `soffice --version` runs with only the allowlisted host paths
    # and its output parses; version() raises otherwise.
    assert re.fullmatch(r"\d+\.\d+\.\d+(\.\d+)*", OfficeConverter().version())


@needs_soffice
def test_born_digital_docx_uses_native_french_and_arabic_text_without_ocr():
    engine = RecordingEngine()

    parsed = parse_image_with_pages(
        FIXTURES / "office-fr-ar.docx", engine=engine, office_converter=OfficeConverter()
    )

    assert engine.seen_pages == []
    document = parsed.document
    assert document.engine.name == "pdfium"
    assert document.engine.config["office_conversion"]["producer"].startswith("LibreOffice")
    assert [[block.text for block in page.blocks] for page in document.pages] == [
        [
            "Rapport trimestriel",
            "Les résultats du trimestre sont présentés ci-dessous.",
            "Élément clé : la qualité de la reconnaissance.",
        ],
        ["التقرير الفصلي", "تعرض النتائج أدناه بالتفصيل"],  # logical order, not reversed
    ]


@needs_soffice
def test_scanned_docx_page_goes_through_ocr_at_page_resolution():
    engine = RecordingEngine()

    parsed = parse_image_with_pages(
        FIXTURES / "office-scan.docx", engine=engine, office_converter=OfficeConverter()
    )

    assert engine.seen_pages == [0]
    (page,) = parsed.document.pages
    assert (page.width, page.height) == (1241, 1754)  # A4 rendered at 150 dpi
    assert page.blocks[0].id == "p0-b0"
    assert parsed.document.engine.name == "fixture"
    assert parsed.document.overlay_engine is not None


@needs_soffice
def test_legacy_doc_sends_its_scanned_page_to_ocr_and_keeps_native_text():
    engine = RecordingEngine()

    parsed = parse_image_with_pages(
        FIXTURES / "office-mixed.doc", engine=engine, office_converter=OfficeConverter()
    )

    assert parsed.document.source.mime == "application/msword"
    assert engine.seen_pages == [0]
    scanned, native = parsed.document.pages
    assert scanned.blocks[0].text == "Rapport de démonstration"  # fixture OCR output
    assert [block.text for block in native.blocks] == [
        "Rapport trimestriel",
        "Les résultats du trimestre sont présentés ci-dessous.",
        "Élément clé : la qualité de la reconnaissance.",
    ]
    assert parsed.document.engine.config["native_pdf"]["page_indices"] == [1]


MACRO_MARKERS = ("AUTOOPEN MACRO RAN", "DOCUMENT_OPEN MACRO RAN")


def vba_modules_imported(tmp_path: Path, registry: str | None) -> list[str]:
    """Convert the macro fixture to ODT and list the VBA modules LibreOffice imported.

    ODT keeps imported VBA as Basic modules under ``Basic/Project/``, which shows
    what LibreOffice loaded; PDF output cannot. ``registry`` seeds the profile;
    None means LibreOffice's defaults.
    """
    work = tmp_path / ("seeded" if registry is not None else "default")
    (work / "profile" / "user").mkdir(parents=True)
    if registry is not None:
        (work / "profile" / "user" / "registrymodifications.xcu").write_text(registry, encoding="utf-8")
    source = work / "input.doc"
    source.write_bytes((FIXTURES / "office-macro.doc").read_bytes())
    subprocess.run(
        [
            "soffice", f"-env:UserInstallation={(work / 'profile').as_uri()}", "--headless",
            "--norestore", "--convert-to", "odt", "--outdir", str(work / "out"), str(source),
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )
    with zipfile.ZipFile(work / "out" / "input.odt") as odt:
        return sorted(
            name
            for name in odt.namelist()
            if name.startswith("Basic/Project/") and not name.endswith("/script-lb.xml")
        )


@needs_soffice
def test_vba_macros_in_a_legacy_doc_are_never_loaded(tmp_path):
    # Headless LibreOffice 24.2 does not run AutoOpen or Document_Open even when
    # macros are allowed, so the check is that the job profile stops the VBA from
    # being imported at all: LibreOffice's defaults import it, the job profile does not.
    assert vba_modules_imported(tmp_path, None) == [
        "Basic/Project/Module1.xml",
        "Basic/Project/ThisDocument.xml",
    ]
    assert vba_modules_imported(tmp_path, profile_registry()) == []

    parsed = parse_image_with_pages(FIXTURES / "office-macro.doc", office_converter=OfficeConverter())

    text = " ".join(block.text for page in parsed.document.pages for block in page.blocks)
    assert text == "Macro fixture: visible text"
    assert not any(marker in text for marker in MACRO_MARKERS)


def docx_with_linked_image(url: str) -> bytes:
    """A DOCX whose only picture is an external link, which LibreOffice fetches by default."""
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    document = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        f' xmlns:r="{rel}"'
        ' xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"'
        ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
        ' xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"><w:body>'
        "<w:p><w:r><w:t>Linked picture below</w:t></w:r></w:p>"
        '<w:p><w:r><w:drawing><wp:inline><wp:extent cx="900000" cy="900000"/>'
        '<wp:docPr id="1" name="Linked"/><a:graphic>'
        '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic>'
        '<pic:nvPicPr><pic:cNvPr id="1" name="linked"/><pic:cNvPicPr/></pic:nvPicPr>'
        '<pic:blipFill><a:blip r:link="rId7"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="900000" cy="900000"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
        "</pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>"
        "</w:body></w:document>"
    )
    relationships = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    return zip_bytes(
        {
            "[Content_Types].xml": content_types(WORD_MAIN_PART),
            "_rels/.rels": (
                f'{relationships}<Relationship Id="rId1" Type="{rel}/officeDocument"'
                ' Target="word/document.xml"/></Relationships>'
            ),
            "word/document.xml": document,
            "word/_rels/document.xml.rels": (
                f'{relationships}<Relationship Id="rId7" Type="{rel}/image"'
                f' Target="{url}/linked.png" TargetMode="External"/></Relationships>'
            ),
        }
    )


@needs_soffice
def test_the_job_profile_alone_stops_external_linked_images_being_fetched(tmp_path, request_log):
    base_url, hits = request_log
    path = tmp_path / "linked.docx"
    path.write_bytes(docx_with_linked_image(base_url))

    # No sandbox, so only the per-job profile stands between LibreOffice and the server.
    parsed = parse_image_with_pages(path, office_converter=OfficeConverter(sandbox="external"))

    assert parsed.document.pages[0].blocks[0].text == "Linked picture below"
    assert hits == []


def docx_with_field_links(url: str) -> bytes:
    """A DOCX with INCLUDEPICTURE and INCLUDETEXT fields pointing at ``url``."""

    def field(instruction: str) -> str:
        return (
            '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r>'
            f'<w:r><w:instrText xml:space="preserve"> {escape(instruction)} </w:instrText></w:r>'
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>stale result</w:t></w:r>'
            '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
        )

    document = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
        "<w:p><w:r><w:t>Linked fields below</w:t></w:r></w:p>"
        + field(f'INCLUDEPICTURE "{url}/field.png" \\d')
        + field(f'INCLUDETEXT "{url}/field.docx"')
        + "</w:body></w:document>"
    )
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    return zip_bytes(
        {
            "[Content_Types].xml": content_types(WORD_MAIN_PART),
            "_rels/.rels": (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rId1" Type="{rel}/officeDocument" Target="word/document.xml"/>'
                "</Relationships>"
            ),
            "word/document.xml": document,
        }
    )


@needs_soffice
def test_field_links_are_not_fetched(tmp_path, request_log):
    # LibreOffice 24.2.7 does not fetch these even with a default profile, so this
    # cannot fail today; it warns if a future LibreOffice starts fetching them.
    base_url, hits = request_log
    path = tmp_path / "fields.docx"
    path.write_bytes(docx_with_field_links(base_url))

    parsed = parse_image_with_pages(path, office_converter=OfficeConverter(sandbox="external"))

    assert parsed.document.pages[0].blocks[0].text == "Linked fields below"
    assert hits == []
