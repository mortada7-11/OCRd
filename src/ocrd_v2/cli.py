"""Local parsing CLI for OCRd."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import signal
import sys
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, NoReturn, Sequence

from . import __version__
from .engine_port import FixtureEngine, ServiceEngine
from .errors import (
    ConfigurationError,
    OcrdError,
    OfficeConverterUnavailableError,
    PdfRendererUnavailableError,
    ServiceFailedError,
)
from .exporters import canonical_to_json, canonical_to_txt
from .limits import IngestLimits
from .markdown_exporter import FIGURE_ASSET_NAME, canonical_to_markdown
from .office_ingest import OfficeConverter
from .paddle_engine import PaddleOCREngine
from .pipeline import ParsedDocument, parse_image_with_pages
from .reflowed_pdf import canonical_to_reflowed_pdf, check_pdf_renderer
from .searchable_pdf import canonical_to_searchable_pdf

if TYPE_CHECKING:  # the services need more than the core dependencies
    from starlette.types import ASGIApp

    from .s3_storage import S3Storage

_log = logging.getLogger(__name__)


class CliUsageError(Exception):
    """Invalid CLI usage that argparse does not catch itself."""


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


_PDF_SEARCHABLE = "pdf_searchable"


@dataclass(frozen=True, slots=True)
class _ExportOptions:
    """Exporter options chosen on the command line."""

    pdfa: bool = False
    dpi: float | None = None


def _write_json(path: Path, parsed: ParsedDocument, options: _ExportOptions) -> list[Path]:
    _write_text(path, canonical_to_json(parsed.document))
    return [path]


def _write_txt(path: Path, parsed: ParsedDocument, options: _ExportOptions) -> list[Path]:
    _write_text(path, canonical_to_txt(parsed.document))
    return [path]


def _write_pdf_searchable(
    path: Path, parsed: ParsedDocument, options: _ExportOptions
) -> list[Path]:
    pdf = canonical_to_searchable_pdf(
        parsed.document, page_images=parsed.page_images, pdfa=options.pdfa, dpi=options.dpi
    )
    _write_bytes(path, pdf)
    return [path]


def _write_pdf_reflowed(path: Path, parsed: ParsedDocument, options: _ExportOptions) -> list[Path]:
    pdf = canonical_to_reflowed_pdf(parsed.document, page_images=parsed.page_images)
    _write_bytes(path, pdf)
    return [path]


def _write_markdown(path: Path, parsed: ParsedDocument, options: _ExportOptions) -> list[Path]:
    """Write ``<path>`` plus figure assets under ``<path.stem>_figures/`` beside it.

    Figure files left by a previous run (exporter-named, not in this export)
    are removed; any other file in the figures directory is left untouched.
    """
    asset_dir = f"{path.stem}_figures"
    export = canonical_to_markdown(
        parsed.document, page_images=parsed.page_images, asset_dir=asset_dir
    )
    _write_text(path, export.markdown)
    written = [path]
    for asset in export.assets:
        asset_path = path.parent / asset.path
        _write_bytes(asset_path, asset.content)
        written.append(asset_path)
    _remove_stale_figures(path.parent / asset_dir, keep=set(written))
    return written


def _remove_stale_figures(figures_dir: Path, *, keep: set[Path]) -> None:
    if not figures_dir.is_dir():
        return
    for candidate in figures_dir.iterdir():
        if (
            candidate.is_file()
            and FIGURE_ASSET_NAME.match(candidate.name)
            and candidate not in keep
        ):
            candidate.unlink()
    if not any(figures_dir.iterdir()):
        figures_dir.rmdir()


@dataclass(frozen=True, slots=True)
class _OutputFormat:
    """One selectable output: its --outputs name, --<flag> path option, file extension and writer."""

    name: str
    extension: str
    help: str
    write: Callable[[Path, ParsedDocument, _ExportOptions], list[Path]]
    default: bool = False

    @property
    def dest(self) -> str:
        return f"{self.name}_path"

    @property
    def flag(self) -> str:
        return "--" + self.name.replace("_", "-")


_OUTPUT_FORMATS = (
    _OutputFormat("json", ".json", "Explicit canonical JSON path", _write_json, default=True),
    _OutputFormat("txt", ".txt", "Explicit TXT path", _write_txt, default=True),
    _OutputFormat(
        "markdown",
        ".md",
        "Explicit Markdown path; figure assets go to <stem>_figures/ beside it",
        _write_markdown,
    ),
    _OutputFormat(
        _PDF_SEARCHABLE,
        ".searchable.pdf",
        "Explicit searchable PDF path (original page images plus an invisible text layer)",
        _write_pdf_searchable,
    ),
    _OutputFormat(
        "pdf_reflowed",
        ".reflowed.pdf",
        "Explicit reflowed PDF path (typesets the structured document)",
        _write_pdf_reflowed,
    ),
)


def _parse_outputs(raw: str | None) -> set[str] | None:
    if raw is None:
        return None
    names = [fmt.name for fmt in _OUTPUT_FORMATS]
    items = {part.strip().lower() for part in raw.split(",") if part.strip()}
    if not items or items - set(names):
        raise CliUsageError(
            f"invalid --outputs value; choose a comma-separated subset of: {','.join(names)}"
        )
    return items


def _parse_languages(values: Sequence[str]) -> list[str]:
    languages: list[str] = []
    for value in values:
        for part in value.split(","):
            part = part.strip()
            if part and part not in languages:
                languages.append(part)
    return languages


def _parse_options(raw: str) -> dict[str, Any]:
    try:
        options = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise CliUsageError(f"--options-json is not valid JSON: {exc}") from exc
    if not isinstance(options, dict):
        raise CliUsageError("--options-json must decode to a JSON object")
    return options


def _explicit_paths(args: argparse.Namespace) -> dict[str, Path]:
    explicit: dict[str, Path] = {}
    for fmt in _OUTPUT_FORMATS:
        path = getattr(args, fmt.dest)
        if path is not None:
            explicit[fmt.name] = path
    return explicit


def _resolve_targets(args: argparse.Namespace) -> list[tuple[_OutputFormat, Path]]:
    selected = _parse_outputs(args.outputs)
    out_dir: Path | None = args.out_dir
    explicit = _explicit_paths(args)
    if selected is None:
        if explicit:
            selected = set(explicit)
        elif out_dir is not None:
            selected = {fmt.name for fmt in _OUTPUT_FORMATS if fmt.default}
        else:
            flags = ", ".join(fmt.flag for fmt in _OUTPUT_FORMATS)
            raise CliUsageError(f"provide --out-dir, or an explicit output path ({flags})")
    stem = args.input.stem or "document"
    targets: list[tuple[_OutputFormat, Path]] = []
    for fmt in _OUTPUT_FORMATS:
        if fmt.name not in selected:
            continue
        if fmt.name in explicit:
            targets.append((fmt, explicit[fmt.name]))
        elif out_dir is not None:
            targets.append((fmt, out_dir / f"{stem}{fmt.extension}"))
        else:
            raise CliUsageError(f"{fmt.name} output requires {fmt.flag} PATH or --out-dir DIR")
    return targets


_ENGINES = ("fixture", "paddleocr-vl")


def _engine(name: str) -> ServiceEngine:
    return PaddleOCREngine.from_env() if name == "paddleocr-vl" else FixtureEngine()


def cmd_parse(args: argparse.Namespace) -> int:
    targets = _resolve_targets(args)
    searchable_pdf = any(fmt.name == _PDF_SEARCHABLE for fmt, _ in targets)
    for flag, used in (("--pdfa", args.pdfa), ("--dpi", args.dpi is not None)):
        if used and not searchable_pdf:
            raise CliUsageError(f"{flag} applies to the searchable PDF; select pdf_searchable output")
    if args.dpi is not None and not (math.isfinite(args.dpi) and args.dpi > 0):
        raise CliUsageError(f"--dpi must be a positive number, got {args.dpi}")
    export_options = _ExportOptions(pdfa=args.pdfa, dpi=args.dpi)
    languages = _parse_languages(args.language)
    options = _parse_options(args.options_json)
    parsed = parse_image_with_pages(
        args.input,
        engine=_engine(args.engine),
        language_hints=languages,
        options=options,
    )
    written: list[Path] = []
    for fmt, path in targets:
        written.extend(fmt.write(path, parsed, export_options))
    for path in written:
        print(f"Wrote {path}")
    return 0


_EXTRA_PACKAGES = {
    "api": frozenset(
        {
            "fastapi",
            "starlette",
            "sqlalchemy",
            "alembic",
            "uvicorn",
            "dotenv",
            "redis",
            "h11",
            "opentelemetry",
            "prometheus_client",
        }
    ),
    "web": frozenset(
        {
            "starlette",
            "jinja2",
            "markupsafe",
            "python_multipart",
            "httpx2",
            "uvicorn",
            "dotenv",
            "opentelemetry",
            "prometheus_client",
        }
    ),
    "mcp": frozenset(
        {
            "mcp",
            "starlette",
            "httpx2",
            "uvicorn",
            "dotenv",
            "opentelemetry",
            "prometheus_client",
        }
    ),
}


def _service_command(
    command: Callable[[argparse.Namespace], int], extra: str = "api"
) -> Callable[[argparse.Namespace], int]:
    """``command``, reporting that the ``extra`` it needs is missing as a configuration error.

    The parsing library and ``parse`` need only the core dependencies; the services and
    their operator commands import the packages of their extra lazily.
    """

    def run(args: argparse.Namespace) -> int:
        try:
            return command(args)
        except ModuleNotFoundError as exc:
            if (exc.name or "").split(".")[0] not in _EXTRA_PACKAGES[extra]:
                raise
            raise ConfigurationError(
                f"This command needs the packages of the {extra} extra ({exc.name} is missing);"
                f" install them with pip install 'ocrd-v2[{extra}]'."
            ) from None

    return run


def _load_env_file(path: Path | None) -> None:
    """Set each variable from the ``.env`` file at ``path`` that the environment does not already set."""
    if path is None:
        return
    if not path.is_file():
        raise ConfigurationError(f"--env-file {path} does not exist or is not a file.")
    from dotenv import dotenv_values

    for name, value in dotenv_values(path, interpolate=False).items():
        if value is not None:
            os.environ.setdefault(name, value)


def cmd_keys_token(args: argparse.Namespace) -> int:
    from .api_keys import generate_token

    print(generate_token())
    return 0


def cmd_keys_create_admin(args: argparse.Namespace) -> int:
    _load_env_file(args.env_file)
    from .api_keys import ApiKeyStore, Scope
    from .database import database_url_from_env, open_database
    from .key_limits import KeyLimitSettings

    policy = KeyLimitSettings.from_env().policy(IngestLimits.from_env())
    engine = open_database(database_url_from_env())
    try:
        issued = ApiKeyStore(engine, policy).create(args.name, [Scope.ADMIN])
    finally:
        engine.dispose()
    print(
        f"Created admin key {issued.key.name!r} (ID {issued.key.id}, prefix {issued.key.prefix})."
        " Store the token below now; it is not shown again.",
        file=sys.stderr,
    )
    print(issued.token)
    return 0


def cmd_db_upgrade(args: argparse.Namespace) -> int:
    _load_env_file(args.env_file)
    from .database import database_url_from_env, upgrade_database

    upgrade_database(database_url_from_env())
    print("The database schema is up to date.")
    return 0


def _s3_storage(args: argparse.Namespace, otherwise: str) -> S3Storage:
    """The configured S3 storage; ``otherwise`` says what applies to local storage instead."""
    _load_env_file(args.env_file)
    from .storage import storage_settings_from_env

    settings = storage_settings_from_env()
    if isinstance(settings, Path):
        raise ConfigurationError(otherwise)
    from .s3_storage import S3Storage

    return S3Storage(settings)


def cmd_storage_create_bucket(args: argparse.Namespace) -> int:
    storage = _s3_storage(
        args,
        "Only S3 storage has a bucket; set OCRD_STORAGE_BACKEND=s3. The directory of local storage"
        " is created when the service starts.",
    )
    print("Created the bucket." if storage.create_bucket() else "The bucket already exists.")
    return 0


def cmd_storage_lifecycle(args: argparse.Namespace) -> int:
    storage = _s3_storage(
        args,
        "Only S3 buckets have lifecycle rules; set OCRD_STORAGE_BACKEND=s3. In local storage,"
        " the CPU workers delete what has expired.",
    )
    storage.check()
    if args.apply and storage.lifecycle_problems():
        storage.add_lifecycle_rules()
    problems = storage.lifecycle_problems()
    if problems:
        hint = "" if args.apply else " Add the missing rules with --apply."
        raise ConfigurationError(" ".join(problems) + hint)
    print("The bucket's lifecycle rules delete documents and artifacts soon after 7 days.")
    return 0


def _exit_with_0_on_sigterm() -> None:
    """Let the process end in order after uvicorn, which shuts down on SIGTERM and raises it again.

    Without a handler, that would end the process before the last spans and logs are exported,
    and with another exit code.
    """

    def stop(*_: object) -> NoReturn:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)


def _run_server(name: str, new_app: Callable[[], ASGIApp], args: argparse.Namespace) -> None:
    """Serve the application at ``--host`` and ``--port``, with the telemetry of service ``name``."""
    import uvicorn

    from .telemetry.setup import telemetry

    _exit_with_0_on_sigterm()
    with telemetry(name):
        # Requests are logged by the application. uvicorn would log addresses and queries, also
        # those of WebSocket requests, which none of the services serves.
        uvicorn.run(
            new_app(), host=args.host, port=args.port, log_config=None, access_log=False, ws="none"
        )


def cmd_serve(args: argparse.Namespace) -> int:
    _load_env_file(args.env_file)
    from .api import ApiSettings, create_app

    _run_server("ocrd-api", lambda: create_app(ApiSettings.from_env()), args)
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    _load_env_file(args.env_file)
    from .web import WebSettings, create_app
    from .web.preview import shield_this_process

    shield_this_process()
    _run_server("ocrd-web", lambda: create_app(WebSettings.from_env()), args)
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    _load_env_file(args.env_file)
    from .mcp_server import McpSettings, create_app

    _run_server("ocrd-mcp", lambda: create_app(McpSettings.from_env()), args)
    return 0


def needs_office(environ: Mapping[str, str]) -> bool:
    """Whether a CPU worker waits for LibreOffice before it takes documents."""
    value = environ.get("OCRD_OFFICE_CONVERSION", "").strip().lower() or "required"
    if value not in ("required", "optional"):
        raise ConfigurationError(f"OCRD_OFFICE_CONVERSION must be required or optional, got {value!r}")
    return value == "required"


def cmd_worker(args: argparse.Namespace) -> int:
    if ("gpu" in args.role) != (args.engine is not None):
        raise CliUsageError("--engine chooses the gpu role's engine: give both, or neither")
    _load_env_file(args.env_file)
    from .database import database_url_from_env, open_database
    from .job_claims import JobClaims
    from .job_queue import RedisJobQueue, redis_url_from_env
    from .retention import GarbageCollector, Retention
    from .storage import open_storage, storage_settings_from_env
    from .telemetry.health import Dependency, Readiness
    from .telemetry.instrumented import InstrumentedStorage
    from .telemetry.service_checks import service_checks
    from .telemetry.setup import telemetry
    from .telemetry.worker_http import serving_health
    from .webhook_delivery import WebhookDeliverer, WebhookSender
    from .webhooks import WebhookOutbox
    from .worker import CPU_STAGES, GPU_STAGES, Worker

    with telemetry("ocrd-worker"):
        queue = RedisJobQueue.from_url(redis_url_from_env())
        storage = open_storage(storage_settings_from_env())
        webhook_sender = WebhookSender.from_env()
        converter = OfficeConverter.from_env()
        on_cpu = "cpu" in args.role
        office_needed = on_cpu and needs_office(os.environ)
        engine = None if args.engine is None else _engine(args.engine)
        database = open_database(database_url_from_env())
        try:
            checks = service_checks(database, queue, storage)
            optional = {}
            if office_needed:
                checks[Dependency.OFFICE_CONVERTER] = lambda: _check_office(converter)
            elif on_cpu:
                optional[Dependency.OFFICE_CONVERTER] = converter.check
            if engine is not None:
                checks[Dependency.ENGINE] = engine.check
            readiness = Readiness(checks, optional=optional)
            webhooks = WebhookDeliverer(WebhookOutbox(database), webhook_sender)
            garbage = GarbageCollector(Retention(database, InstrumentedStorage(storage)))
            worker = Worker(
                JobClaims(database, queue),
                storage,
                queue,
                stages=(CPU_STAGES if on_cpu else ())
                + (GPU_STAGES if "gpu" in args.role else ()),
                limits=IngestLimits.from_env(),
                engine=engine,
                office_converter=converter,
                readiness=readiness,
            )
            for stop_signal in (signal.SIGINT, signal.SIGTERM):
                signal.signal(stop_signal, lambda *_: worker.stop())
            if on_cpu:
                _report_missing_pdf_renderer()
            with (
                serving_health(readiness, args.http_host, args.http_port) as port,
                webhooks.running() if on_cpu else nullcontext(),
                garbage.running() if on_cpu else nullcontext(),
            ):
                _log.info("The worker's health and metrics are on %s port %d", args.http_host, port)
                worker.run()
        finally:
            database.dispose()
    return 0


def _report_missing_pdf_renderer() -> None:
    """Log that this worker cannot make reflowed PDFs, if that is so.

    It still takes jobs: only that output fails, and it would not come back by itself.
    """
    try:
        check_pdf_renderer()
    except PdfRendererUnavailableError as exc:
        _log.error("Jobs that ask for a reflowed PDF will not get one from this worker. %s", exc)


def _check_office(converter: OfficeConverter) -> Mapping[str, object]:
    try:
        return converter.check()
    except OfficeConverterUnavailableError as exc:
        raise OfficeConverterUnavailableError(
            f"{exc}. Until this is fixed, this worker takes no new documents; to let it take them"
            " and fail only Word documents, set OCRD_OFFICE_CONVERSION=optional"
        ) from exc


def _add_service_commands(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    env_file = argparse.ArgumentParser(add_help=False)
    env_file.add_argument(
        "--env-file",
        type=Path,
        help="Read settings from this .env file; variables already in the environment take precedence",
    )
    serve = sub.add_parser(
        "serve",
        parents=[env_file],
        help="Run the HTTP API (needs OCRD_DATABASE_URL, OCRD_REDIS_URL and OCRD_STORAGE_DIR, or OCRD_S3_* settings;"
        " seeds OCRD_BOOTSTRAP_ADMIN_KEY if set)",
    )
    serve.add_argument("--host", default="127.0.0.1", help="Address to listen on (default: 127.0.0.1)")
    serve.add_argument("--port", type=int, default=8000, help="Port to listen on (default: 8000)")
    serve.set_defaults(func=_service_command(cmd_serve))

    web = sub.add_parser(
        "web",
        parents=[env_file],
        help="Run the web UI, a client of the HTTP API (needs OCRD_WEB_API_URL, OCRD_WEB_API_KEY"
        " and OCRD_WEB_ADMIN_PASSWORD)",
    )
    web.add_argument("--host", default="127.0.0.1", help="Address to listen on (default: 127.0.0.1)")
    web.add_argument("--port", type=int, default=8080, help="Port to listen on (default: 8080)")
    web.set_defaults(func=_service_command(cmd_web, "web"))

    mcp = sub.add_parser(
        "mcp",
        parents=[env_file],
        help="Run the MCP server for agents, a client of the HTTP API (needs OCRD_MCP_API_URL)."
        " Agents connect to /mcp with their own API keys",
    )
    mcp.add_argument("--host", default="127.0.0.1", help="Address to listen on (default: 127.0.0.1)")
    mcp.add_argument("--port", type=int, default=8090, help="Port to listen on (default: 8090)")
    mcp.set_defaults(func=_service_command(cmd_mcp, "mcp"))

    worker = sub.add_parser(
        "worker",
        parents=[env_file],
        help="Run queued parsing jobs until stopped (needs the same settings as serve)",
    )
    worker.add_argument(
        "--role",
        action="append",
        choices=["cpu", "gpu"],
        required=True,
        help="cpu ingests documents, exports artifacts, delivers webhooks (see"
        " OCRD_WEBHOOK_ALLOWED_NETWORKS in the README) and deletes what has expired; gpu runs"
        " the OCR engine. Every job"
        " needs both, in one worker (repeat the option) or in several",
    )
    worker.add_argument(
        "--engine",
        choices=_ENGINES,
        help="OCR engine for the gpu role, which has no default: fixture returns made-up text"
        " for tests, paddleocr-vl reads the document",
    )
    worker.add_argument(
        "--http-host",
        default="127.0.0.1",
        help="Address that serves /healthz, /readyz and /metrics (default: 127.0.0.1)",
    )
    worker.add_argument(
        "--http-port",
        type=int,
        default=8001,
        help="Port that serves them; each worker on a host needs its own, and 0 picks a free one"
        " (default: 8001)",
    )
    worker.set_defaults(func=_service_command(cmd_worker))

    db = sub.add_parser("db", help="Operator commands for the service database")
    db_sub = db.add_subparsers(dest="db_command", required=True)
    upgrade = db_sub.add_parser(
        "upgrade",
        parents=[env_file],
        help="Create or upgrade the schema of the OCRD_DATABASE_URL database; run it before the"
        " first start and after installing a new version",
    )
    upgrade.set_defaults(func=_service_command(cmd_db_upgrade))

    storage = sub.add_parser("storage", help="Operator commands for the storage of documents")
    storage_sub = storage.add_subparsers(dest="storage_command", required=True)
    create_bucket = storage_sub.add_parser(
        "create-bucket",
        parents=[env_file],
        help="Create the OCRD_S3_BUCKET bucket if it does not exist",
    )
    create_bucket.set_defaults(func=_service_command(cmd_storage_create_bucket))
    lifecycle = storage_sub.add_parser(
        "lifecycle",
        parents=[env_file],
        help="Check that the S3 bucket itself deletes objects after 7 days, in case the workers"
        " cannot",
    )
    lifecycle.add_argument(
        "--apply",
        action="store_true",
        help="Add the missing lifecycle rules to the bucket; its other rules are kept",
    )
    lifecycle.set_defaults(func=_service_command(cmd_storage_lifecycle))

    keys = sub.add_parser("keys", help="Operator commands for API keys")
    keys_sub = keys.add_subparsers(dest="keys_command", required=True)
    token = keys_sub.add_parser(
        "token",
        help="Print a new random API key token for OCRD_BOOTSTRAP_ADMIN_KEY (stores nothing)",
    )
    token.set_defaults(func=_service_command(cmd_keys_token))
    create_admin = keys_sub.add_parser(
        "create-admin",
        parents=[env_file],
        help="Create an admin API key in the OCRD_DATABASE_URL database and print its token once",
    )
    create_admin.add_argument("--name", default="operator-admin", help="Key name (default: operator-admin)")
    create_admin.set_defaults(func=_service_command(cmd_keys_create_admin))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ocrd-v2",
        description=(
            "Local OCRd parsing CLI (PDF, TIFF, JPEG, PNG, DOC, or DOCX to JSON, TXT,"
            " Markdown, or PDF)."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    parse = sub.add_parser(
        "parse",
        help="Parse a PDF, TIFF, JPEG, PNG, DOC, or DOCX into JSON, TXT, Markdown, and/or PDF"
        " outputs",
    )
    parse.add_argument(
        "input",
        type=Path,
        help="Input PDF, TIFF, JPEG, PNG, DOC, or DOCX file (Word documents are converted with"
        " sandboxed LibreOffice; see OCRD_SOFFICE_PATH, OCRD_SOFFICE_TIMEOUT, OCRD_OFFICE_SANDBOX)."
        " Size, page and other limits come from OCRD_MAX_* variables (see README)",
    )
    names = ",".join(fmt.name for fmt in _OUTPUT_FORMATS)
    defaults = ",".join(fmt.name for fmt in _OUTPUT_FORMATS if fmt.default)
    parse.add_argument(
        "--out-dir",
        type=Path,
        help="Directory for " + " / ".join(f"<stem>{fmt.extension}" for fmt in _OUTPUT_FORMATS),
    )
    parse.add_argument(
        "--outputs",
        help=f"Comma-separated output selection: {names} (default: {defaults} with --out-dir)",
    )
    for fmt in _OUTPUT_FORMATS:
        parse.add_argument(fmt.flag, dest=fmt.dest, type=Path, help=fmt.help)
    parse.add_argument(
        "--dpi",
        type=float,
        help="Scan resolution for the searchable PDF page size (default: the image's own dpi when"
        " plausible, else 300)",
    )
    parse.add_argument(
        "--pdfa",
        action="store_true",
        help="Write the searchable PDF as PDF/A-2b (validated before it is written)",
    )
    parse.add_argument(
        "--engine",
        choices=_ENGINES,
        default="fixture",
        help="Engine adapter (default: deterministic fixture)",
    )
    parse.add_argument(
        "--language",
        action="append",
        default=[],
        help="Language hint (repeatable or comma-separated, e.g. fra,ara)",
    )
    parse.add_argument(
        "--options-json",
        default="{}",
        help="Engine options as a JSON object (default: {})",
    )
    parse.set_defaults(func=cmd_parse)
    _add_service_commands(sub)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.func(args))
    except CliUsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ServiceFailedError:
        return 1
    except (OcrdError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
