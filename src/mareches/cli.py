from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import json
import os
from pathlib import Path

from mareches.core import (
    apply_ocr_corrections,
    add_pdf_bookmarks,
    create_batches,
    load_ocr_corrections,
    process_pdf,
    write_epub,
    write_spellcheck_report,
    write_tagged_text,
    write_text_export,
)


DEFAULT_DATA = Path("data")
MAX_BATCH_BYTES = 10_000_000_000


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def _drive_files(gdown, url: str, output: Path):
    listed = gdown.download_folder(
        url=url,
        output=str(output),
        quiet=True,
        skip_download=True,
    )
    return sorted(
        (item for item in listed if Path(item.path).suffix.casefold() == ".pdf"),
        key=lambda item: item.path.casefold(),
    )


def _download(args: argparse.Namespace) -> None:
    if args.pilot_size < 1:
        raise ValueError("--pilot-size must be at least 1.")
    try:
        import gdown
    except ImportError as error:
        raise RuntimeError("Drive downloads require gdown. Install the project dependencies.") from error
    output = Path(args.output)
    files = _drive_files(gdown, args.url, output)
    if args.include_path:
        prefix = args.include_path.replace("\\", "/").rstrip("/") + "/"
        files = [item for item in files if item.path.replace("\\", "/").startswith(prefix)]
    if not files:
        raise RuntimeError("No PDFs were listed. Check that the Drive folder is public and contains PDFs.")
    manifest_path = Path(args.data) / "state" / "download.json"
    entries = [{"id": item.id, "path": item.path} for item in files]
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest["url"] != args.url:
            raise RuntimeError("A different Drive download is already staged; use a separate --data folder.")
        if (
            manifest["files"] != entries
            or manifest["pilot_size"] != args.pilot_size
            or manifest.get("include_path") != args.include_path
        ):
            raise RuntimeError("The Drive folder listing changed. Do not mix it with the existing pilot.")
        if manifest["output"] != str(output.resolve()):
            manifest["output"] = str(output.resolve())
            _write_json(manifest_path, manifest)
    else:
        if args.approve_rest:
            raise RuntimeError("Download the pilot first; approval cannot skip the 10-PDF review stage.")
        manifest = {
            "url": args.url,
            "output": str(output.resolve()),
            "pilot_size": args.pilot_size,
            "include_path": args.include_path,
            "files": entries,
            "downloaded": [],
        }
        _write_json(manifest_path, manifest)

    pilot_count = min(args.pilot_size, len(files))
    downloaded = set(manifest["downloaded"])
    if args.approve_rest and len(downloaded.intersection(item["path"] for item in entries[:pilot_count])) < pilot_count:
        raise RuntimeError("Finish downloading the pilot before approving the remaining PDFs.")
    if args.approve_rest:
        selected = [item for item in entries[pilot_count:] if item["path"] not in downloaded]
    else:
        selected = [item for item in entries[:pilot_count] if item["path"] not in downloaded]
    if not selected:
        if args.approve_rest:
            print("All PDFs in this Drive folder have been downloaded.")
        else:
            remaining = len(entries) - pilot_count
            print(f"The {pilot_count}-PDF pilot is already downloaded; {remaining} PDF(s) are held for approval.")
        return

    output.mkdir(parents=True, exist_ok=True)
    for entry in selected:
        destination = (output / entry["path"]).resolve()
        try:
            destination.relative_to(output.resolve())
        except ValueError as error:
            raise RuntimeError(f"Drive listed an unsafe output path: {entry['path']}") from error
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_file() and destination.stat().st_size:
            downloaded.add(entry["path"])
            manifest["downloaded"] = sorted(downloaded)
            _write_json(manifest_path, manifest)
            continue
        result = gdown.download(
            id=entry["id"],
            output=str(destination),
            quiet=False,
            resume=True,
        )
        if not result or not destination.is_file():
            raise RuntimeError(f"Drive did not finish downloading {entry['path']}.")
        downloaded.add(entry["path"])
        manifest["downloaded"] = sorted(downloaded)
        _write_json(manifest_path, manifest)
        print(f"Downloaded {entry['path']}")
    print(f"Downloaded {len(selected)} PDF(s) to {output}.")
    if not args.approve_rest and len(entries) > pilot_count:
        print("Review the pilot before downloading the rest. Then rerun with --approve-rest.")


def _process_one(
    relative: str,
    source_dir: Path,
    processed: Path,
    review: Path,
    data_dir: Path,
    args: argparse.Namespace,
) -> str:
    source = source_dir / relative
    relative_parent = Path(relative).parent
    output_dir = processed / relative_parent
    review_dir = review / relative_parent
    existing_output = output_dir / source.name
    existing_review = review_dir / source.stem / "pages.json"
    if not args.no_ocr and existing_output.is_file() and existing_review.is_file():
        existing_data = json.loads(existing_review.read_text(encoding="utf-8"))
        total_pages = existing_data.get("total_pages")
        page_numbers = [page.get("page") for page in existing_data.get("pages", [])]
        if (
            isinstance(total_pages, int)
            and len(page_numbers) == total_pages
            and page_numbers == list(range(1, total_pages + 1))
        ):
            output, review_file = existing_output, existing_review
            print(f"Reusing completed OCR for {source.name}.")
        else:
            output, review_file = process_pdf(
                source,
                output_dir,
                review_dir,
                args.margin_percent,
                args.languages,
                do_ocr=True,
                crop_mode=args.crop,
                crop_padding_pt=args.crop_padding_pt,
                ocr_page_limit=args.ocr_page_limit,
            )
    else:
        output, review_file = process_pdf(
            source,
            output_dir,
            review_dir,
            args.margin_percent,
            args.languages,
            do_ocr=not args.no_ocr,
            crop_mode=args.crop,
            crop_padding_pt=args.crop_padding_pt,
            ocr_page_limit=args.ocr_page_limit,
        )
    print(f"Prepared {source} -> {output}")
    if review_file:
        print(f"OCR pages saved to {review_file}")
        corrections = load_ocr_corrections(
            data_dir / "dictionaries" / "corrections.json"
        )
        if corrections:
            corrected = apply_ocr_corrections(review_file, corrections)
            print(f"Applied {corrected} configured OCR correction(s).")
        bookmarks = add_pdf_bookmarks(output, review_file)
        print(f"Added or updated {bookmarks} PDF bookmark(s).")
        book_id = (relative_parent / Path(relative).stem).as_posix()
        print(write_text_export(review_file.parent, data_dir / "exports", book_id))
        print(write_tagged_text(review_file, data_dir / "exports", book_id))
        report_path = data_dir / "exports" / f"{book_id}.spellcheck.txt"
        print(write_spellcheck_report(review_file, report_path))
    return relative


def _write_space_savings_report(
    source_dir: Path,
    processed_dir: Path,
    data_dir: Path,
    relative_files: list[str],
) -> Path:
    rows = []
    for relative in relative_files:
        source = source_dir / relative
        processed = processed_dir / Path(relative).parent / Path(relative).name
        if source.is_file() and processed.is_file():
            source_bytes = source.stat().st_size
            processed_bytes = processed.stat().st_size
            rows.append((relative, source_bytes, processed_bytes))

    original_total = sum(source_bytes for _, source_bytes, _ in rows)
    processed_total = sum(processed_bytes for _, _, processed_bytes in rows)
    saved_total = original_total - processed_total

    def format_size(byte_count: int) -> str:
        amount = float(abs(byte_count))
        for unit in ("B", "KiB", "MiB", "GiB"):
            if amount < 1024 or unit == "GiB":
                value = f"{amount:.2f} {unit}"
                break
            amount /= 1024
        return f"-{value}" if byte_count < 0 else value

    lines = [
        "PDF space-savings report",
        "Positive savings mean the processed PDF is smaller; negative means it grew.",
        "",
        f"{'PDF':<52} {'Original':>12} {'Processed':>12} {'Saved':>12} {'Saved %':>9}",
        "-" * 101,
    ]
    for relative, source_bytes, processed_bytes in rows:
        saved = source_bytes - processed_bytes
        percentage = saved / source_bytes * 100 if source_bytes else 0
        lines.append(
            f"{relative:<52.52} {format_size(source_bytes):>12} "
            f"{format_size(processed_bytes):>12} {format_size(saved):>12} "
            f"{percentage:>8.2f}%"
        )
    percentage = saved_total / original_total * 100 if original_total else 0
    lines.extend([
        "-" * 101,
        f"{'TOTAL':<52} {format_size(original_total):>12} "
        f"{format_size(processed_total):>12} {format_size(saved_total):>12} "
        f"{percentage:>8.2f}%",
        f"Processed PDFs included: {len(rows)}/{len(relative_files)}",
    ])

    target = data_dir / "exports" / "space-savings.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".txt.tmp")
    temp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    temp.replace(target)
    print(f"Space-savings report: {target}")
    return target


def _update_finished_pdf_bookmarks(
    relative_files: list[str],
    processed_dir: Path,
    review_dir: Path,
) -> None:
    for relative in relative_files:
        relative_path = Path(relative)
        processed = processed_dir / relative_path.parent / relative_path.name
        pages_path = review_dir / relative_path.parent / relative_path.stem / "pages.json"
        if processed.is_file() and pages_path.is_file():
            count = add_pdf_bookmarks(processed, pages_path)
            print(f"{relative}: {count} PDF bookmark(s).")


def _process(args: argparse.Namespace) -> None:
    if args.sample_size < 1:
        raise ValueError("--sample-size must be at least 1.")
    workers = getattr(args, "workers", 1)
    if workers < 1:
        raise ValueError("--workers must be at least 1.")
    source_dir = Path(args.input)
    files = [path for path in source_dir.rglob("*") if path.is_file() and path.suffix.casefold() == ".pdf"]
    if not files:
        raise RuntimeError(f"No PDF files found under {source_dir}.")
    data_dir = Path(args.data)
    processed = data_dir / "processed"
    review = data_dir / "review"
    manifest_path = data_dir / "state" / "process.json"
    relative_files = [
        path.relative_to(source_dir).as_posix()
        for path in sorted(files, key=lambda item: item.relative_to(source_dir).as_posix().casefold())
    ]
    settings = {
        "input": str(source_dir.resolve()),
        "sample_size": args.sample_size,
        "margin_percent": args.margin_percent,
        "crop_mode": args.crop,
        "crop_padding_pt": args.crop_padding_pt,
        "languages": args.languages,
        "ocr": not args.no_ocr,
        "ocr_page_limit": args.ocr_page_limit,
    }
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        previous_files = manifest["files"]
        if relative_files[:len(previous_files)] != previous_files:
            raise RuntimeError("The PDF input list changed. Do not mix it with the existing pilot.")
        if manifest["settings"] != settings:
            if not args.reprocess_pilot or args.approve_rest:
                raise RuntimeError(
                    "Processing options differ from the pilot. Use --reprocess-pilot "
                    "to redo the pilot before approving the remainder."
                )
            manifest["settings"] = settings
            manifest["completed"] = []
        if relative_files != previous_files:
            if not args.approve_rest:
                raise RuntimeError("New PDFs appeared after the pilot. Review it, then use --approve-rest.")
            manifest["files"] = relative_files
    else:
        if args.approve_rest:
            raise RuntimeError("Process the pilot first; approval cannot skip the 10-PDF review stage.")
        manifest = {"settings": settings, "files": relative_files, "completed": []}
    completed = set(manifest["completed"])
    pilot_files = manifest["files"][:args.sample_size]
    if args.approve_rest and not set(pilot_files).issubset(completed):
        raise RuntimeError("Finish processing the pilot before approving the remaining PDFs.")
    if args.approve_rest:
        selected = [name for name in manifest["files"] if name not in completed]
    else:
        selected = [name for name in pilot_files if name not in completed]
    if not args.approve_rest and not selected:
        _update_finished_pdf_bookmarks(manifest["files"], processed, review)
        _write_space_savings_report(source_dir, processed, data_dir, manifest["files"])
        remaining = max(0, len(manifest["files"]) - len(manifest["completed"]))
        if remaining:
            print(f"Pilot is prepared; {remaining} PDF(s) are waiting for your review and approval.")
            print("After reviewing, rerun with --approve-rest to process the remainder.")
        else:
            print("All staged PDFs are processed.")
        return
    _write_json(manifest_path, manifest)
    failures: list[tuple[str, Exception]] = []
    with ProcessPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(
                _process_one,
                relative,
                source_dir,
                processed,
                review,
                data_dir,
                args,
            ): relative
            for relative in selected
        }
        for future in as_completed(futures):
            relative = futures[future]
            try:
                completed_relative = future.result()
            except Exception as error:
                failures.append((relative, error))
                print(f"Failed {relative}: {error}")
                continue
            manifest["completed"].append(completed_relative)
            manifest["completed"].sort()
            _write_json(manifest_path, manifest)
    _update_finished_pdf_bookmarks(manifest["files"], processed, review)
    _write_space_savings_report(source_dir, processed, data_dir, manifest["files"])
    if failures:
        failed_files = ", ".join(relative for relative, _ in failures)
        raise RuntimeError(
            f"{len(failures)} PDF(s) failed processing: {failed_files}. "
            "Successful files are recorded and can be resumed."
        ) from failures[0][1]
    remaining = max(0, len(manifest["files"]) - len(manifest["completed"]))
    if remaining:
        print(f"Pilot complete: {len(manifest['completed'])} of {len(manifest['files'])} PDF(s).")
        print("Review the results, then rerun with --approve-rest to process the remainder.")
    else:
        print("All staged PDFs are processed.")


def _review(args: argparse.Namespace) -> None:
    from mareches.review import create_app

    app = create_app(Path(args.data))
    app.run(host="127.0.0.1", port=args.port, debug=False)


def _export(args: argparse.Namespace) -> None:
    data_dir = Path(args.data)
    review_root = (data_dir / "review").resolve()
    review_dir = (review_root / args.book).resolve()
    if not review_dir.is_relative_to(review_root):
        raise ValueError("Book path must stay under the review folder.")
    if not (review_dir / "pages.json").is_file():
        raise RuntimeError(f"No OCR results found for {args.book!r} in {review_dir}.")
    print(write_epub(review_dir, data_dir / "exports", args.title, args.book))


def _package(args: argparse.Namespace) -> None:
    max_bytes = int(args.max_gb * 1_000_000_000)
    if max_bytes <= 0 or max_bytes > MAX_BATCH_BYTES:
        raise ValueError("--max-gb must be greater than 0 and no more than 10.")
    archives = create_batches(Path(args.data), max_bytes)
    if not archives:
        print("No new or changed files to package.")
        return
    for archive in archives:
        print(f"Created {archive} ({archive.stat().st_size:,} bytes)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mareches")
    commands = parser.add_subparsers(dest="command", required=True)

    download = commands.add_parser("download", help="Download a publicly shared Google Drive folder")
    download.add_argument("--url", required=True)
    download.add_argument("--output", default=str(DEFAULT_DATA / "incoming"))
    download.add_argument("--data", default=str(DEFAULT_DATA))
    download.add_argument("--pilot-size", type=int, default=10)
    download.add_argument(
        "--include-path",
        help="Only list PDFs beneath this relative Drive folder path (for example: Hebrew/)",
    )
    download.add_argument(
        "--approve-rest",
        action="store_true",
        help="Download PDFs after the pilot has been reviewed",
    )
    download.set_defaults(func=_download)

    process = commands.add_parser("process", help="Crop/optimize PDFs and OCR their pages")
    process.add_argument("--input", default=str(DEFAULT_DATA / "incoming"))
    process.add_argument("--data", default=str(DEFAULT_DATA))
    process.add_argument("--margin-percent", type=float, default=3.0)
    process.add_argument(
        "--crop",
        choices=("content", "percent", "none"),
        default="content",
        help="Crop to detected page content, use --margin-percent, or leave pages unchanged",
    )
    process.add_argument(
        "--crop-padding-pt",
        type=float,
        default=10.0,
        help="Extra whitespace around detected content (content crop mode only)",
    )
    process.add_argument("--languages", default="heb+yid+eng")
    process.add_argument(
        "--ocr-page-limit",
        type=int,
        help="OCR only the first N pages per PDF while still preparing the full PDF",
    )
    process.add_argument("--no-ocr", action="store_true")
    process.add_argument("--sample-size", type=int, default=10)
    process.add_argument(
        "--workers",
        type=int,
        default=min(5, os.cpu_count() or 1),
        help="PDFs to process concurrently (default: up to 5, limited by available CPUs)",
    )
    process.add_argument(
        "--reprocess-pilot",
        action="store_true",
        help="Re-run the existing pilot with changed processing options",
    )
    process.add_argument(
        "--approve-rest",
        action="store_true",
        help="Process PDFs after the pilot has been reviewed",
    )
    process.set_defaults(func=_process)

    review = commands.add_parser("review", help="Open the local OCR correction editor")
    review.add_argument("--data", default=str(DEFAULT_DATA))
    review.add_argument("--port", type=int, default=8765)
    review.set_defaults(func=_review)

    export = commands.add_parser("export-epub", help="Create a text EPUB from reviewed OCR")
    export.add_argument("book", help="PDF filename stem / OCR review folder name")
    export.add_argument("--title")
    export.add_argument("--data", default=str(DEFAULT_DATA))
    export.set_defaults(func=_export)

    package = commands.add_parser("package", help="Create resumable ZIP batches of new/changed output")
    package.add_argument("--data", default=str(DEFAULT_DATA))
    package.add_argument("--max-gb", type=float, default=10.0)
    package.set_defaults(func=_package)
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
    except (RuntimeError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
