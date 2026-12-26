"""PaddleOCR-VL-1.8 engine adapter for the warm vLLM server in ADR 0002."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import signal
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from lxml import html  # type: ignore[import-untyped]

from .canonical import Block, BlockType, EngineMetadata, TextLine
from .engine_port import EnginePageResult, EngineRequest, EngineResult, NormalizedPage
from .errors import EngineContractError, EngineUnavailableError
from .sanitize import escape_markdown_text
from .secret_settings import secret_from_env

_MODEL = "PaddlePaddle/PaddleOCR-VL-1.8"
_MODEL_REVISION = "7ce6ff8e4aac449e61f6086641912161b09216ae"
_SERVED_MODEL = "PaddleOCR-VL-1.8-0.9B"
_SERVER_MODEL_ID = re.compile(
    rf"{re.escape(_SERVED_MODEL)}@{_MODEL_REVISION}"
    r"\+gpu=(?P<gpu>[^+]+)\+seqs=(?P<seqs>\d+)\+batch=(?P<batch>\d+)"
)
_VLLM_VERSION = "0.19.0"
_PADDLEOCR_VL_VERSION = "v1.8"
_PADDLE_PACKAGES = {"paddleocr": "3.8.0", "paddlex": "3.8.0", "paddlepaddle": "3.3.1"}
_LANGID_VERSION = "0.4.0"
_LAYOUT_MODEL = "PP-DocLayoutV4"
_LAYOUT_WEIGHTS = "7d05848c1c8639b11c550b3579c46050079489d1dceb236e84c373ba29cbcc8b"
_LINE_DETECTOR = "PP-OCRv6_medium_det"
_LATIN_RECOGNIZER = "PP-OCRv6_medium_rec"
_ARABIC_RECOGNIZER = "arabic_PP-OCRv5_mobile_rec"
_OVERLAY_WEIGHTS = {
    _LINE_DETECTOR: "85218d2e3d98f5a21c58b4220627be923a97aee5db3cc71f39536ab31ac53960",
    _LATIN_RECOGNIZER: "1b01c79a914587933f615569e75de54f2e638ebb5d3f3b3c1b38c24ede8c7319",
    _ARABIC_RECOGNIZER: "4b4271fd1dd89a40b2056e1a42e58de7c0df2fdcf1a97ca9a8916d7ec45f9143",
}
_PINS = (
    _MODEL_REVISION, _VLLM_VERSION, _PADDLEOCR_VL_VERSION, _PADDLE_PACKAGES, _LANGID_VERSION,
    _LAYOUT_WEIGHTS, _OVERLAY_WEIGHTS,
)
_PINS_DIGEST = hashlib.sha256(json.dumps(_PINS, sort_keys=True).encode()).hexdigest()
_ENGINE_VERSION = f"{_PADDLEOCR_VL_VERSION}-{_PINS_DIGEST[:16]}"
"""Changes with every pinned model and package. The devices and the server's budgets are left
out: they are tuning, not another engine."""

_TYPES: dict[str, BlockType] = {
    "doc_title": "heading",
    "paragraph_title": "heading",
    "text": "paragraph",
    "abstract": "paragraph",
    "content": "paragraph",
    "reference": "paragraph",
    "reference_content": "paragraph",
    "aside_text": "text",
    "figure_title": "caption",
    "caption": "caption",
    "image": "figure",
    "chart": "figure",
    "seal": "figure",
    "header_image": "figure",
    "footer_image": "figure",
    "footnote": "footnote",
    "vision_footnote": "footnote",
    "header": "header",
    "footer": "footer",
    "number": "page_number",
    "formula_number": "text",
    "table": "table",
    "display_formula": "formula",
    "inline_formula": "formula",
    "formula": "formula",
    "list": "list",
}
_ARABIC = re.compile(r"[\u0600-\u06ff\u0750-\u077f\u0870-\u08ff]")
_LATIN_LANGUAGES = {"en": "eng", "fr": "fra"}
_HINT_CODES = {**_LATIN_LANGUAGES, "ar": "ara", "ara": "ara", "eng": "eng", "fra": "fra"}


def _bounded_box(coords: Sequence[float], page: NormalizedPage) -> list[float]:
    x0, y0, x1, y1 = map(float, coords)
    if not all(map(math.isfinite, (x0, y0, x1, y1))) or x1 < x0 or y1 < y0:
        raise ValueError("invalid OCR bounding box")
    return [
        min(max(x0, 0.0), page.width),
        min(max(y0, 0.0), page.height),
        min(max(x1, 0.0), page.width),
        min(max(y1, 0.0), page.height),
    ]


def _contains_arabic(text: str) -> bool:
    return any(char.isalpha() for char in _ARABIC.findall(text))


def _language(text: str, classify: Callable[[str], str]) -> str | None:
    if _contains_arabic(text):
        return "ara"
    if any(char.isascii() and char.isalpha() for char in text):
        return _LATIN_LANGUAGES.get(classify(text))
    return None


def _table_text(markup: str) -> str:
    table = html.fragment_fromstring(markup, create_parent=True)
    rows = [
        "\t".join(" ".join(cell.text_content().split()) for cell in row.xpath("./th | ./td"))
        for row in table.xpath(".//table//tr")
    ]
    return "\n".join(rows)


def _blocks(
    result: dict[str, Any], page: NormalizedPage, classify: Callable[[str], str]
) -> list[Block]:
    blocks = []
    # PaddleX emits the layout's final order in the list. Its block_order counter
    # excludes headers, footnotes and other labels that we retain in that order.
    for order, item in enumerate(result["parsing_res_list"]):
        label = item["block_label"]
        kind = _TYPES.get(label, "other")
        text = item["block_content"].strip()
        table_html = markdown = latex = None
        if kind == "table" and "<table" in text.lower():
            table_html = text
            text = _table_text(table_html)
        elif kind == "formula":
            for left, right in (("$$", "$$"), (r"\[", r"\]"), (r"\(", r"\)"), ("$", "$")):
                if text.startswith(left) and text.endswith(right):
                    text = text[len(left):-len(right)].strip()
                    break
            latex = text or None
        elif label == "doc_title" and text:
            markdown = "# " + escape_markdown_text(" ".join(text.split()))
        blocks.append(
            Block(
                id=f"p{page.index}-b{order}",
                type=kind,
                bbox=_bounded_box(item["block_bbox"], page),
                reading_order=order,
                text=text,
                html=table_html,
                latex=latex,
                markdown=markdown,
                language=None if kind == "formula" else _language(text, classify),
            )
        )
    return blocks


def _check_packages() -> None:
    """Raise :class:`EngineUnavailableError` unless the pinned packages are installed."""
    try:
        for package, expected in {**_PADDLE_PACKAGES, "py3langid": _LANGID_VERSION}.items():
            if package == "paddlepaddle":
                try:
                    installed = version("paddlepaddle")
                except PackageNotFoundError:
                    installed = version("paddlepaddle-gpu")
            else:
                installed = version(package)
            if installed != expected:
                raise EngineUnavailableError(f"expected {package}=={expected}; found {installed}")
    except PackageNotFoundError as exc:
        raise EngineUnavailableError(
            "install ocrd-v2[paddle] and PaddlePaddle 3.3.1; see README GPU setup"
        ) from exc


def _verify_model(models_dir: Path, name: str, expected_digest: str) -> Path:
    model_dir = models_dir / name
    try:
        with (model_dir / "inference.pdiparams").open("rb") as weights:
            digest = hashlib.file_digest(weights, "sha256").hexdigest()
    except OSError as exc:
        raise EngineUnavailableError(
            f"missing or unreadable {name} weights in {model_dir}; see README GPU setup"
        ) from exc
    if digest != expected_digest:
        raise EngineUnavailableError(f"{name} weights in {model_dir} do not match the pinned SHA-256")
    return model_dir


def _line_block(box: list[float], blocks: list[Block]) -> tuple[Block | None, str | None]:
    x0, y0, x1, y1 = box
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    containing = []
    centered = []
    for block in blocks:
        bx0, by0, bx1, by1 = block.bbox
        if bx0 <= x0 and x1 <= bx1 and by0 <= y0 and y1 <= by1:
            containing.append(block)
        if bx0 <= cx <= bx1 and by0 <= cy <= by1:
            centered.append(block)
    candidates = containing or centered
    if not candidates:
        return None, None
    # Prefer a specific region (e.g. a caption contained in a figure).
    block = min(
        candidates,
        key=lambda item: (item.bbox[2] - item.bbox[0]) * (item.bbox[3] - item.bbox[1]),
    )
    return block, block.id if containing else None


def _order_overlay_lines(lines: list[TextLine], page_width: int) -> list[TextLine]:
    """Read separated columns as units, keeping spanning lines above or below."""
    rtl = sum(line.language == "ara" for line in lines) > len(lines) / 2
    # As in the Phase 0 overlay, group near-aligned lines into rows. Scale the
    # tolerances from the 1240-pixel corpus width.
    scale = page_width / 1240

    def row_key(line: TextLine) -> tuple[int, float]:
        return round(line.bbox[1] / (6 * scale)), -line.bbox[2] if rtl else line.bbox[0]

    middle = page_width / 2
    spanning, left, right = [], [], []
    for line in lines:
        x0, _, x1, _ = line.bbox
        if x0 < middle - 10 * scale and x1 > middle + 10 * scale:
            spanning.append(line)
        elif (x0 + x1) / 2 < middle:
            left.append(line)
        else:
            right.append(line)
    if (
        len(left) < 2 or len(right) < 2
        or max(line.bbox[2] for line in left) > min(line.bbox[0] for line in right) + 24 * scale
    ):
        return sorted(lines, key=row_key)
    first_column_top = min(line.bbox[1] for line in left + right)
    before = [line for line in spanning if line.bbox[3] <= first_column_top + 12 * scale]
    after = [line for line in spanning if line.bbox[3] > first_column_top + 12 * scale]
    first, second = (right, left) if rtl else (left, right)
    return [line for group in (before, first, second, after) for line in sorted(group, key=row_key)]


class _Overlay:
    def __init__(self, model_dirs: dict[str, Path], device: str, cpu_threads: int) -> None:
        from paddleocr import PaddleOCR, TextRecognition  # type: ignore[import-not-found,import-untyped]
        from paddlex.inference.pipelines.components import CropByPolys  # type: ignore[import-not-found,import-untyped]

        settings = {"device": device, "cpu_threads": cpu_threads, "enable_mkldnn": False}
        self._latin = PaddleOCR(
            text_detection_model_name=_LINE_DETECTOR,
            text_detection_model_dir=str(model_dirs[_LINE_DETECTOR]),
            text_recognition_model_name=_LATIN_RECOGNIZER,
            text_recognition_model_dir=str(model_dirs[_LATIN_RECOGNIZER]),
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
            return_word_box=False,
            **settings,
        )
        self._arabic = TextRecognition(
            model_name=_ARABIC_RECOGNIZER,
            model_dir=str(model_dirs[_ARABIC_RECOGNIZER]),
            **settings,
        )
        self._crop = CropByPolys(det_box_type="quad")

    def lines(
        self,
        image: Any,
        page: NormalizedPage,
        blocks: list[Block],
        classify: Callable[[str], str],
        language_hints: tuple[str, ...],
    ) -> list[TextLine]:
        (latin,) = self._latin.predict(image)
        polygons = latin["rec_polys"]
        if not len(polygons):
            return []
        # Use the same detection for both recognizers. The script of a line can
        # differ from its surrounding block, including within a single block.
        crops = self._crop(image, polygons)
        arabic = self._arabic.predict(crops, batch_size=6)
        hints = {_HINT_CODES[hint.lower()] for hint in language_hints if hint.lower() in _HINT_CODES}
        fallback_language = next(iter(hints)) if len(hints) == 1 else None
        lines = []
        for poly, text, confidence, arabic_result in zip(
            polygons, latin["rec_texts"], latin["rec_scores"], arabic, strict=True
        ):
            xs, ys = zip(*poly, strict=True)
            box = _bounded_box((min(xs), min(ys), max(xs), max(ys)), page)
            if box[0] == box[2] or box[1] == box[3]:
                continue
            block, block_id = _line_block(box, blocks)
            text = " ".join(text.split())
            arabic_text = " ".join(arabic_result["rec_text"].split())
            if _contains_arabic(arabic_text):
                # Prefer the Arabic result unless the primary text independently
                # corroborates a Latin line here, even within a mixed block.
                primary_text = " ".join(block.text.casefold().split()) if block is not None else ""
                corroborated_latin = (
                    any(char.isascii() and char.isalpha() for char in text)
                    and f" {text.casefold()} " in f" {primary_text} "
                )
                if not corroborated_latin:
                    text = arabic_text
                    confidence = arabic_result["rec_score"]
            if not text:
                continue
            block_language = block.language if block is not None else None
            lines.append(
                TextLine(
                    text=text,
                    bbox=box,
                    reading_order=0,
                    language=_language(text, classify) or block_language or fallback_language,
                    confidence=float(confidence),
                    block_id=block_id,
                )
            )
        lines = _order_overlay_lines(lines, page.width)
        for order, line in enumerate(lines):
            line.reading_order = order
        return lines


def _hand_over_logs() -> None:
    """Let the application format the libraries' logs, and withhold what may quote a document.

    When they are imported, both libraries make their loggers write to stderr themselves.
    """
    for name in ("paddleocr", "paddlex"):
        logger = logging.getLogger(name)
        for handler in logger.handlers[:]:
            logger.removeHandler(handler)
        logger.propagate = True


@contextmanager
def _keeping_signal_handlers() -> Iterator[None]:
    """Put our handlers back once Paddle has been imported, which takes a fraction of a second.

    Paddle then installs one for SIGTERM in C++, which ends the process at once. A worker would
    lose its page and an attempt at the job whenever it is stopped. Loading models installs none.
    """
    try:
        yield
    finally:
        if threading.current_thread() is threading.main_thread():  # only it can set handlers
            for number in (signal.SIGINT, signal.SIGTERM):
                handler = signal.getsignal(number)  # what Python knows, which Paddle does not change
                if handler is not None:
                    signal.signal(number, handler)


def _cannot_initialize() -> EngineUnavailableError:
    return EngineUnavailableError("cannot initialize the pinned PaddleOCR pipelines")


class PaddleOCREngine:
    """Reuse one PaddleOCR pipeline per adapter against the pinned warm server.

    Construction is cheap; the first parse verifies and loads the local models.
    A worker can share an instance between calls; Paddle predictors are serialized,
    while PaddleOCR batches VLM block requests to vLLM within each page.
    """

    name = "paddleocr-vl"
    version = _ENGINE_VERSION

    def __init__(
        self,
        *,
        server_url: str = "http://127.0.0.1:8118/v1",
        api_key: str | None = None,
        models_dir: Path | str | None = None,
        layout_device: str = "cpu",
        overlay_device: str = "cpu",
        vl_rec_max_concurrency: int = 8,
        cpu_threads: int = 4,
    ) -> None:
        url_error = "OCRD_VLLM_URL must be an HTTP(S) URL ending in /v1"
        try:
            url = urlsplit(server_url.rstrip("/"))
            port = url.port
        except ValueError as exc:
            raise EngineUnavailableError(url_error) from exc
        if (
            url.scheme not in ("http", "https") or not url.hostname
            or port == 0 or url.path != "/v1" or url.query or url.fragment or url.username is not None
        ):
            raise EngineUnavailableError(url_error)
        if not 1 <= vl_rec_max_concurrency <= 32 or cpu_threads < 1:
            raise EngineUnavailableError("vLLM client concurrency must be 1–32 and CPU threads positive")
        self._server_url = url.geturl()
        self._api_key = api_key
        self._models_dir = (
            Path(models_dir).expanduser() if models_dir is not None
            else Path.home() / ".paddlex" / "official_models"
        )
        self._layout_device = layout_device
        self._overlay_device = overlay_device
        self._vl_rec_max_concurrency = vl_rec_max_concurrency
        self._cpu_threads = cpu_threads
        self._lock = threading.Lock()
        self._pipeline: Any = None
        self._load_failure: Exception | None = None
        self._model_dirs: dict[str, Path] | None = None
        self._overlay: _Overlay
        self._classify: Callable[[str], str]
        self._server_config: dict[str, int | float]

    @classmethod
    def from_env(cls) -> PaddleOCREngine:
        try:
            concurrency = int(os.getenv("OCRD_VL_REC_MAX_CONCURRENCY", "8"))
            threads = int(os.getenv("OCRD_PADDLE_CPU_THREADS", "4"))
        except ValueError as exc:
            raise EngineUnavailableError(
                "OCRD_VL_REC_MAX_CONCURRENCY and OCRD_PADDLE_CPU_THREADS must be integers"
            ) from exc
        return cls(
            server_url=os.getenv("OCRD_VLLM_URL", "http://127.0.0.1:8118/v1"),
            api_key=secret_from_env(os.environ, "OCRD_VLLM_API_KEY").strip() or None,
            models_dir=os.getenv("OCRD_PADDLE_MODELS_DIR"),
            layout_device=os.getenv("OCRD_LAYOUT_DEVICE", "cpu"),
            overlay_device=os.getenv("OCRD_OVERLAY_DEVICE", "cpu"),
            vl_rec_max_concurrency=concurrency,
            cpu_threads=threads,
        )

    def _check_server(self) -> tuple[str, dict[str, int | float]]:
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        root = self._server_url.removesuffix("/v1")
        try:
            # For some seconds after its model has died, the server still answers everything else.
            with urlopen(Request(root + "/health", headers=headers), timeout=10):
                pass
            version_request = Request(root + "/version", headers=headers)
            with urlopen(version_request, timeout=10) as response:
                server_version = json.load(response)["version"]
            with urlopen(Request(self._server_url + "/models", headers=headers), timeout=10) as response:
                models = json.load(response)["data"]
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise EngineUnavailableError(
                "cannot verify the vLLM server; check OCRD_VLLM_URL and start the pinned server"
            ) from exc
        if server_version != _VLLM_VERSION:
            raise EngineUnavailableError(f"expected vLLM {_VLLM_VERSION}; use the pinned server launcher")
        try:
            (model,) = models
            model_id = model["id"]
            match = _SERVER_MODEL_ID.fullmatch(model_id)
            if match is None:
                raise ValueError("unrecognized model ID")
            config = {
                "gpu_memory_utilization": float(match["gpu"]),
                "max_num_seqs": int(match["seqs"]),
                "max_num_batched_tokens": int(match["batch"]),
                "max_model_len": int(model["max_model_len"]),
            }
            if not 0 < config["gpu_memory_utilization"] <= 1 or min(config.values()) <= 0:
                raise ValueError("invalid inference budget")
        except (KeyError, TypeError, ValueError) as exc:
            raise EngineUnavailableError(
                f"expected only the pinned {_SERVED_MODEL} deployment; use the pinned server launcher"
            ) from exc
        return model_id, config

    def _verified_models(self) -> dict[str, Path]:
        """The directories of the local models, whose weights are hashed only once."""
        if self._model_dirs is None:
            weights = {_LAYOUT_MODEL: _LAYOUT_WEIGHTS, **_OVERLAY_WEIGHTS}
            self._model_dirs = {
                name: _verify_model(self._models_dir, name, digest)
                for name, digest in weights.items()
            }
        return self._model_dirs

    def check(self) -> Mapping[str, object]:
        """The model, its versions and the server's budgets, if pages can be read now.

        Raises :class:`EngineUnavailableError` if the packages, the weights or the server are
        not the pinned ones, or if the pipelines could not be loaded: that takes a restart.
        """
        if self._load_failure is not None:
            # A new error each time: an error's traceback grows whenever it is raised again.
            raise _cannot_initialize() from self._load_failure
        _check_packages()
        _, server_config = self._check_server()
        self._verified_models()
        return {
            "name": self.name,
            "model": _MODEL,
            "model_revision": _MODEL_REVISION,
            "version": self.version,
            "vllm": _VLLM_VERSION,
            **server_config,
        }

    def _load(self) -> None:
        _check_packages()
        model_id, server_config = self._check_server()
        model_dirs = self._verified_models()
        try:
            from paddleocr import PaddleOCRVL  # type: ignore[import-not-found,import-untyped]
            from py3langid.langid import MODEL_FILE, LanguageIdentifier  # type: ignore[import-not-found,import-untyped]

            # Before the models are loaded, which takes seconds and would import it otherwise.
            with _keeping_signal_handlers():
                import paddle  # type: ignore[import-not-found,import-untyped]  # noqa: F401

            _hand_over_logs()
            detector = LanguageIdentifier.from_model_file(MODEL_FILE)
            detector.set_languages(list(_LATIN_LANGUAGES))
            pipeline = PaddleOCRVL(
                pipeline_version=_PADDLEOCR_VL_VERSION,
                layout_detection_model_name=_LAYOUT_MODEL,
                layout_detection_model_dir=str(model_dirs[_LAYOUT_MODEL]),
                vl_rec_backend="vllm-server",
                vl_rec_server_url=self._server_url,
                vl_rec_api_model_name=model_id,
                vl_rec_api_key=self._api_key,
                vl_rec_max_concurrency=self._vl_rec_max_concurrency,
                use_doc_orientation_classify=False,
                use_doc_unwarping=False,
                use_chart_recognition=False,
                use_seal_recognition=False,
                use_layout_deform=True,
                device=self._layout_device,
                enable_mkldnn=False,
                cpu_threads=self._cpu_threads,
            )
            overlay = _Overlay(model_dirs, self._overlay_device, self._cpu_threads)
        except Exception as exc:
            self._load_failure = exc
            raise _cannot_initialize() from exc
        self._load_failure = None
        self._classify = lambda text: detector.classify(text)[0]
        self._overlay = overlay
        self._server_config = server_config
        self._pipeline = pipeline

    def _parse_page(self, page: NormalizedPage, language_hints: tuple[str, ...]) -> EnginePageResult:
        try:
            import cv2  # type: ignore[import-not-found]
            import numpy as np  # type: ignore[import-not-found]

            image = cv2.imdecode(np.frombuffer(page.image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None or image.shape[:2] != (page.height, page.width):
                raise EngineContractError(f"invalid normalized image for page {page.index}")
            results = self._pipeline.predict(image)
        except EngineContractError:
            raise
        except Exception as exc:
            raise EngineUnavailableError(f"PaddleOCR-VL inference failed for page {page.index}") from exc
        try:
            (result,) = results
            blocks = _blocks(result.json["res"], page, self._classify)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise EngineContractError(f"invalid PaddleOCR-VL result for page {page.index}") from exc
        try:
            lines = self._overlay.lines(image, page, blocks, self._classify, language_hints)
        except (KeyError, TypeError, ValueError) as exc:
            raise EngineContractError(f"invalid PP-OCR overlay result for page {page.index}") from exc
        except Exception as exc:
            raise EngineUnavailableError(f"PP-OCR overlay failed for page {page.index}") from exc
        languages = [block.language for block in blocks] + [line.language for line in lines]
        return EnginePageResult(
            index=page.index,
            blocks=blocks,
            text_lines=lines,
            languages=list(dict.fromkeys(language for language in languages if language)),
        )

    def parse(self, request: EngineRequest) -> EngineResult:
        if request.options:
            raise EngineContractError("PaddleOCR-VL does not support per-request engine options")
        with self._lock:
            if self._pipeline is None:
                self._load()
            pages = [self._parse_page(page, request.language_hints) for page in request.pages]
        return EngineResult(
            engine=EngineMetadata(
                name=self.name,
                model=_MODEL,
                pipeline_version=_PADDLEOCR_VL_VERSION,
                config={
                    **_PADDLE_PACKAGES,
                    "model_revision": _MODEL_REVISION,
                    "vllm": _VLLM_VERSION,
                    "vllm_config": dict(self._server_config),
                    "layout_model": _LAYOUT_MODEL,
                    "layout_weights_sha256": _LAYOUT_WEIGHTS,
                    "layout_device": self._layout_device,
                    "use_layout_deform": True,
                    "enable_mkldnn": False,
                    "cpu_threads": self._cpu_threads,
                    "vl_rec_max_concurrency": self._vl_rec_max_concurrency,
                    "py3langid": _LANGID_VERSION,
                    "language_hints": list(request.language_hints),
                },
            ),
            overlay_engine=EngineMetadata(
                name="pp-ocrv6-overlay",
                model=" + ".join(_OVERLAY_WEIGHTS),
                pipeline_version="paddleocr-3.8.0",
                config={
                    **_PADDLE_PACKAGES,
                    "weights_sha256": dict(_OVERLAY_WEIGHTS),
                    "device": self._overlay_device,
                    "enable_mkldnn": False,
                    "cpu_threads": self._cpu_threads,
                    "granularity": "line",
                },
            ),
            pages=pages,
            languages=list(dict.fromkeys(language for page in pages for language in page.languages)),
        )
