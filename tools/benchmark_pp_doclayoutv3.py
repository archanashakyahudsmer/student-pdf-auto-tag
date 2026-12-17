from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.services.pp_doclayoutv3 import (  # noqa: E402
    PPDocLayoutV3Unavailable,
    analyze_pdf_layout,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run PP-DocLayoutV3 layout and reading-order analysis on a PDF."
    )
    parser.add_argument("input_pdf", help="Path to a PDF. The source PDF is never modified.")
    parser.add_argument("--output-dir", help="Directory for JSON report and visual overlays.")
    parser.add_argument("--dpi", type=int, default=150, help="Page render resolution (default: 150).")
    parser.add_argument("--max-pages", type=int, help="Limit the initial experiment to the first N pages.")
    parser.add_argument("--device", default="gpu:0", help='Inference device, e.g. "gpu:0" or "cpu".')
    parser.add_argument(
        "--engine",
        default="paddle_static",
        choices=("paddle_static", "paddle_dynamic", "transformers", "onnxruntime"),
        help="PaddleOCR inference engine (default: paddle_static).",
    )
    parser.add_argument("--threshold", type=float, help="Optional confidence threshold from 0 to 1.")
    parser.add_argument("--no-overlays", action="store_true", help="Do not save visual region overlays.")
    args = parser.parse_args()

    source = Path(args.input_pdf).expanduser().resolve()
    if not source.is_file() or source.suffix.casefold() != ".pdf":
        parser.error("input_pdf must be an existing PDF file")
    output_dir = (
        Path(args.output_dir).expanduser().resolve()
        if args.output_dir
        else source.with_name(f"{source.stem}_PP_DocLayoutV3_Benchmark")
    )

    try:
        report = analyze_pdf_layout(
            source,
            output_dir,
            dpi=args.dpi,
            max_pages=args.max_pages,
            device=args.device,
            engine=args.engine,
            threshold=args.threshold,
            save_overlays=not args.no_overlays,
        )
    except PPDocLayoutV3Unavailable as exc:
        print(f"PP-DocLayoutV3 unavailable: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"Benchmark failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print("PP-DocLayoutV3 benchmark completed.")
    print(f"Pages processed: {report['processed_page_count']}/{report['input_page_count']}")
    print(f"Regions detected: {report['total_detected_regions']}")
    print(f"Inference total: {report['timings']['inference_total_ms']:.1f} ms")
    print(f"Average inference/page: {report['timings']['average_inference_ms_per_page']:.1f} ms")
    print(f"Report: {report['report_path']}")
    print(f"Output directory: {output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
