"""Build the EN/DE OCR evaluation corpus from openly licensed PDFs.

Renders selected pages at 200 DPI, writes the PDF text layer as reference text, adds
simulated-scan variants (skew, blur, noise, JPEG), and writes manifest.json for
eval_unlimited.py. Paths in the manifest are relative to the eval-data directory.
"""

from __future__ import annotations

import json
import random
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageFilter

ROOT = Path(sys.argv[1]).resolve()  # ocr-service/eval-data
SRC = ROOT / "sources"
DPI = 200

# (language, document_type, source pdf, pages, features, pdftotext mode)
SETS = [
    ("en", "standard", "en-nist-800-63b.pdf", [25, 28, 31, 34, 37, 40], ["heading"], "layout"),
    ("en", "statistics", "en-eia-mer.pdf", [81, 82, 95, 117, 118, 84], ["table"], "layout"),
    ("en", "standard", "en-fips-197.pdf", [16, 17, 18, 21, 23, 32], ["formula"], "layout"),
    ("en", "parliamentary", "en-congressional-record.pdf", [2, 3, 4, 5, 8, 9], ["multi_column"], "raw"),
    ("de", "law", "de-grundgesetz.pdf", [5, 7, 9, 11, 13, 15], ["heading"], "layout"),
    ("de", "law", "de-bbesg.pdf", [73, 77, 81, 83, 40, 41], ["table"], "layout"),
    ("de", "regulation", "de-aregv.pdf", [16, 23, 24, 26, 28, 29], ["formula"], "layout"),
    ("de", "parliamentary", "de-bundestag-plenar.pdf", [10, 20, 30, 40, 50, 60], ["multi_column"], "raw"),
]
SCANS_PER_SET = 3


def render(pdf: Path, page: int, out: Path) -> None:
    prefix = out.with_suffix("")
    subprocess.run(
        ["pdftoppm", "-f", str(page), "-l", str(page), "-r", str(DPI), "-png", "-singlefile",
         str(pdf), str(prefix)],
        check=True,
    )


def reference(pdf: Path, page: int, mode: str) -> str:
    args = ["pdftotext", "-f", str(page), "-l", str(page), "-enc", "UTF-8"]
    if mode == "layout":
        args.append("-layout")
    return subprocess.run([*args, str(pdf), "-"], capture_output=True, text=True, check=True).stdout


def simulate_scan(src: Path, out: Path, rng: random.Random) -> None:
    with Image.open(src) as image:
        gray = image.convert("L")
    gray = gray.rotate(rng.uniform(-0.8, 0.8), resample=Image.BICUBIC, expand=True, fillcolor=255)
    gray = gray.filter(ImageFilter.GaussianBlur(radius=0.7))
    noise = Image.effect_noise(gray.size, 18)  # centred on 128
    gray = ImageChops.add(gray, noise, scale=1.0, offset=-128)
    gray.save(out, format="JPEG", quality=55)


def main() -> int:
    rng = random.Random(20261104)
    manifest = []
    for lang, doc_type, pdf_name, pages, features, mode in SETS:
        pdf = SRC / pdf_name
        stem = pdf_name.removesuffix(".pdf")
        out_dir = ROOT / lang
        out_dir.mkdir(parents=True, exist_ok=True)
        for index, page in enumerate(pages):
            sample_id = f"{stem}-p{page:03d}"
            image_path = out_dir / f"{sample_id}.png"
            ref_path = out_dir / f"{sample_id}.txt"
            render(pdf, page, image_path)
            ref_path.write_text(reference(pdf, page, mode), encoding="utf-8")
            base = {
                "language": lang,
                "document_type": doc_type,
                "source": pdf_name,
                "source_page": page,
                "reference": str(ref_path.relative_to(ROOT)),
            }
            manifest.append({"id": sample_id, "pages": [str(image_path.relative_to(ROOT))],
                             "features": [*features, "clean_digital"], **base})
            if index < SCANS_PER_SET:
                scan_path = out_dir / f"{sample_id}-scan.jpg"
                simulate_scan(image_path, scan_path, rng)
                manifest.append({"id": f"{sample_id}-scan", "pages": [str(scan_path.relative_to(ROOT))],
                                 "features": [*features, "simulated_scan"], **base})
            print(sample_id, flush=True)
    (ROOT / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n",
                                        encoding="utf-8")
    print(f"{len(manifest)} samples")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
