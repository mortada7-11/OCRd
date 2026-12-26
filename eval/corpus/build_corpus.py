#!/usr/bin/env python3
"""Build the deterministic OCRd-V2 Phase 0 golden corpus.

The corpus is rendered from HTML with WeasyPrint, rasterised with pypdfium2
at 150 DPI, and given mild scan degradation (optional skew/noise for the
skewed pages).  Ground truth is measured in page pixels at 150 DPI.

Requires the optional ``corpus`` dependencies:
    pip install -e "eval[corpus]"
Run:
    python eval/corpus/build_corpus.py
"""

from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import random
import shutil
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter

DPI = 150
PX_PER_MM = DPI / 25.4
PAGE_W_MM = 210.0
PAGE_H_MM = 297.0
CORPUS_DIR = Path(__file__).resolve().parent
PAGES_DIR = CORPUS_DIR / "pages"
SOURCES_DIR = CORPUS_DIR / "sources"
PDF_PATH = CORPUS_DIR / "corpus.pdf"
GT_PATH = CORPUS_DIR / "ground_truth.json"
MANIFEST_PATH = CORPUS_DIR / "manifest.json"


def mm(value: float) -> float:
    return round(value, 3)


def bbox_px(left: float, top: float, width: float, height: float) -> list[int]:
    return [
        round(left * PX_PER_MM),
        round(top * PX_PER_MM),
        round((left + width) * PX_PER_MM),
        round((top + height) * PX_PER_MM),
    ]


def render_formula_png(latex: str) -> tuple[bytes, int, int]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig = plt.figure(figsize=(10, 2.0), facecolor="white")
    fig.text(0.01, 0.5, f"${latex}$", fontsize=28, va="center", ha="left", color="#111111")
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=220, bbox_inches="tight", pad_inches=0.08, facecolor="white")
    plt.close(fig)
    data = buf.getvalue()
    with Image.open(io.BytesIO(data)) as im:
        width, height = im.size
    return data, width, height


def block(
    block_id: str,
    kind: str,
    *,
    left: float,
    top: float,
    width: float,
    height: float,
    text: str = "",
    anchor: str | None = None,
    style: str = "serif",
    font_size: float = 11.5,
    lang: str = "eng",
    rtl: bool = False,
    tag: str = "p",
    html_override: str | None = None,
    anchor_override: str | None = None,
) -> dict[str, Any]:
    return {
        "id": block_id,
        "type": kind,
        "left": mm(left),
        "top": mm(top),
        "width": mm(width),
        "height": mm(height),
        "text": text,
        "anchor": anchor_override if anchor_override is not None else (anchor or text),
        "style": style,
        "font_size": font_size,
        "lang": lang,
        "rtl": rtl,
        "tag": tag,
        "html_override": html_override,
    }


def make_page(
    page_id: str,
    *,
    title: str,
    languages: list[str],
    tags: list[str],
    blocks: list[dict[str, Any]],
    tables: list[dict[str, Any]] | None = None,
    formulas: list[dict[str, Any]] | None = None,
    text_override: str | None = None,
    blank: bool = False,
    skew_degrees: float = 0.0,
    noise_sigma: float = 3.0,
    blur_radius: float = 0.35,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return (ground_truth_page, html_blocks) for one page."""
    tables = tables or []
    formulas = formulas or []
    body_blocks: list[dict[str, Any]] = []
    ordered_blocks: list[dict[str, Any]] = []
    text_parts: list[str] = []
    overlay_parts: list[str] = []

    for order, blk in enumerate(blocks):
        b = dict(blk)
        b["reading_order"] = order
        b["page_id"] = page_id
        tag = b["tag"]
        css_class = f"{b['style']} {'arabic' if b['rtl'] else ''}".strip()
        style = (
            f"left:{b['left']}mm;top:{b['top']}mm;width:{b['width']}mm;"
            f"height:{b['height']}mm;font-size:{b['font_size']}pt;"
        )
        if b["type"] in ("heading", "subheading"):
            style += "font-weight:700;line-height:1.15;"
        elif b["rtl"]:
            style += "line-height:1.65;text-align:right;direction:rtl;"
        else:
            style += "line-height:1.42;text-align:left;"
        content = b["html_override"] if b["html_override"] is not None else html.escape(b["text"])
        extra_attrs = f' lang="{b["lang"]}"' + (' dir="rtl"' if b["rtl"] else "")
        body_blocks.append(
            f'<{tag} class="block {css_class}"{extra_attrs} style="{style}">{content}</{tag}>'
        )
        if b["type"] not in ("table", "formula"):
            text_parts.append(b["text"])
            overlay_parts.append(b["text"])
        elif b["type"] == "table":
            for table in tables:
                for row in table.get("rows", []):
                    overlay_parts.extend(str(cell) for cell in row if str(cell).strip())
        ordered_blocks.append(
            {
                "id": b["id"],
                "type": b["type"],
                "reading_order": order,
                "bbox": bbox_px(b["left"], b["top"], b["width"], b["height"]),
                "text": b["text"],
                "anchor": b["anchor"],
                "language": b["lang"],
            }
        )

    gt_text = text_override if text_override is not None else " ".join(t for t in text_parts if t)
    gt: dict[str, Any] = {
        "page_id": page_id,
        "file": f"pages/{page_id}.png",
        "languages": languages,
        "tags": tags,
        "blank": blank,
        "skew_degrees": skew_degrees,
        "width": round(PAGE_W_MM * PX_PER_MM),
        "height": round(PAGE_H_MM * PX_PER_MM),
        "text": gt_text,
        "overlay_text": " ".join(t for t in overlay_parts if t),
        "blocks": ordered_blocks,
        "tables": tables,
        "formulas": formulas,
        "scan": {
            "dpi": DPI,
            "noise_sigma": noise_sigma,
            "blur_radius": blur_radius,
            "skew_degrees": skew_degrees,
        },
    }
    return gt, body_blocks


def wrap_html(body_blocks: list[str]) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  @page {{ size: A4; margin: 0; }}
  html, body {{ margin: 0; padding: 0; background: #ffffff; color: #111111; }}
  .block {{ position: absolute; box-sizing: border-box; margin: 0; overflow: hidden; }}
  .serif {{ font-family: 'Liberation Serif', 'DejaVu Serif', serif; }}
  .sans {{ font-family: 'Liberation Sans', 'DejaVu Sans', sans-serif; }}
  .arabic {{ font-family: 'Amiri', 'DejaVu Sans', serif; }}
  table.data {{ border-collapse: collapse; width: 100%; font-family: 'Liberation Sans', sans-serif;
               font-size: 11pt; color: #111; }}
  table.data th, table.data td {{ border: 0.35mm solid #111; padding: 1.8mm 2.5mm; text-align: left; }}
  table.data th {{ font-weight: 700; }}
  img.formula {{ display: block; }}
</style>
</head>
<body>
{chr(10).join(body_blocks)}
</body>
</html>
"""


def build_pages() -> list[tuple[dict[str, Any], list[str]]]:
    pages: list[tuple[dict[str, Any], list[str]]] = []

    # 01 — French printed article
    pages.append(
        make_page(
            "01-french-article",
            title="French printed article",
            languages=["fra"],
            tags=["printed", "single_column", "french"],
            blocks=[
                block(
                    "h1",
                    "heading",
                    left=20,
                    top=22,
                    width=170,
                    height=16,
                    text="La transition énergétique en France",
                    style="sans",
                    font_size=20,
                    lang="fra",
                    tag="h1",
                    anchor_override="transition energetique en france",
                ),
                block(
                    "p1",
                    "paragraph",
                    left=20,
                    top=52,
                    width=170,
                    height=34,
                    text=(
                        "Depuis 2020, la France accélère le remplacement des énergies fossiles par des "
                        "sources renouvelables. Les éoliennes et les panneaux solaires produisent désormais "
                        "une part croissante de l'électricité nationale."
                    ),
                    lang="fra",
                    anchor_override="les eoliennes et les panneaux solaires",
                ),
                block(
                    "p2",
                    "paragraph",
                    left=20,
                    top=94,
                    width=170,
                    height=30,
                    text=(
                        "Les chercheurs observent également une baisse des émissions de dioxyde de carbone "
                        "dans les transports urbains. Toutefois, le rythme des progrès varie selon les "
                        "régions et les saisons."
                    ),
                    lang="fra",
                    anchor_override="les chercheurs observent egalement",
                ),
            ],
        )
    )

    # 02 — English printed article
    pages.append(
        make_page(
            "02-english-article",
            title="English printed article",
            languages=["eng"],
            tags=["printed", "single_column", "english"],
            blocks=[
                block(
                    "h1",
                    "heading",
                    left=20,
                    top=22,
                    width=170,
                    height=18,
                    text="Urban Water Systems in the Twenty-First Century",
                    style="sans",
                    font_size=20,
                    lang="eng",
                    tag="h1",
                    anchor_override="urban water systems",
                ),
                block(
                    "p1",
                    "paragraph",
                    left=20,
                    top=54,
                    width=170,
                    height=34,
                    text=(
                        "Many cities are redesigning their water networks to reduce leakage and improve "
                        "resilience during prolonged droughts. Sensors installed along underground pipes "
                        "now report pressure and flow data every few minutes."
                    ),
                    lang="eng",
                    anchor_override="many cities are redesigning",
                ),
                block(
                    "p2",
                    "paragraph",
                    left=20,
                    top=96,
                    width=170,
                    height=30,
                    text=(
                        "Engineers combine these measurements with weather forecasts to schedule maintenance "
                        "before failures occur. Public acceptance remains essential, because tariff changes "
                        "require clear communication."
                    ),
                    lang="eng",
                    anchor_override="engineers combine these measurements",
                ),
            ],
        )
    )

    # 03 — Arabic printed article (logical Unicode ground truth, RTL rendering)
    pages.append(
        make_page(
            "03-arabic-article",
            title="Arabic printed article",
            languages=["ara"],
            tags=["printed", "single_column", "arabic", "rtl"],
            blocks=[
                block(
                    "h1",
                    "heading",
                    left=20,
                    top=24,
                    width=170,
                    height=18,
                    text="اللغة العربية في العصر الرقمي",
                    style="sans",
                    font_size=20,
                    lang="ara",
                    rtl=True,
                    tag="h1",
                ),
                block(
                    "p1",
                    "paragraph",
                    left=20,
                    top=60,
                    width=170,
                    height=40,
                    text=(
                        "تشهد اللغة العربية تطورا ملحوظا في استخداماتها الرقمية حيث أصبحت المحتوى الأساسي "
                        "للعديد من المنصات التعليمية والإخبارية. ويحرص الباحثون على حفظ النص العربي بترميز "
                        "يونيكود المنطقي دون تشكيل مسبق."
                    ),
                    font_size=15,
                    lang="ara",
                    rtl=True,
                    anchor_override="تشهد اللغة العربية تطورا",
                ),
                block(
                    "p2",
                    "paragraph",
                    left=20,
                    top=112,
                    width=170,
                    height=40,
                    text=(
                        "تسهم الأدوات البرمجية الحديثة في تحسين التعرف الضوئي على الحروف إلا أن جودة "
                        "الاستخراج تعتمد على وضوح الصورة ودقة النماذج المستخدمة."
                    ),
                    font_size=15,
                    lang="ara",
                    rtl=True,
                    anchor_override="تسهم الأدوات البرمجية الحديثة",
                ),
            ],
        )
    )

    # 04 — Mixed French / Arabic / English page
    pages.append(
        make_page(
            "04-mixed-languages",
            title="Mixed-language page",
            languages=["fra", "ara", "eng"],
            tags=["printed", "mixed_language", "french", "arabic", "english", "rtl"],
            blocks=[
                block(
                    "h1",
                    "heading",
                    left=20,
                    top=22,
                    width=170,
                    height=15,
                    text="Dossier multilingue",
                    style="sans",
                    font_size=20,
                    lang="fra",
                    tag="h1",
                    anchor_override="dossier multilingue",
                ),
                block(
                    "fr1",
                    "paragraph",
                    left=20,
                    top=50,
                    width=170,
                    height=28,
                    text=(
                        "Le présent document rassemble trois langues sur une même page afin d'évaluer la "
                        "détection automatique de la langue et l'ordre de lecture."
                    ),
                    lang="fra",
                    anchor_override="le present document rassemble",
                ),
                block(
                    "ar1",
                    "paragraph",
                    left=20,
                    top=88,
                    width=170,
                    height=28,
                    text=(
                        "يجب الحفاظ على النص العربي بترتيب منطقي وإظهار الترجمة الصحيحة للكلمات."
                    ),
                    font_size=15,
                    lang="ara",
                    rtl=True,
                    anchor_override="يجب الحفاظ على النص العربي",
                ),
                block(
                    "en1",
                    "paragraph",
                    left=20,
                    top=126,
                    width=170,
                    height=28,
                    text=(
                        "Accurate language identification helps the parser select the right post-processing "
                        "rules for each region."
                    ),
                    lang="eng",
                    anchor_override="accurate language identification",
                ),
                block(
                    "fr2",
                    "paragraph",
                    left=20,
                    top=164,
                    width=170,
                    height=28,
                    text=(
                        "Une dernière phrase en français vérifie que la lecture reprend correctement après "
                        "le bloc arabe."
                    ),
                    lang="fra",
                    anchor_override="une derniere phrase en francais",
                ),
            ],
        )
    )

    # 05 — Two-column page (reading-order trap: rows visually align across columns)
    pages.append(
        make_page(
            "05-two-column",
            title="Two-column layout",
            languages=["eng", "fra"],
            tags=["printed", "multi_column", "english", "french"],
            blocks=[
                block(
                    "title",
                    "heading",
                    left=20,
                    top=20,
                    width=170,
                    height=16,
                    text="Rapport de synthèse / Summary Report",
                    style="sans",
                    font_size=18,
                    lang="fra",
                    tag="h1",
                    anchor_override="rapport de synthese",
                ),
                block(
                    "l1",
                    "subheading",
                    left=20,
                    top=48,
                    width=78,
                    height=11,
                    text="Left Column: Background",
                    style="sans",
                    font_size=13,
                    lang="eng",
                    tag="h2",
                    anchor_override="background",
                ),
                block(
                    "l2",
                    "paragraph",
                    left=20,
                    top=64,
                    width=78,
                    height=30,
                    text=(
                        "The first column introduces the main research question and reviews earlier studies "
                        "on document layout analysis."
                    ),
                    lang="eng",
                    anchor_override="the first column introduces",
                ),
                block(
                    "l3",
                    "paragraph",
                    left=20,
                    top=100,
                    width=78,
                    height=30,
                    text=(
                        "Adaptive reading order must follow the column from top to bottom before moving to "
                        "the right."
                    ),
                    lang="eng",
                    anchor_override="adaptive reading order must",
                ),
                block(
                    "r1",
                    "subheading",
                    left=112,
                    top=48,
                    width=78,
                    height=11,
                    text="Colonne de droite : Résultats",
                    style="sans",
                    font_size=13,
                    lang="fra",
                    tag="h2",
                    anchor_override="colonne de droite",
                ),
                block(
                    "r2",
                    "paragraph",
                    left=112,
                    top=64,
                    width=78,
                    height=30,
                    text=(
                        "La deuxième colonne présente les résultats principaux et compare les performances "
                        "des moteurs évalués."
                    ),
                    lang="fra",
                    anchor_override="la deuxieme colonne presente",
                ),
                block(
                    "r3",
                    "paragraph",
                    left=112,
                    top=100,
                    width=78,
                    height=30,
                    text=(
                        "Une lecture correcte respecte chaque colonne séparément au lieu d'alterner les "
                        "lignes."
                    ),
                    lang="fra",
                    anchor_override="une lecture correcte respecte",
                ),
            ],
        )
    )

    # 06 — Table page
    table_rows = [
        ["Région", "Pages traitées", "Taux de réussite"],
        ["Nord", "1250", "98,4 %"],
        ["Centre", "980", "97,1 %"],
        ["Sud", "1420", "96,8 %"],
        ["Total", "3650", "97,4 %"],
    ]
    table_html = (
        '<table class="data">'
        + "".join(
            "<tr>"
            + "".join(
                (f"<th>{html.escape(c)}</th>" if ri == 0 else f"<td>{html.escape(c)}</td>")
                for c in row
            )
            + "</tr>"
            for ri, row in enumerate(table_rows)
        )
        + "</table>"
    )
    pages.append(
        make_page(
            "06-table",
            title="Table page",
            languages=["fra"],
            tags=["printed", "table", "french"],
            blocks=[
                block(
                    "h1",
                    "heading",
                    left=20,
                    top=22,
                    width=170,
                    height=15,
                    text="Indicateurs de performance",
                    style="sans",
                    font_size=20,
                    lang="fra",
                    tag="h1",
                    anchor_override="indicateurs de performance",
                ),
                block(
                    "intro",
                    "paragraph",
                    left=20,
                    top=48,
                    width=170,
                    height=20,
                    text=(
                        "Le tableau ci-dessous présente les résultats trimestriels de trois régions."
                    ),
                    lang="fra",
                    anchor_override="le tableau ci-dessous presente",
                ),
                block(
                    "table1",
                    "table",
                    left=25,
                    top=78,
                    width=160,
                    height=72,
                    text="",
                    style="sans",
                    lang="fra",
                    tag="div",
                    html_override=table_html,
                    anchor_override="région pages traitées taux de réussite",
                ),
                block(
                    "after",
                    "paragraph",
                    left=20,
                    top=164,
                    width=170,
                    height=24,
                    text=(
                        "Ces mesures incluent le prétraitement des images et l'extraction des tableaux."
                    ),
                    lang="fra",
                    anchor_override="ces mesures incluent le pretraitement",
                ),
            ],
            tables=[{"id": "t1", "rows": table_rows}],
        )
    )

    # 07 — Formula page
    formula_defs = [
        ("f1", r"E = mc^2", "E = mc^2", 72, 14),
        ("f2", r"a^2 + b^2 = c^2", "a^2 + b^2 = c^2", 116, 14),
        ("f3", r"x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}", r"x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}", 142, 24),
        (
            "f4",
            r"f(x) = \int_0^\infty e^{-t^2}\,dt = \frac{\sqrt{\pi}}{2}",
            r"f(x) = \int_0^\infty e^{-t^2} dt = \frac{\sqrt{\pi}}{2}",
            180,
            22,
        ),
    ]
    formula_blocks: list[dict[str, Any]] = []
    gt_formulas: list[dict[str, Any]] = []
    for fid, render_latex, gt_latex, top, height_mm in formula_defs:
        png_bytes, w_px, h_px = render_formula_png(render_latex)
        width_mm = height_mm * (w_px / h_px)
        data_uri = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
        formula_blocks.append(
            block(
                fid,
                "formula",
                left=28,
                top=top,
                width=width_mm,
                height=height_mm,
                text="",
                style="serif",
                lang="eng",
                tag="div",
                html_override=(
                    f'<img class="formula" src="{data_uri}" '
                    f'style="height:{height_mm}mm;width:{width_mm}mm;" alt="formula" />'
                ),
                anchor_override=None,
            )
        )
        gt_formulas.append({"id": fid, "latex": gt_latex})

    formula_page_blocks = [
        block(
            "h1",
            "heading",
            left=20,
            top=22,
            width=170,
            height=15,
            text="Selected Physical Formulas",
            style="sans",
            font_size=20,
            lang="eng",
            tag="h1",
            anchor_override="selected physical formulas",
        ),
        block(
            "intro",
            "paragraph",
            left=20,
            top=46,
            width=170,
            height=20,
            text=(
                "The following expressions summarize basic relationships used in the worked examples."
            ),
            lang="eng",
            anchor_override="the following expressions summarize",
        ),
        formula_blocks[0],
        block(
            "context1",
            "paragraph",
            left=20,
            top=91,
            width=170,
            height=16,
            text="Mass-energy equivalence relates rest mass to energy.",
            lang="eng",
            anchor_override="mass-energy equivalence relates",
        ),
        formula_blocks[1],
        formula_blocks[2],
        formula_blocks[3],
        block(
            "closing",
            "paragraph",
            left=20,
            top=214,
            width=170,
            height=16,
            text="Each formula should be transcribed as LaTeX.",
            lang="eng",
            anchor_override="each formula should be transcribed",
        ),
    ]
    pages.append(
        make_page(
            "07-formulas",
            title="Formula page",
            languages=["eng"],
            tags=["printed", "formula", "english"],
            blocks=formula_page_blocks,
            formulas=gt_formulas,
        )
    )

    # 08 — Skewed French scan
    pages.append(
        make_page(
            "08-skewed-french",
            title="Skewed French scan",
            languages=["fra"],
            tags=["skewed", "scan", "french"],
            skew_degrees=3.5,
            noise_sigma=5.0,
            blur_radius=0.5,
            blocks=[
                block(
                    "h1",
                    "heading",
                    left=20,
                    top=24,
                    width=170,
                    height=18,
                    text="Compte rendu de la réunion annuelle",
                    style="sans",
                    font_size=19,
                    lang="fra",
                    tag="h1",
                    anchor_override="compte rendu de la reunion annuelle",
                ),
                block(
                    "p1",
                    "paragraph",
                    left=20,
                    top=58,
                    width=170,
                    height=32,
                    text=(
                        "La réunion annuelle s'est tenue dans la salle principale afin de discuter du budget "
                        "et du calendrier des travaux."
                    ),
                    lang="fra",
                    anchor_override="la reunion annuelle s'est tenue",
                ),
                block(
                    "p2",
                    "paragraph",
                    left=20,
                    top=100,
                    width=170,
                    height=32,
                    text=(
                        "Les participants ont approuvé la création d'un groupe de travail chargé de suivre "
                        "les progrès du projet."
                    ),
                    lang="fra",
                    anchor_override="les participants ont approuve",
                ),
            ],
        )
    )

    # 09 — Skewed Arabic scan
    pages.append(
        make_page(
            "09-skewed-arabic",
            title="Skewed Arabic scan",
            languages=["ara"],
            tags=["skewed", "scan", "arabic", "rtl"],
            skew_degrees=-3.0,
            noise_sigma=5.0,
            blur_radius=0.5,
            blocks=[
                block(
                    "h1",
                    "heading",
                    left=20,
                    top=24,
                    width=170,
                    height=18,
                    text="تقرير عن جودة الخدمات",
                    style="sans",
                    font_size=20,
                    lang="ara",
                    rtl=True,
                    tag="h1",
                ),
                block(
                    "p1",
                    "paragraph",
                    left=20,
                    top=62,
                    width=170,
                    height=32,
                    text=(
                        "ناقش الفريق نتائج الاختبارات الأخيرة وسبل تحسين سرعة المعالجة على الخوادم."
                    ),
                    font_size=15,
                    lang="ara",
                    rtl=True,
                    anchor_override="ناقش الفريق نتائج الاختبارات",
                ),
                block(
                    "p2",
                    "paragraph",
                    left=20,
                    top=104,
                    width=170,
                    height=32,
                    text=(
                        "تم الاتفاق على إعداد خطة جديدة لضمان دقة الاستخراج وسلامة النصوص العربية."
                    ),
                    font_size=15,
                    lang="ara",
                    rtl=True,
                    anchor_override="تم الاتفاق على إعداد خطة",
                ),
            ],
        )
    )

    # 10 — Blank page with light scanner noise
    pages.append(
        make_page(
            "10-blank",
            title="Blank page",
            languages=["und"],
            tags=["blank", "scan"],
            blocks=[],
            text_override="",
            blank=True,
            noise_sigma=2.5,
            blur_radius=0.2,
        )
    )

    return pages


def render_html_to_image(html_text: str) -> Image.Image:
    from weasyprint import HTML
    import pypdfium2 as pdfium

    pdf_bytes = HTML(string=html_text, base_url=str(CORPUS_DIR)).write_pdf()
    pdf = pdfium.PdfDocument(pdf_bytes)
    page = pdf[0]
    scale = DPI / 72.0
    pil = page.render(scale=scale).to_pil().convert("L")
    page.close()
    pdf.close()
    target = (round(PAGE_W_MM * PX_PER_MM), round(PAGE_H_MM * PX_PER_MM))
    if pil.size != target:
        pil = pil.resize(target, Image.Resampling.LANCZOS)
    return pil


def _gaussian_noise(size: tuple[int, int], sigma: float, seed: int) -> Image.Image:
    """Seeded zero-mean Gaussian noise image centered at 128."""
    rng = random.Random(seed)
    width, height = size
    data = bytes(
        max(0, min(255, round(128.0 + rng.gauss(0.0, sigma))))
        for _ in range(width * height)
    )
    return Image.frombytes("L", size, data)


def degrade_scan(
    image: Image.Image,
    *,
    skew_degrees: float,
    noise_sigma: float,
    blur_radius: float,
    blank: bool,
    seed: int = 0,
) -> Image.Image:
    img = image.convert("L")
    if skew_degrees:
        img = img.rotate(
            skew_degrees,
            resample=Image.Resampling.BICUBIC,
            expand=False,
            fillcolor=255,
        )
    if blur_radius > 0:
        img = img.filter(ImageFilter.GaussianBlur(radius=blur_radius))
    if noise_sigma > 0:
        noise = _gaussian_noise(img.size, noise_sigma, seed)
        # Add zero-mean Gaussian noise.
        img = ImageChops.add(img, noise, scale=1.0, offset=-128)
    if blank:
        # A couple of faint dust specks so the blank page is a realistic scan.
        draw = ImageDraw.Draw(img)
        draw.point((130, 260), fill=235)
        draw.point((175, 265), fill=240)
        draw.line((1100, 1500, 1108, 1504), fill=238)
    noise = _gaussian_noise(img.size, 1.5, seed + 1)
    img = ImageChops.add(img, noise, scale=1.0, offset=-128)
    return img


def main() -> None:
    if PAGES_DIR.exists():
        shutil.rmtree(PAGES_DIR)
    if SOURCES_DIR.exists():
        shutil.rmtree(SOURCES_DIR)
    PAGES_DIR.mkdir(parents=True)
    SOURCES_DIR.mkdir(parents=True)

    built_pages = build_pages()
    gt_pages: list[dict[str, Any]] = []
    rendered_images: list[Image.Image] = []
    manifest_pages: list[dict[str, Any]] = []
    for index, (gt, body_blocks) in enumerate(built_pages):
        page_id = gt["page_id"]
        html_text = wrap_html(body_blocks)
        (SOURCES_DIR / f"{page_id}.html").write_text(html_text, encoding="utf-8")
        image = render_html_to_image(html_text)
        image = degrade_scan(
            image,
            skew_degrees=gt["skew_degrees"],
            noise_sigma=gt["scan"]["noise_sigma"],
            blur_radius=gt["scan"]["blur_radius"],
            blank=gt["blank"],
            seed=index,
        )
        page_path = PAGES_DIR / f"{page_id}.png"
        image.save(page_path, format="PNG", optimize=True)
        gt["width"], gt["height"] = image.size
        gt["sha256"] = hashlib.sha256(page_path.read_bytes()).hexdigest()
        gt_pages.append(gt)
        rendered_images.append(image)
        manifest_pages.append(
            {
                "page_id": page_id,
                "file": f"pages/{page_id}.png",
                "sha256": gt["sha256"],
                "bytes": page_path.stat().st_size,
                "width": image.size[0],
                "height": image.size[1],
            }
        )

    rendered_images[0].save(
        PDF_PATH,
        format="PDF",
        save_all=True,
        append_images=rendered_images[1:],
        resolution=float(DPI),
        quality=88,
    )
    pdf_sha = hashlib.sha256(PDF_PATH.read_bytes()).hexdigest()

    corpus = {
        "schema_version": 1,
        "corpus_version": "1.0.0",
        "description": "OCRd-V2 Phase 0 printed French/Arabic/English golden corpus",
        "dpi": DPI,
        "page_width": rendered_images[0].size[0],
        "page_height": rendered_images[0].size[1],
        "pdf": {"file": "corpus.pdf", "sha256": pdf_sha, "bytes": PDF_PATH.stat().st_size},
        "pages": gt_pages,
    }
    GT_PATH.write_text(json.dumps(corpus, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    manifest = {
        "schema_version": 1,
        "corpus_version": corpus["corpus_version"],
        "dpi": DPI,
        "pdf": {"file": "corpus.pdf", "sha256": pdf_sha, "bytes": PDF_PATH.stat().st_size},
        "pages": manifest_pages,
        "ground_truth": {
            "file": "ground_truth.json",
            "sha256": hashlib.sha256(GT_PATH.read_bytes()).hexdigest(),
            "pages": len(gt_pages),
        },
    }
    MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Built {len(gt_pages)} pages -> {PAGES_DIR}")
    print(f"Wrote {GT_PATH.name}, {MANIFEST_PATH.name}, {PDF_PATH.name}")


if __name__ == "__main__":
    main()
