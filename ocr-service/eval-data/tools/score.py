"""Run eval_unlimited engines over the manifest, keeping hypotheses and markup-normalised scores.

Run from the eval-data directory inside an ocr-service container with /src on sys.path.
"""

from __future__ import annotations

import html
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, "/src")
from PIL import Image  # noqa: E402

import eval_unlimited as harness  # noqa: E402
from eval_ocr import cer, wer  # noqa: E402

TAG = re.compile(r"<[^>]+>")
MATH_DELIM = re.compile(r"\\\[|\\\]|\\\(|\\\)|\$\$")
MD_MARK = re.compile(r"(?m)^\s{0,3}#{1,6}\s+|\*\*|__|^\s*[-*]\s+(?=\S)")


def strip_markup(text: str) -> str:
    text = TAG.sub(" ", text)
    text = MATH_DELIM.sub(" ", text)
    text = MD_MARK.sub("", text)
    return html.unescape(text)


def main() -> int:
    engine, out = sys.argv[1], Path(sys.argv[2])
    samples = harness._load_manifest(Path("manifest.json"))
    run = harness._run_unlimited if engine == "unlimited" else harness._run_paddle
    done = {}
    if out.exists():
        done = {r["id"]: r for r in json.loads(out.read_text(encoding="utf-8"))}
    for sample in samples:
        if sample["id"] in done:
            continue
        reference = Path(sample["reference"]).read_text(encoding="utf-8")
        with Image.open(sample["pages"][0]) as image:
            text, _conf, meta = run(image.convert("RGB"), sample["language"])
        normalised = strip_markup(text)
        done[sample["id"]] = {
            **{k: sample[k] for k in ("id", "language", "document_type", "features", "source_page")},
            "engine": engine,
            "cer": round(cer(reference, text), 4),
            "wer": round(wer(reference, text), 4),
            "cer_norm": round(cer(reference, normalised), 4),
            "wer_norm": round(wer(reference, normalised), 4),
            "ref_chars": len(reference),
            "hyp_chars": len(text),
            "latency_ms": meta.get("latency_ms"),
            "quality": meta.get("quality"),
            "hypothesis": text,
        }
        r = done[sample["id"]]
        print(f"{engine} {r['id']}: CER={r['cer']:.3f} norm={r['cer_norm']:.3f} "
              f"WER={r['wer_norm']:.3f} {r['latency_ms']:.0f}ms", flush=True)
        out.write_text(json.dumps(list(done.values()), ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
