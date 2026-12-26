from copy import deepcopy

import pytest

from ocrd_v2 import (
    SCHEMA_VERSION,
    CanonicalDocumentError,
    canonical_document_json_schema,
    validate_canonical_document,
)


def sample_document_dict() -> dict:
    sha = "a" * 64
    return {
        "schema_version": SCHEMA_VERSION,
        "document_id": "doc_" + sha[:16],
        "source": {
            "sha256": sha,
            "mime": "image/png",
            "name": "sample.png",
            "size_bytes": 1234,
        },
        "page_count": 1,
        "languages": ["fra", "ara"],
        "warnings": [],
        "engine": {
            "name": "fixture",
            "model": "deterministic-fixture-v1",
            "pipeline_version": "fixture-1",
            "config": {"deterministic": True},
        },
        "pages": [
            {
                "index": 0,
                "width": 1000,
                "height": 1400,
                "warnings": [],
                "blocks": [
                    {
                        "id": "b0",
                        "type": "heading",
                        "bbox": [10.0, 20.0, 900.0, 80.0],
                        "reading_order": 0,
                        "text": "Titre",
                        "markdown": "## Titre",
                    },
                    {
                        "id": "b1",
                        "type": "table",
                        "bbox": [10.0, 100.0, 900.0, 300.0],
                        "reading_order": 1,
                        "text": "Région\tPages\nNord\t1250",
                        "markdown": "| Région | Pages |\n| --- | --- |\n| Nord | 1250 |",
                        "html": "<table><tr><td>Nord</td></tr></table>",
                    },
                    {
                        "id": "b2",
                        "type": "formula",
                        "bbox": [10.0, 320.0, 500.0, 400.0],
                        "reading_order": 2,
                        "text": "E = mc^2",
                        "latex": "E = mc^2",
                        "markdown": "$$E = mc^2$$",
                    },
                    {
                        "id": "b3",
                        "type": "paragraph",
                        "bbox": [10.0, 420.0, 900.0, 500.0],
                        "reading_order": 3,
                        "text": "اللغة العربية جميلة",
                        "language": "ara",
                    },
                ],
            }
        ],
    }


def test_validate_canonical_document_accepts_metadata_pages_and_format_fields():
    document = validate_canonical_document(sample_document_dict())
    assert document.schema_version == SCHEMA_VERSION
    assert document.source.sha256 == "a" * 64
    assert document.source.mime == "image/png"
    assert document.page_count == 1
    assert document.languages == ["fra", "ara"]
    assert document.engine.name == "fixture"
    assert document.engine.config == {"deterministic": True}
    page = document.pages[0]
    assert (page.index, page.width, page.height) == (0, 1000, 1400)
    assert [block.type for block in page.blocks] == [
        "heading",
        "table",
        "formula",
        "paragraph",
    ]
    assert page.blocks[1].html.startswith("<table>")
    assert page.blocks[2].latex == "E = mc^2"
    assert page.blocks[3].text == "اللغة العربية جميلة"


def test_canonical_document_json_schema_exposes_required_fields():
    schema = canonical_document_json_schema()
    assert schema["type"] == "object"
    for field in (
        "schema_version",
        "document_id",
        "source",
        "page_count",
        "languages",
        "warnings",
        "engine",
        "pages",
    ):
        assert field in schema["properties"]


def test_validate_rejects_unknown_schema_version():
    data = sample_document_dict()
    data["schema_version"] = "0.0.0"
    with pytest.raises(CanonicalDocumentError, match="schema_version"):
        validate_canonical_document(data)


def test_validate_rejects_page_count_mismatch():
    data = sample_document_dict()
    data["page_count"] = 2
    with pytest.raises(CanonicalDocumentError, match="page_count"):
        validate_canonical_document(data)


def test_validate_rejects_pages_out_of_sequence():
    data = sample_document_dict()
    data["pages"][0]["index"] = 1
    with pytest.raises(CanonicalDocumentError, match="page"):
        validate_canonical_document(data)


def test_validate_rejects_presentation_form_arabic_text():
    data = sample_document_dict()
    data["pages"][0]["blocks"][3]["text"] = "ﺔﻴﺒﺮﻌﻟﺍ ﺔﻐﻠﻟﺍ"
    with pytest.raises(CanonicalDocumentError, match="presentation"):
        validate_canonical_document(data)


def test_validate_rejects_duplicate_reading_order_and_invalid_bbox():
    data = sample_document_dict()
    data["pages"][0]["blocks"][1]["reading_order"] = 0
    with pytest.raises(CanonicalDocumentError, match="reading_order"):
        validate_canonical_document(data)

    data = sample_document_dict()
    data["pages"][0]["blocks"][0]["bbox"] = [100.0, 20.0, 10.0, 80.0]
    with pytest.raises(CanonicalDocumentError, match="bbox"):
        validate_canonical_document(data)


def overlay_line(order: int, text: str, **fields) -> dict:
    return {
        "bbox": fields.pop("bbox", [10.0, 20.0 + order * 40, 900.0, 50.0 + order * 40]),
        "reading_order": order,
        "text": text,
        **fields,
    }


def test_validate_accepts_overlay_text_lines_and_overlay_engine_metadata():
    data = sample_document_dict()
    data["overlay_engine"] = {
        "name": "pp-ocrv6-overlay",
        "model": "PP-OCRv6_medium_det+PP-OCRv6_medium_rec+arabic_PP-OCRv5_mobile_rec",
        "pipeline_version": "paddleocr-3.8.0",
    }
    data["pages"][0]["text_lines"] = [
        overlay_line(1, "اللغة العربية جميلة", language="ara", confidence=0.97, block_id="b3"),
        overlay_line(0, "Titre", block_id="b0"),
    ]

    document = validate_canonical_document(data)

    assert document.overlay_engine.name == "pp-ocrv6-overlay"
    lines = document.pages[0].text_lines_in_reading_order()
    assert [line.text for line in lines] == ["Titre", "اللغة العربية جميلة"]
    assert lines[1].language == "ara" and lines[1].block_id == "b3"
    assert lines[1].confidence == 0.97


def test_documents_without_overlay_data_default_to_no_text_lines():
    document = validate_canonical_document(sample_document_dict())
    assert document.overlay_engine is None
    assert document.pages[0].text_lines == []


def test_validate_still_accepts_schema_1_0_0_documents():
    data = sample_document_dict()
    data["schema_version"] = "1.0.0"
    assert validate_canonical_document(data).schema_version == "1.0.0"


@pytest.mark.parametrize(
    ("line", "message"),
    [
        (overlay_line(0, "ligne\nsuivante"), "single line"),
        (overlay_line(0, "ﺔﻐﻠﻟﺍ"), "presentation"),
        (overlay_line(0, "x", bbox=[50.0, 20.0, 10.0, 30.0]), "bbox"),
        (overlay_line(0, "x", block_id="missing"), "block_id"),
    ],
)
def test_validate_rejects_invalid_text_lines(line, message):
    data = sample_document_dict()
    data["pages"][0]["text_lines"] = [line]
    with pytest.raises(CanonicalDocumentError, match=message):
        validate_canonical_document(data)


def test_validate_requires_overlay_engine_exactly_when_pages_have_text_lines():
    lines_without_engine = sample_document_dict()
    lines_without_engine["pages"][0]["text_lines"] = [overlay_line(0, "Titre")]
    engine_without_lines = sample_document_dict()
    engine_without_lines["overlay_engine"] = {"name": "o", "model": "m", "pipeline_version": "1"}

    for data in (lines_without_engine, engine_without_lines):
        with pytest.raises(CanonicalDocumentError, match="overlay_engine"):
            validate_canonical_document(data)


def test_schema_1_0_0_documents_cannot_carry_text_lines():
    data = sample_document_dict()
    data["schema_version"] = "1.0.0"
    data["overlay_engine"] = {"name": "o", "model": "m", "pipeline_version": "1"}
    data["pages"][0]["text_lines"] = [overlay_line(0, "Titre")]

    with pytest.raises(CanonicalDocumentError, match="1.1.0"):
        validate_canonical_document(data)


def test_validate_rejects_duplicate_text_line_reading_order():
    data = sample_document_dict()
    data["pages"][0]["text_lines"] = [overlay_line(0, "a"), overlay_line(0, "b")]
    with pytest.raises(CanonicalDocumentError, match="text_line reading_order"):
        validate_canonical_document(data)


def test_validate_rejects_missing_required_source_hash():
    data = sample_document_dict()
    del data["source"]["sha256"]
    with pytest.raises(CanonicalDocumentError, match="source"):
        validate_canonical_document(deepcopy(data))
