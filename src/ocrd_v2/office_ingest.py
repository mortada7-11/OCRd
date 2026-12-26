"""Sandboxed LibreOffice conversion of Word documents (DOC/DOCX) to PDF."""

from __future__ import annotations

import io
import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, cast, get_args

import pikepdf

from .errors import (
    OfficeConversionError,
    OfficeConversionTimeoutError,
    OfficeConverterUnavailableError,
)
from .limits import GIB, MIB, format_bytes, limit_error
from .office_containers import OFFICE_FORMATS, OfficeFormat

_LOG = logging.getLogger(__name__)

Sandbox = Literal["auto", "bwrap", "external"]
_SANDBOXES: tuple[str, ...] = get_args(Sandbox)
DEFAULT_TIMEOUT = 120.0
DEFAULT_MAX_MEMORY_BYTES = 2 * GIB
"""Address space per LibreOffice process; it peaks near 500 MiB on small documents."""
DEFAULT_MAX_PDF_BYTES = 512 * MIB
DEFAULT_WORKSPACE_BYTES = 1 * GIB
MINIMUM_LIBREOFFICE_VERSION = (24, 2, 7)
"""Oldest LibreOffice accepted: the last 24.2 release, the line Ubuntu 24.04 LTS patches.

The JSON PDF export options need 7.4 and ``DisableActiveContent`` needs 24.2.0. A
version check cannot see distribution security backports, so keep the package updated
or use an upstream-supported release line.
"""
_VERSION = re.compile(r"\bLibreOffice(?:Dev)?\s+(\d+)\.(\d+)\.(\d+)((?:\.\d+)*)")
_REAP_TIMEOUT = 10.0
"""Seconds to wait for a killed converter's pipes to close before abandoning them."""

# Keep scans lossless and at full resolution; LibreOffice defaults to JPEG at 300 dpi.
# JSON filter options need LibreOffice 7.4 or later.
_PDF_FILTER = "pdf:writer_pdf_Export:" + json.dumps(
    {
        "UseLosslessCompression": {"type": "boolean", "value": "true"},
        "ReduceImageResolution": {"type": "boolean", "value": "false"},
    },
    separators=(",", ":"),
)

PROFILE_SETTINGS: tuple[tuple[str, str, str], ...] = (
    # No Basic, Beanshell, JavaScript or Python macros, whatever the document asks for.
    ("/org.openoffice.Office.Common/Security/Scripting", "DisableMacrosExecution", "true"),
    ("/org.openoffice.Office.Common/Security/Scripting", "MacroSecurityLevel", "3"),
    # Do not follow links from untrusted documents (the job's input is never trusted).
    # This is what stops LibreOffice fetching externally linked images.
    ("/org.openoffice.Office.Common/Security/Scripting", "BlockUntrustedRefererLinks", "true"),
    # No active OLE content or DDE links.
    ("/org.openoffice.Office.Common/Security/Scripting", "DisableActiveContent", "true"),
    # Neither load nor run VBA from .doc files.
    ("/org.openoffice.Office.Writer/Filter/Import/VBA", "Load", "false"),
    ("/org.openoffice.Office.Writer/Filter/Import/VBA", "Executable", "false"),
    # Never update linked content or fields (INCLUDETEXT, INCLUDEPICTURE) while loading.
    ("/org.openoffice.Office.Writer/Content/Update", "Link", "2"),
    ("/org.openoffice.Office.Writer/Content/Update", "Field", "false"),
    ("/org.openoffice.Office.Common/Misc", "FirstRun", "false"),
)
"""(component path, property, value) seeded into every per-job LibreOffice profile."""

# The only host paths bubblewrap exposes, read-only, besides /usr, the merged-/usr links
# below and the LibreOffice install directory. Found by converting the office fixtures:
# Debian and Ubuntu link LibreOffice's registry and printer settings into /etc/libreoffice.
_BWRAP_ALLOWLIST = ("/etc/fonts", "/etc/ld.so.cache", "/etc/libreoffice", "/var/cache/fontconfig")
_MERGED_USR = ("bin", "sbin", "lib", "lib32", "lib64", "libx32")
# Inside bubblewrap the job directory is a size-capped tmpfs. The host job directory is
# mounted read-only at .seed and copied in. At most $1 bytes of each PDF are copied out
# to .export (host out/), so an oversized PDF never fills the host's disk but is still
# seen as over the limit. The remaining arguments are the soffice command.
_SEED, _EXPORT = ".seed", ".export"
_STAGE_SCRIPT = """\
cap=$1
shift
cp -R .seed/. . || exit 125
"$@"
status=$?
for pdf in out/*.pdf; do
  if [ -f "$pdf" ]; then head -c "$cap" "$pdf" > ".export/$(basename "$pdf")" || exit 125; fi
done
exit $status
"""
_SETUP_TOOLS = ("bwrap", "prlimit")
"""Tools whose own error messages mean the sandbox, not the document, failed."""
_DIAGNOSTIC_LIMIT = 600
_VERSIONS: dict[tuple[tuple[str, ...], str], str] = {}
"""LibreOffice versions already checked, by (soffice command, sandbox)."""
_VERSIONS_LOCK = threading.Lock()


def profile_registry() -> str:
    """The ``registrymodifications.xcu`` seeded into every per-job LibreOffice profile."""
    items = "".join(
        f'<item oor:path="{path}"><prop oor:name="{name}" oor:op="fuse">'
        f"<value>{value}</value></prop></item>\n"
        for path, name, value in PROFILE_SETTINGS
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<oor:items xmlns:oor="http://openoffice.org/2001/registry"'
        ' xmlns:xs="http://www.w3.org/2001/XMLSchema"'
        ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
        f"{items}</oor:items>\n"
    )


@dataclass(frozen=True, slots=True)
class OfficeConversion:
    """The PDF LibreOffice produced, and the LibreOffice build that produced it."""

    pdf: bytes
    producer: str | None
    """The PDF's ``/Producer``, for example ``LibreOffice 24.2``."""

    @property
    def provenance(self) -> dict[str, Any]:
        """The record kept in engine metadata, under ``config.office_conversion``."""
        return {"converter": "libreoffice", "producer": self.producer}


class ConvertsOffice(Protocol):
    """What ingestion needs of an :class:`OfficeConverter`."""

    def convert(self, data: bytes, mime: str) -> OfficeConversion: ...


def _diagnostic_excerpt(raw: bytes, job_dir: Path) -> str:
    """The end of LibreOffice's output, without the job's temporary paths."""
    text = raw.decode("utf-8", "replace").replace(str(job_dir), "<job>").strip()
    return text if len(text) <= _DIAGNOSTIC_LIMIT else "…" + text[-_DIAGNOSTIC_LIMIT:]


def _pdf_producer(pdf: bytes) -> str | None:
    try:
        with pikepdf.open(io.BytesIO(pdf)) as document:
            producer = document.docinfo.get("/Producer")
    except (pikepdf.PdfError, ValueError):
        return None
    return str(producer) if producer is not None else None


def _stop(process: subprocess.Popen[bytes]) -> None:
    """Kill the converter and its children, waiting a bounded time for its pipes."""
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)  # soffice runs oosplash and soffice.bin
        except ProcessLookupError:
            pass
    else:
        process.kill()
    try:
        process.communicate(timeout=_REAP_TIMEOUT)
    except subprocess.TimeoutExpired:
        # A descendant outside the process group still holds the pipes; abandon them.
        process.kill()
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()
        process.wait()


def _log_cleanup_failure(function: Any, path: str, exc: BaseException) -> None:
    _LOG.warning("could not remove Office conversion file %s: %s", path, exc)


def _env_bytes(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise OfficeConverterUnavailableError(
            f"{name} must be a whole number of bytes, got {raw!r}"
        ) from None


def _profile_arg(job_dir: Path) -> str:
    return f"-env:UserInstallation={(job_dir / 'profile').as_uri()}"


def _install_dir(executable: str) -> Path:
    """The LibreOffice installation holding ``executable`` (``<install>/program/soffice``)."""
    real = Path(os.path.realpath(executable))
    return real.parent.parent if real.parent.name == "program" else real.parent


@dataclass(frozen=True, slots=True)
class OfficeConverter:
    """Convert DOC/DOCX to PDF with headless LibreOffice, one isolated run per document.

    Each run gets a fresh temporary directory holding the input, the output and a
    LibreOffice user profile seeded with :data:`PROFILE_SETTINGS` (macros, VBA, DDE,
    OLE, link updates and link fetching disabled). The process gets a minimal
    environment, so service secrets are not inherited, and is killed with its
    children after ``timeout`` seconds. On Linux, ``prlimit`` also caps each process at
    ``timeout`` CPU seconds, ``max_memory_bytes`` of address space and files of
    ``workspace_bytes``. A PDF larger than ``max_pdf_bytes`` is rejected before it is read.

    ``sandbox`` isolates LibreOffice:

    - ``bwrap`` (and ``auto``, the default): bubblewrap with every namespace unshared
      (no network, no view of other processes). Only ``/usr``, the LibreOffice install
      directory and the font, linker and LibreOffice configuration in
      :data:`_BWRAP_ALLOWLIST` are visible, read-only. The job directory is a tmpfs
      capped at ``workspace_bytes``; the input is copied in and the PDF copied out.
    - ``external``: the caller guarantees isolation, for example a container started
      with ``network_mode: none``. No sandbox is added.

    Without a usable sandbox, conversion fails rather than running unsandboxed.
    LibreOffice older than :data:`MINIMUM_LIBREOFFICE_VERSION` is refused.
    """

    soffice: str | Sequence[str] = "soffice"
    timeout: float = DEFAULT_TIMEOUT
    sandbox: Sandbox = "auto"
    max_memory_bytes: int = DEFAULT_MAX_MEMORY_BYTES
    max_pdf_bytes: int = DEFAULT_MAX_PDF_BYTES
    workspace_bytes: int = DEFAULT_WORKSPACE_BYTES

    def __post_init__(self) -> None:
        if self.sandbox not in _SANDBOXES:
            raise OfficeConverterUnavailableError(
                f"unknown LibreOffice sandbox {self.sandbox!r}; choose one of {', '.join(_SANDBOXES)}"
            )
        if not (self.timeout > 0):
            raise OfficeConverterUnavailableError(
                f"LibreOffice timeout must be positive, got {self.timeout}"
            )
        for name in ("max_memory_bytes", "max_pdf_bytes", "workspace_bytes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise OfficeConverterUnavailableError(f"{name} must be positive, got {value!r}")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> OfficeConverter:
        """Configure from ``OCRD_SOFFICE_PATH``, ``OCRD_SOFFICE_TIMEOUT``, ``OCRD_OFFICE_SANDBOX``,
        ``OCRD_SOFFICE_MAX_MEMORY_BYTES``, ``OCRD_SOFFICE_MAX_PDF_BYTES`` and ``OCRD_SOFFICE_WORKSPACE_BYTES``."""
        env = os.environ if environ is None else environ
        raw_timeout = env.get("OCRD_SOFFICE_TIMEOUT", "").strip()
        try:
            timeout = float(raw_timeout) if raw_timeout else DEFAULT_TIMEOUT
        except ValueError:
            raise OfficeConverterUnavailableError(
                f"OCRD_SOFFICE_TIMEOUT must be a number of seconds, got {raw_timeout!r}"
            ) from None
        sandbox = env.get("OCRD_OFFICE_SANDBOX", "").strip().lower() or "auto"
        return cls(
            soffice=env.get("OCRD_SOFFICE_PATH", "").strip() or "soffice",
            timeout=timeout,
            sandbox=cast(Sandbox, sandbox),
            max_memory_bytes=_env_bytes(env, "OCRD_SOFFICE_MAX_MEMORY_BYTES", DEFAULT_MAX_MEMORY_BYTES),
            max_pdf_bytes=_env_bytes(env, "OCRD_SOFFICE_MAX_PDF_BYTES", DEFAULT_MAX_PDF_BYTES),
            workspace_bytes=_env_bytes(env, "OCRD_SOFFICE_WORKSPACE_BYTES", DEFAULT_WORKSPACE_BYTES),
        )

    def _soffice_command(self) -> list[str]:
        command = [self.soffice] if isinstance(self.soffice, str) else list(self.soffice)
        executable = shutil.which(command[0]) if command and command[0] else None
        if executable is None:
            raise OfficeConverterUnavailableError(
                f"LibreOffice was not found (tried {command[0] if command else ''!r}); install it"
                " (for example `apt install libreoffice-writer-nogui`) or set OCRD_SOFFICE_PATH"
            )
        return [os.path.abspath(executable), *command[1:]]

    def version(self) -> str:
        """The LibreOffice version, for example ``24.2.7.2``, as ``soffice --version`` reports it.

        Run once per soffice command and sandbox (inside the sandbox), then cached until a
        conversion finds that either cannot run any more.
        Raises :class:`OfficeConverterUnavailableError` when LibreOffice or its sandbox
        cannot run, or LibreOffice is older than :data:`MINIMUM_LIBREOFFICE_VERSION`.
        """
        soffice = self._soffice_command()
        key = self._version_key(soffice)
        with _VERSIONS_LOCK:
            known = _VERSIONS.get(key)
        if known is None:
            known = self._check_version(soffice)
            with _VERSIONS_LOCK:
                _VERSIONS[key] = known
        return known

    def _version_key(self, soffice: list[str]) -> tuple[tuple[str, ...], str]:
        return tuple(soffice), self.sandbox

    def check(self) -> Mapping[str, object]:
        """The converter's name and version, if it can run; raises what :meth:`version` does."""
        return {"name": "libreoffice", "version": self.version()}

    def _check_version(self, soffice: list[str]) -> str:
        with self._job_dir() as job_dir:
            try:
                stdout, stderr, _ = self._execute(job_dir, [*soffice, _profile_arg(job_dir), "--version"])
            except OfficeConversionTimeoutError as exc:
                raise OfficeConverterUnavailableError(f"`soffice --version` did not finish: {exc}") from exc
        said = stdout.decode("utf-8", "replace")
        match = _VERSION.search(said)
        if match is None:
            excerpt = _diagnostic_excerpt(stdout + stderr, job_dir) or "nothing"
            raise OfficeConverterUnavailableError(
                f"could not determine the LibreOffice version; `soffice --version` printed: {excerpt}"
            )
        version = ".".join(match.group(1, 2, 3)) + match.group(4)
        minimum = ".".join(map(str, MINIMUM_LIBREOFFICE_VERSION))
        if tuple(int(part) for part in match.group(1, 2, 3)) < MINIMUM_LIBREOFFICE_VERSION:
            raise OfficeConverterUnavailableError(
                f"LibreOffice {version} is older than the minimum supported {minimum}, and may"
                " ignore the security settings or export options OCRd relies on. Install a"
                " current, patched release (an upstream-supported line, or your distribution's"
                " updated package) or point OCRD_SOFFICE_PATH at one"
            )
        return version

    @contextmanager
    def _job_dir(self) -> Iterator[Path]:
        """A fresh job directory with a seeded profile, home and output directory."""
        job_dir = Path(tempfile.mkdtemp(prefix="ocrd-office-")).resolve()
        try:
            (job_dir / "profile" / "user").mkdir(parents=True)
            (job_dir / "profile" / "user" / "registrymodifications.xcu").write_text(
                profile_registry(), encoding="utf-8"
            )
            (job_dir / "out").mkdir()
            (job_dir / "home" / "tmp").mkdir(parents=True)
            yield job_dir
        finally:
            shutil.rmtree(job_dir, onexc=_log_cleanup_failure)

    def _limit_prefix(self) -> list[str]:
        """``prlimit`` with the CPU, address-space and file-size limits (Linux only)."""
        if not sys.platform.startswith("linux"):
            return []
        tool = shutil.which("prlimit")
        if tool is None:
            raise OfficeConverterUnavailableError(
                "prlimit was not found; install util-linux, which applies the CPU, memory and"
                " file-size limits to LibreOffice"
            )
        return [
            tool,
            f"--cpu={math.ceil(self.timeout)}",
            f"--as={self.max_memory_bytes}",
            f"--fsize={self.workspace_bytes}",
            "--",
        ]

    def _sandbox_prefix(self, job_dir: Path, executable: str) -> tuple[str, list[str]]:
        sandbox = "bwrap" if self.sandbox == "auto" else self.sandbox
        if sandbox == "external":
            return sandbox, []
        tool = shutil.which(sandbox)
        if tool is None:
            raise OfficeConverterUnavailableError(
                f"no sandbox for LibreOffice: {sandbox} was not found. Install bubblewrap 0.9 or"
                " later, or run conversion in a container without network access and set"
                " OCRD_OFFICE_SANDBOX=external"
            )
        prefix = [tool, "--unshare-all", "--die-with-parent", "--new-session", "--ro-bind", "/usr", "/usr"]
        for name in _MERGED_USR:
            path = f"/{name}"
            if os.path.islink(path):
                prefix += ["--symlink", os.readlink(path), path]
            elif os.path.isdir(path):
                prefix += ["--ro-bind", path, path]
        install = _install_dir(executable)
        if not install.is_relative_to("/usr"):
            prefix += ["--ro-bind", str(install), str(install)]
        for path in _BWRAP_ALLOWLIST:
            prefix += ["--ro-bind-try", path, path]
        prefix += [
            "--dev", "/dev", "--proc", "/proc",
            "--size", str(self.workspace_bytes), "--tmpfs", str(job_dir),
            "--ro-bind", str(job_dir), str(job_dir / _SEED),
            "--bind", str(job_dir / "out"), str(job_dir / _EXPORT),
            "--chdir", str(job_dir), "--",
            "/bin/sh", "-c", _STAGE_SCRIPT, "sh", str(self.max_pdf_bytes + 1),
        ]
        return sandbox, prefix

    def _execute(self, job_dir: Path, argv: list[str]) -> tuple[bytes, bytes, int]:
        """Run ``argv`` (soffice and its arguments) for ``job_dir`` in the sandbox, with limits."""
        sandbox, prefix = self._sandbox_prefix(job_dir, argv[0])
        command = [*self._limit_prefix(), *prefix, *argv]
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(job_dir / "home"),
            "TMPDIR": str(job_dir / "home" / "tmp"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "SAL_USE_VCLPLUGIN": "svp",
        }
        if "SYSTEMROOT" in os.environ:  # needed by Windows processes
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        stdout, stderr, returncode = self._run(command, env, job_dir)
        said = stderr.decode("utf-8", "replace").strip()
        if returncode != 0 and said.startswith(tuple(f"{tool}: " for tool in _SETUP_TOOLS)):
            raise OfficeConverterUnavailableError(
                f"the {sandbox} sandbox for LibreOffice could not start:"
                f" {_diagnostic_excerpt(stderr, job_dir)}. The host may forbid unprivileged user"
                " namespaces; allow them, or isolate the container and set OCRD_OFFICE_SANDBOX=external"
            )
        return stdout, stderr, returncode

    def convert(self, data: bytes, mime: str) -> OfficeConversion:
        """Convert DOC or DOCX bytes to PDF bytes."""
        fmt = OFFICE_FORMATS.get(mime)
        if fmt is None:
            raise OfficeConversionError(f"cannot convert {mime} content with LibreOffice")
        soffice = self._soffice_command()
        self.version()
        try:
            with self._job_dir() as job_dir:
                return self._convert_in(job_dir, data, fmt, soffice)
        except OfficeConverterUnavailableError:
            with _VERSIONS_LOCK:  # so that `check` runs LibreOffice again
                _VERSIONS.pop(self._version_key(soffice), None)
            raise

    def _convert_in(
        self, job_dir: Path, data: bytes, fmt: OfficeFormat, soffice: list[str]
    ) -> OfficeConversion:
        out_dir = job_dir / "out"
        source = job_dir / f"input{fmt.extension}"  # never the uploaded filename
        source.write_bytes(data)
        stdout, stderr, returncode = self._execute(
            job_dir,
            [
                *soffice, _profile_arg(job_dir),
                "--headless", "--invisible", "--nologo", "--nodefault",
                "--nofirststartwizard", "--norestore", "--nolockcheck",
                "--convert-to", _PDF_FILTER, "--outdir", str(out_dir), str(source),
            ],
        )
        output = out_dir / f"{source.stem}.pdf"
        size = output.stat().st_size if output.is_file() else 0
        if returncode == 0 and size > self.max_pdf_bytes:
            raise limit_error(
                "converted_pdf_too_large",
                # In bubblewrap only max_pdf_bytes + 1 bytes are copied out.
                f"The {fmt.label} document converts to a PDF of more than"
                f" {format_bytes(self.max_pdf_bytes)}, the limit.",
                "OCRD_SOFFICE_MAX_PDF_BYTES",
            )
        if returncode == 0 and size:
            pdf = output.read_bytes()
            if pdf.startswith(b"%PDF-"):
                return OfficeConversion(pdf=pdf, producer=_pdf_producer(pdf))
        said = _diagnostic_excerpt(stderr, job_dir) or _diagnostic_excerpt(stdout, job_dir)
        raise OfficeConversionError(
            f"LibreOffice could not convert the {fmt.label} document to PDF (exit code"
            f" {returncode}{', no PDF written' if not size else ''}). The file may be corrupt,"
            " password-protected, not a Word document, or too large for the converter's time,"
            f" memory or disk limits. LibreOffice said: {said or 'nothing'}"
        )

    def _run(self, command: list[str], env: dict[str, str], cwd: Path) -> tuple[bytes, bytes, int]:
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                cwd=cwd,
                start_new_session=os.name == "posix",
            )
        except OSError as exc:
            raise OfficeConverterUnavailableError(f"could not start LibreOffice: {exc}") from exc
        try:
            stdout, stderr = process.communicate(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            _stop(process)
            raise OfficeConversionTimeoutError(
                f"LibreOffice conversion timed out after {self.timeout:g} s and was stopped."
                " The document may be very large, malformed, or hostile. Split it, or raise"
                " OCRD_SOFFICE_TIMEOUT if it is legitimate."
            ) from None
        except BaseException:
            _stop(process)
            raise
        return stdout, stderr, process.returncode
