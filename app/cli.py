from __future__ import annotations

import argparse
import shutil
import tempfile
from pathlib import Path

from .services.single_pdf_processor import generate_single_tagged_pdf


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate one tagged PDF from one untagged PDF.")
    parser.add_argument("input_pdf", help="Path to the untagged input PDF")
    parser.add_argument("--output", help="Output tagged PDF path (defaults to <input>_TAGGED.pdf)")
    args = parser.parse_args()

    source = Path(args.input_pdf).expanduser().resolve()
    if not source.is_file() or source.suffix.casefold() != ".pdf":
        parser.error("input_pdf must be an existing PDF file")
    output = Path(args.output).expanduser().resolve() if args.output else source.with_name(f"{source.stem}_TAGGED.pdf")
    if source == output:
        parser.error("Output path must differ from the source PDF")

    with tempfile.TemporaryDirectory(prefix="automatic-pdf-tagging-") as temp:
        result = generate_single_tagged_pdf(Path(temp) / "job", source, source.name)
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(result["output_path"], output)

    print(f"Tagged PDF created: {output}")
    if "without the original digital signature" in result["message"]:
        print("Note: The new PDF does not retain the source digital signature. The input file was not changed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
