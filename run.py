from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DRIVE_URL = "https://drive.google.com/drive/folders/1P_HX-GSgRfMarH97Jcn7v3MdmKmUZRsF?usp=drive_link"
INCLUDE_PATH = "לקוטי שיחות - גאולה ומשיח/"
PILOT_SIZE = 3
DEFAULT_DATA = Path("data/hebrew-pilot")
LANGUAGES = "heb+yid+eng"


def _read_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _pdf_paths(incoming: Path) -> list[Path]:
    if not incoming.is_dir():
        return []
    return sorted(
        (path for path in incoming.rglob("*") if path.is_file() and path.suffix.casefold() == ".pdf"),
        key=lambda path: path.relative_to(incoming).as_posix().casefold(),
    )


def show_status(data: Path) -> None:
    download = _read_json(data / "state" / "download.json")
    process = _read_json(data / "state" / "process.json")
    pdfs = _pdf_paths(data / "incoming")
    downloaded = set(download.get("downloaded", [])) if download else set()
    listed = download.get("files", []) if download else []

    print(f"Data folder: {data}")
    print(f"Drive PDFs downloaded: {len(downloaded)}/{len(listed)}")
    print(f"PDFs available locally: {len(pdfs)}")

    if not process:
        print("OCR progress: not started")
        return

    completed = set(process.get("completed", []))
    print(f"PDFs marked complete: {len(completed)}/{len(process.get('files', []))}")
    full_ocr = 0
    pages_done = 0
    pages_total = 0
    for source in pdfs:
        relative = source.relative_to(data / "incoming").as_posix()
        review_pages = data / "review" / Path(relative).parent / source.stem / "pages.json"
        partial = review_pages.with_name("pages.partial.json")
        result = _read_json(review_pages)
        if result:
            pages = result.get("pages", [])
            expected = result.get("total_pages")
            if isinstance(expected, int) and len(pages) == expected:
                full_ocr += 1
                pages_done += len(pages)
                pages_total += expected
                continue
        checkpoint = _read_json(partial)
        if checkpoint:
            count = len(checkpoint.get("pages", []))
            pages_done += count
            pages_total += checkpoint.get("total_pages", 0)
            print(f"  In progress: {source.name}: {count}/{checkpoint.get('total_pages', '?')} pages")

    print(f"PDFs with complete OCR: {full_ocr}/{len(pdfs)}")
    if pages_total:
        print(f"Pages checkpointed: {pages_done:,}/{pages_total:,}")
    exports = data / "exports"
    reports = len(list(exports.rglob("*.spellcheck.txt"))) if exports.is_dir() else 0
    print(f"Spellcheck reports: {reports}/{full_ocr}")


def _check_requirements() -> None:
    missing_python = [
        module
        for module in ("fitz", "gdown", "flask", "mareches")
        if importlib.util.find_spec(module) is None
    ]
    if missing_python:
        raise RuntimeError(
            "Python dependencies are missing. From the repository folder run: "
            f"{sys.executable} -m pip install -e ."
        )

    missing_tools = [name for name in ("tesseract", "hunspell") if shutil.which(name) is None]
    if missing_tools:
        raise RuntimeError(
            "Install the system tools before running OCR: " + ", ".join(missing_tools)
        )

    languages = subprocess.run(
        ["tesseract", "--list-langs"],
        capture_output=True,
        check=True,
        text=True,
    )
    available = set(languages.stdout.splitlines()[1:])
    missing_languages = {"heb", "yid", "eng"} - available
    if missing_languages:
        raise RuntimeError(
            "Tesseract language data is missing: " + ", ".join(sorted(missing_languages))
        )

    dictionaries = subprocess.run(
        ["hunspell", "-D"],
        capture_output=True,
        check=False,
        text=True,
    )
    if "he_IL" not in dictionaries.stdout + dictionaries.stderr:
        raise RuntimeError("Hunspell's Hebrew he_IL dictionary is missing.")


def _run_cli(*arguments: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "mareches.cli", *arguments],
        cwd=ROOT,
        check=True,
    )


def resume(data: Path, workers: int) -> None:
    _check_requirements()
    data = data.resolve()
    incoming = data / "incoming"

    download_args = (
        "download",
        "--url",
        DRIVE_URL,
        "--include-path",
        INCLUDE_PATH,
        "--pilot-size",
        str(PILOT_SIZE),
        "--data",
        str(data),
        "--output",
        str(incoming),
    )
    print("Checking the approved Drive folder and resuming downloads...", flush=True)
    _run_cli(*download_args)
    _run_cli(*download_args, "--approve-rest")

    pdfs = _pdf_paths(incoming)
    if not pdfs:
        raise RuntimeError(f"No PDFs found in {incoming}.")
    if len(pdfs) < PILOT_SIZE:
        print(f"Only {len(pdfs)} PDF(s) are listed in the selected Drive subfolder.")

    process_manifest = _read_json(data / "state" / "process.json")
    sample_size = max(len(pdfs), PILOT_SIZE)
    process_args = [
        "process",
        "--input",
        str(incoming),
        "--data",
        str(data),
        "--sample-size",
        str(sample_size),
        "--workers",
        str(workers),
        "--crop",
        "content",
        "--crop-padding-pt",
        "10",
        "--languages",
        LANGUAGES,
    ]
    if process_manifest:
        current_settings = process_manifest.get("settings", {})
        target_settings = {
            "input": str(incoming.resolve()),
            "sample_size": sample_size,
            "margin_percent": 3.0,
            "crop_mode": "content",
            "crop_padding_pt": 10.0,
            "languages": LANGUAGES,
            "ocr": True,
            "ocr_page_limit": None,
        }
        if current_settings != target_settings:
            process_args.append("--reprocess-pilot")

    print("Resuming PDF preparation, OCR, exports, and spelling/context checks...", flush=True)
    _run_cli(*process_args)
    show_status(data)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Resume the approved Hebrew PDF download and OCR workflow."
    )
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument(
        "--workers",
        type=int,
        default=min(4, os.cpu_count() or 1),
        help="Concurrent PDF workers (default: up to 4, limited by available CPUs)",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show download/OCR progress without starting work",
    )
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    data = args.data if args.data.is_absolute() else ROOT / args.data
    try:
        if args.status:
            show_status(data)
            return
        show_status(data)
        resume(data, args.workers)
    except (RuntimeError, subprocess.CalledProcessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
