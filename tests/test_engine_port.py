import hashlib
import io
import json

import pytest
from PIL import Image, ImageDraw

from ocrd_v2 import (
    SCHEMA_VERSION,
    Block,
    EngineContractError,
    EngineMetadata,
    EnginePageResult,
    EngineRequest,
    EngineResult,
    FixtureEngine,
    TextLine,
    canonical_to_json,
    canonical_to_txt,
    parse_bytes,
    parse_image,
    validate_canonical_document,
)


def scan_bytes(fmt: str, size: tuple[int, int]) -> bytes:
    image = Image.new("RGB", size, (250, 248, 240))
    ImageDraw.Draw(image).text((5, 5), "Scan", fill="black")
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


def png_bytes(size: tuple[int, int] = (120, 90)) -> bytes:
    return scan_bytes("PNG", size)


class RecordingEngine:
    def __init__(self) -> None:
        self.requests: list[EngineRequest] = []

    def parse(self, request: EngineRequest) -> EngineResult:
        self.requests.append(request)
        return EngineResult(
            engine=EngineMetadata(
                name="recording",
                model="recording-v1",
                pipeline_version="pipeline-1",
                config={"seen": True},
            ),
            pages=[
                EnginePageResult(
                    index=page.index,
                    blocks=[
                        Block(
                            id=f"p{page.index}-b0",
                            type="paragraph",
                            bbox=[1.0, 2.0, 30.0, 40.0],
                            reading_order=0,
                            text="اللغة العربية",
                        )
                    ],
                    languages=["ara"],
                )
                for page in request.pages
            ],
            languages=["ara"],
        )


def test_fixture_engine_parse_is_deterministic_and_validates_canonical_json():
    data = png_bytes()
    first = parse_bytes(data, name="scan.png")
    second = parse_bytes(data, name="scan.png")
    assert first.model_dump() == second.model_dump()
    document = validate_canonical_document(first.model_dump())
    assert document.schema_version == SCHEMA_VERSION
    assert document.document_id == "doc_" + hashlib.sha256(data).hexdigest()[:16]
    assert document.source.sha256 == hashlib.sha256(data).hexdigest()
    assert document.source.mime == "image/png"
    assert document.source.name == "scan.png"
    assert document.source.size_bytes == len(data)
    assert document.page_count == 1
    assert document.languages == ["fra", "ara"]
    assert document.engine.name == "fixture"
    assert document.engine.config["deterministic"] is True
    page = document.pages[0]
    assert (page.index, page.width, page.height) == (0, 120, 90)
    assert [block.reading_order for block in page.blocks] == [0, 1, 2, 3, 4, 5]
    assert page.blocks[2].text == "اللغة العربية جميلة"
    assert page.blocks[3].type == "table" and page.blocks[3].html.startswith("<table>")
    assert page.blocks[4].type == "formula" and page.blocks[4].latex == "E = mc^2"
    assert page.blocks[5].type == "figure"


def test_mislabeled_extension_uses_real_content_and_warns():
    data = png_bytes()
    document = parse_bytes(data, name="photo.jpg")
    assert document.source.mime == "image/png"
    assert document.source.name == "photo.jpg"
    assert document.pages[0].width == 120
    assert any("extension" in warning and "image/png" in warning for warning in document.warnings)


def test_engine_port_receives_normalized_pages_options_and_language_hints(tmp_path):
    image_path = tmp_path / "page.jpeg"
    image_path.write_bytes(scan_bytes("JPEG", (50, 70)))
    engine = RecordingEngine()
    document = parse_image(
        image_path,
        engine=engine,
        language_hints=["ara"],
        options={"mode": "fast"},
    )
    assert len(engine.requests) == 1
    request = engine.requests[0]
    assert len(request.pages) == 1
    assert request.pages[0].index == 0
    assert (request.pages[0].width, request.pages[0].height) == (50, 70)
    assert request.pages[0].mime_type == "image/png"
    assert request.language_hints == ("ara",)
    assert request.options == {"mode": "fast"}
    assert document.source.mime == "image/jpeg"
    assert document.engine.name == "recording"
    assert document.engine.model == "recording-v1"
    assert document.pages[0].blocks[0].text == "اللغة العربية"


def test_engine_port_violation_raises_contract_error():
    class EmptyEngine:
        def parse(self, request: EngineRequest) -> EngineResult:
            return EngineResult(
                engine=EngineMetadata(
                    name="bad", model="bad", pipeline_version="bad", config={}
                ),
                pages=[],
            )

    with pytest.raises(EngineContractError, match="page"):
        parse_bytes(png_bytes(), engine=EmptyEngine())


def test_engine_port_invalid_blocks_raise_contract_error():
    class DuplicateOrderEngine:
        def parse(self, request: EngineRequest) -> EngineResult:
            return EngineResult(
                engine=EngineMetadata(
                    name="bad",
                    model="bad",
                    pipeline_version="bad",
                    config={},
                ),
                pages=[
                    EnginePageResult(
                        index=0,
                        blocks=[
                            Block(
                                id="a",
                                type="paragraph",
                                bbox=[1.0, 1.0, 10.0, 10.0],
                                reading_order=0,
                                text="one",
                            ),
                            Block(
                                id="b",
                                type="paragraph",
                                bbox=[1.0, 20.0, 10.0, 30.0],
                                reading_order=0,
                                text="two",
                            ),
                        ],
                    )
                ],
            )

    with pytest.raises(EngineContractError, match="reading_order"):
        parse_bytes(png_bytes(), engine=DuplicateOrderEngine())


def test_engine_overlay_text_lines_and_metadata_reach_the_canonical_document():
    class OverlayEngine:
        def parse(self, request: EngineRequest) -> EngineResult:
            return EngineResult(
                engine=EngineMetadata(name="primary", model="m", pipeline_version="1"),
                overlay_engine=EngineMetadata(
                    name="pp-ocrv6-overlay", model="PP-OCRv6_medium", pipeline_version="3.8.0"
                ),
                pages=[
                    EnginePageResult(
                        index=0,
                        blocks=[
                            Block(
                                id="b0",
                                type="paragraph",
                                bbox=[1.0, 1.0, 100.0, 40.0],
                                reading_order=0,
                                text="اللغة العربية\nجميلة جدا",
                            )
                        ],
                        text_lines=[
                            TextLine(bbox=[1.0, 21.0, 100.0, 40.0], reading_order=1,
                                     text="جميلة جدا", block_id="b0"),
                            TextLine(bbox=[1.0, 1.0, 100.0, 20.0], reading_order=0,
                                     text="اللغة العربية", block_id="b0", language="ara"),
                        ],
                    )
                ],
            )

    document = parse_bytes(png_bytes(), engine=OverlayEngine())

    assert document.overlay_engine.name == "pp-ocrv6-overlay"
    lines = document.pages[0].text_lines_in_reading_order()
    assert [line.text for line in lines] == ["اللغة العربية", "جميلة جدا"]
    assert lines[0].language == "ara"


def test_overlay_engine_metadata_is_dropped_when_no_page_has_text_lines():
    class NoLinesEngine:
        def parse(self, request: EngineRequest) -> EngineResult:
            return EngineResult(
                engine=EngineMetadata(name="primary", model="m", pipeline_version="1"),
                overlay_engine=EngineMetadata(name="overlay", model="m", pipeline_version="1"),
                pages=[EnginePageResult(index=0)],
            )

    assert parse_bytes(png_bytes(), engine=NoLinesEngine()).overlay_engine is None


def test_engine_text_lines_without_overlay_engine_metadata_raise_contract_error():
    class AnonymousLinesEngine:
        def parse(self, request: EngineRequest) -> EngineResult:
            return EngineResult(
                engine=EngineMetadata(name="primary", model="m", pipeline_version="1"),
                pages=[
                    EnginePageResult(
                        index=0, text_lines=[TextLine(bbox=[1.0, 1.0, 9.0, 9.0], reading_order=0, text="x")]
                    )
                ],
            )

    with pytest.raises(EngineContractError, match="overlay_engine"):
        parse_bytes(png_bytes(), engine=AnonymousLinesEngine())


def test_engine_text_line_pointing_at_unknown_block_raises_contract_error():
    class DanglingLineEngine:
        def parse(self, request: EngineRequest) -> EngineResult:
            return EngineResult(
                engine=EngineMetadata(name="bad", model="bad", pipeline_version="bad"),
                pages=[
                    EnginePageResult(
                        index=0,
                        text_lines=[
                            TextLine(bbox=[1.0, 1.0, 9.0, 9.0], reading_order=0,
                                     text="x", block_id="nope")
                        ],
                    )
                ],
            )

    with pytest.raises(EngineContractError, match="(?s)invalid blocks or text lines.*block_id"):
        parse_bytes(png_bytes(), engine=DanglingLineEngine())


def test_fixture_engine_emits_overlay_lines_inside_their_blocks_in_reading_order():
    document = parse_bytes(png_bytes((1000, 1400)), name="scan.png")
    page = document.pages[0]
    blocks = {block.id: block for block in page.blocks}

    lines = page.text_lines_in_reading_order()

    assert document.overlay_engine is not None
    assert [line.text for line in lines] == [
        "Rapport de démonstration",
        "Ceci est un document de test déterministe.",
        "اللغة العربية جميلة",
        "Région Pages",
        "Nord 1250",
        "Sud 1420",
        "E = mc^2",
    ]
    for line in lines:
        x0, y0, x1, y1 = blocks[line.block_id].bbox
        assert x0 <= line.bbox[0] <= line.bbox[2] <= x1
        assert y0 <= line.bbox[1] <= line.bbox[3] <= y1


def test_canonical_to_json_is_utf8_json_with_metadata():
    document = parse_bytes(png_bytes(), name="scan.png")
    rendered = canonical_to_json(document)
    assert "اللغة العربية جميلة" in rendered
    parsed = json.loads(rendered)
    assert parsed["schema_version"] == SCHEMA_VERSION
    assert parsed["engine"]["name"] == "fixture"
    validate_canonical_document(parsed)


def test_canonical_to_txt_has_page_markers_and_reading_order():
    document = parse_bytes(png_bytes(), name="scan.png")
    # Put blocks out of list order to prove TXT sorts by reading_order.
    blocks = list(document.pages[0].blocks)
    document.pages[0].blocks = [blocks[1], blocks[0], *blocks[2:]]
    rendered = canonical_to_txt(document)
    assert rendered.startswith("===== Page 1 =====\n")
    assert "اللغة العربية جميلة" in rendered
    assert rendered.index("Rapport de démonstration") < rendered.index(
        "Ceci est un document de test déterministe."
    )
    assert "Région\tPages" in rendered
    assert rendered.endswith("\n")
