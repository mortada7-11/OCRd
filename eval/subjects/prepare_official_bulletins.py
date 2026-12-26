#!/usr/bin/env python3
"""Prepare the pinned Moroccan Official Bulletin scans for the evaluation runner."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen

import pypdfium2 as pdfium

SUBJECTS = (
    (
        "ar",
        "https://www.sgg.gov.ma/BO/bo_ar/1913/BO_1_ar.PDF",
        "54671700d10eb0fb8e106e9fca5e36011a3baa74e17861be71f247e547c09496",
        240366,
        7,
    ),
    (
        "fr",
        "https://www.sgg.gov.ma/BO/bo_fr/1912/bo_1_fr.pdf",
        "4feb0397f448ac046595ef30f550148269c7e5ad6b6eaaa3e619431c1ae608d0",
        738378,
        8,
    ),
)
DPI = 150


def prepare(output: Path) -> int:
    if output.exists():
        raise FileExistsError(f"Output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as directory:
        staged = Path(directory) / output.name
        (staged / "pages").mkdir(parents=True)
        (staged / "sources").mkdir()
        pages = []
        for subject, url, sha256, size, page_count in SUBJECTS:
            with urlopen(url, timeout=60) as response:
                data = response.read(size + 1)
            if len(data) != size or hashlib.sha256(data).hexdigest() != sha256:
                raise ValueError(f"Source size or SHA-256 does not match the pin: {url}")
            (staged / "sources" / url.rsplit("/", 1)[-1]).write_bytes(data)

            with pdfium.PdfDocument(data) as document:
                if len(document) != page_count:
                    raise ValueError(f"Unexpected page count for {url}: {len(document)}")
                for index, page in enumerate(document, start=1):
                    page_id = f"{subject}-{index:02d}"
                    image_path = f"pages/{page_id}.png"
                    bitmap = page.render(scale=DPI / 72)
                    bitmap.to_pil().convert("RGB").save(staged / image_path)
                    bitmap.close()
                    page.close()
                    pages.append({"page_id": page_id, "file": image_path})

        # The runner expects this filename even when it only contains a page index.
        (staged / "ground_truth.json").write_text(
            json.dumps({"pages": pages}, indent=2) + "\n", encoding="utf-8"
        )
        staged.rename(output)
    return len(pages)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New directory for the prepared subjects")
    args = parser.parse_args()
    page_count = prepare(args.output)
    print(f"Prepared {page_count} pages in {args.output}")


if __name__ == "__main__":
    main()
