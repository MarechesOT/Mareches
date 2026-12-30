from concurrent.futures import ThreadPoolExecutor
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree

import pymupdf as fitz

from mareches.cli import _download, _process, _process_one, _write_space_savings_report
from mareches.core import (
    add_pdf_bookmarks,
    build_pdf_bookmarks,
    apply_ocr_corrections,
    _needs_ocr_for_languages,
    contextual_ocr_suggestions,
    batch_groups,
    create_batches,
    process_pdf,
    hebrew_script_words,
    spellcheck_hebrew,
    spellcheck_yiddish,
    unknown_words,
    write_epub,
    write_spellcheck_report,
    write_tagged_text,
    write_text_export,
)
from mareches.review import create_app


class CoreTests(unittest.TestCase):
    def test_dictionary_matching_is_case_insensitive_and_deduplicated(self):
        self.assertEqual(unknown_words("Hello שלום hello עולם", {"hello", "שלום"}), ["עולם"])

    def test_hebrew_spellcheck_returns_hunspell_suggestions_once_per_word(self):
        response = (
            "@(#) Hunspell\n"
            "& קרושת 1 0: קדושת, קדוש\n\n"
            "*\n\n"
        )
        with patch("mareches.core.shutil.which", return_value="/usr/bin/hunspell"), patch(
            "mareches.core.subprocess.run",
            return_value=SimpleNamespace(stdout=response),
        ) as run:
            result = spellcheck_hebrew("קרושת קרושת קדושת")
        self.assertEqual(result, {"קרושת": ["קדושת"]})
        self.assertEqual(run.call_args.kwargs["input"], "קרושת\nקדושת\n")

    def test_known_ocr_correction_updates_page_and_layout_blocks(self):
        with tempfile.TemporaryDirectory() as directory:
            pages_path = Path(directory) / "pages.json"
            pages_path.write_text(
                json.dumps({
                    "pages": [{
                        "text": "מככוד קרושת",
                        "blocks": [{"text": "מככוד קרושת"}],
                    }],
                }),
                encoding="utf-8",
            )
            count = apply_ocr_corrections(
                pages_path,
                {"מככוד": "מכבוד", "קרושת": "קדושת"},
            )
            data = json.loads(pages_path.read_text(encoding="utf-8"))
            self.assertEqual(count, 2)
            self.assertEqual(data["pages"][0]["text"], "מכבוד קדושת")
            self.assertEqual(data["pages"][0]["blocks"][0]["text"], "מכבוד קדושת")

    def test_hebrew_language_rejects_latin_transliteration_text_layers(self):
        self.assertTrue(_needs_ocr_for_languages("ahju, keuyh ajhju,", "heb+yid+eng"))
        self.assertFalse(_needs_ocr_for_languages("לקוטי שיחות", "heb+yid+eng"))
        self.assertFalse(_needs_ocr_for_languages("ahju keuyh", "eng"))

    def test_yiddish_dictionary_uses_yiddish_hunspell_data(self):
        with patch(
            "mareches.core._hunspell_lookup",
            return_value={
                "מענטש": (True, []),
                "מענטשען": (False, ["מענטשן"]),
            },
        ) as lookup:
            result = spellcheck_yiddish("מענטש מענטשען")
        self.assertEqual(result, {"מענטשען": ["מענטשן"]})
        self.assertIn("yiddish", lookup.call_args.args[1])
        self.assertEqual(hebrew_script_words("ייִדיש"), ["יידיש"])

    def test_context_check_flags_dictionary_valid_ocr_variant_from_repeated_neighbors(self):
        pages = [
            {"page": number, "text": "מכבוד קדושת אדמו״ר"}
            for number in range(1, 4)
        ]
        pages.append({"page": 4, "text": "מכבוד קרושת אדמו״ר"})

        def lookup(words, _dictionary):
            return {word: (word == "קדושת", []) for word in words}

        with patch("mareches.core._hunspell_lookup", side_effect=lookup):
            findings = contextual_ocr_suggestions(pages)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["word"], "קרושת")
        self.assertEqual(findings[0]["suggestion"], "קדושת")
        self.assertEqual(findings[0]["page"], 4)

    def test_spellcheck_report_includes_context_findings_without_autocorrecting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pages_path = root / "pages.json"
            pages_path.write_text(
                json.dumps({
                    "pages": [{"page": 8, "text": "מכבוד קרושת אדמו״ר"}],
                }),
                encoding="utf-8",
            )
            finding = {
                "page": 8,
                "word": "קרושת",
                "suggestion": "קדושת",
                "context": "מכבוד [קרושת] אדמו",
                "evidence": 4,
            }
            target = root / "spellcheck.txt"
            with patch("mareches.core.spellcheck_hebrew_yiddish", return_value={}), patch(
                "mareches.core.contextual_ocr_suggestions", return_value=[finding]
            ):
                write_spellcheck_report(pages_path, target)
            report = target.read_text(encoding="utf-8")
            self.assertIn("Context review (heuristic; never auto-corrected)", report)
            self.assertIn("מכבוד [קרושת] אדמו -> קדושת", report)
            self.assertEqual(
                json.loads(pages_path.read_text(encoding="utf-8"))["pages"][0]["text"],
                "מכבוד קרושת אדמו״ר",
            )

    def test_batch_groups_obey_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = []
            for name in ("a.pdf", "b.pdf", "c.pdf"):
                path = root / name
                path.write_bytes(b"x" * 300)
                paths.append(path)
            groups = batch_groups(paths, max_bytes=600)
            self.assertEqual([len(group) for group in groups], [1, 1, 1])

    def test_batches_only_repackage_changed_files(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            output = data / "processed" / "book.pdf"
            output.parent.mkdir()
            output.write_bytes(b"first")
            self.assertEqual(len(create_batches(data, 10_000)), 1)
            self.assertEqual(create_batches(data, 10_000), [])
            output.write_bytes(b"updated")
            self.assertEqual(len(create_batches(data, 10_000)), 1)

    def test_epub_has_uncompressed_mimetype_first_and_text_export(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            review = root / "review" / "book"
            review.mkdir(parents=True)
            (review / "pages.json").write_text(
                json.dumps({
                    "title": "Book",
                    "pages": [{"page": 1, "text": "שלום & hello"}],
                }),
                encoding="utf-8",
            )
            text = write_text_export(review, root / "exports")
            self.assertEqual(text.read_text(encoding="utf-8"), "שלום & hello\n")
            epub = write_epub(review, root / "exports")
            with zipfile.ZipFile(epub) as archive:
                self.assertEqual(archive.namelist()[0], "mimetype")
                self.assertEqual(archive.read("mimetype"), b"application/epub+zip")
                self.assertIn("שלום &amp; hello", archive.read("OEBPS/content.xhtml").decode())

    def test_tagged_export_inlines_footnote_only_for_unique_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pages_path = root / "pages.json"
            pages_path.write_text(
                json.dumps({
                    "title": "ספר & ספר",
                    "pages": [{
                        "page": 1,
                        "width": 600,
                        "height": 800,
                        "text": "טקסט עם סימון 1",
                        "blocks": [
                            {
                                "bbox": [40, 100, 550, 200],
                                "text": "טקסט עם סימון 1",
                                "font_size": 10,
                            },
                            {
                                "bbox": [40, 740, 550, 760],
                                "text": "1. הערת שוליים",
                                "font_size": 6,
                            },
                        ],
                    }],
                }),
                encoding="utf-8",
            )
            target = write_tagged_text(pages_path, root / "exports")
            output = target.read_text(encoding="utf-8")
            self.assertIn('<document title="ספר &amp; ספר" lang="he" dir="rtl">', output)
            self.assertIn('<footnote id="1">הערת שוליים</footnote>', output)
            self.assertNotIn('placement="page-bottom"', output)
            ElementTree.fromstring(output)

    def test_tagged_export_keeps_ambiguous_footnote_at_page_bottom(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pages_path = root / "pages.json"
            pages_path.write_text(
                json.dumps({
                    "title": "Book",
                    "pages": [{
                        "page": 1,
                        "width": 600,
                        "height": 800,
                        "text": "References 1 and 1",
                        "blocks": [
                            {
                                "bbox": [40, 100, 550, 200],
                                "text": "References 1 and 1",
                                "font_size": 10,
                            },
                            {
                                "bbox": [40, 740, 550, 760],
                                "text": "1. Footnote text",
                                "font_size": 6,
                            },
                        ],
                    }],
                }),
                encoding="utf-8",
            )
            target = write_tagged_text(pages_path, root / "exports")
            output = target.read_text(encoding="utf-8")
            self.assertIn('<footnotes placement="page-bottom">', output)
            self.assertIn('<footnote marker="1">Footnote text</footnote>', output)

    def test_tagged_export_does_not_mistake_roman_page_number_for_footnote(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pages_path = root / "pages.json"
            pages_path.write_text(
                json.dumps({
                    "title": "Book",
                    "pages": [{
                        "page": 1,
                        "width": 600,
                        "height": 800,
                        "text": "Main content\nIV",
                        "blocks": [
                            {
                                "bbox": [40, 100, 550, 200],
                                "text": "Main content",
                                "font_size": 10,
                            },
                            {
                                "bbox": [300, 760, 310, 770],
                                "text": "IV",
                                "font_size": 6,
                            },
                        ],
                    }],
                }),
                encoding="utf-8",
            )
            target = write_tagged_text(pages_path, root / "exports")
            output = target.read_text(encoding="utf-8")
            self.assertNotIn("<footnotes", output)
            self.assertIn("<block dir=", output)
            self.assertIn("IV", output)

    def test_pdf_percent_crop_and_optimization(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            document = fitz.open()
            document.new_page(width=100, height=200)
            document.save(source)
            document.close()
            output, review = process_pdf(
                source,
                root / "processed",
                root / "review",
                3,
                "heb+yid+eng",
                do_ocr=False,
                crop_mode="percent",
            )
            self.assertTrue(output.is_file())
            self.assertIsNone(review)
            with fitz.open(output) as processed:
                self.assertAlmostEqual(processed[0].rect.width, 94)
                self.assertAlmostEqual(processed[0].rect.height, 188)

    def test_content_crop_follows_multiple_text_regions_and_keeps_padding(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            document = fitz.open()
            page = document.new_page(width=600, height=800)
            page.insert_text((100, 120), "Left column", fontsize=12)
            page.insert_text((400, 700), "Right column footer", fontsize=12)
            document.save(source)
            document.close()

            output, review = process_pdf(
                source,
                root / "processed",
                root / "review",
                None,
                "eng",
                do_ocr=True,
                crop_mode="content",
                crop_padding_pt=10,
            )
            self.assertTrue(output.is_file())
            self.assertIsNotNone(review)
            with fitz.open(output) as processed:
                page = processed[0]
                self.assertLess(page.rect.width, 450)
                self.assertLess(page.rect.height, 700)
                self.assertIn("Left column", page.get_text())
                self.assertIn("Right column footer", page.get_text())
            data = json.loads(review.read_text(encoding="utf-8"))
            self.assertEqual(data["pages"][0]["method"], "embedded-text")

    def test_ocr_page_limit_marks_text_exports_as_incomplete_sample(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            document = fitz.open()
            for index in range(3):
                page = document.new_page(width=600, height=800)
                page.insert_text((100, 120), f"Page {index + 1} has text", fontsize=12)
            document.save(source)
            document.close()

            _, pages_path = process_pdf(
                source,
                root / "processed",
                root / "review",
                None,
                "eng",
                ocr_page_limit=1,
            )
            self.assertIsNotNone(pages_path)
            data = json.loads(pages_path.read_text(encoding="utf-8"))
            self.assertEqual(len(data["pages"]), 1)
            self.assertEqual(data["total_pages"], 3)
            self.assertTrue(data["is_sample"])
            text = write_text_export(pages_path.parent, root / "exports")
            self.assertIn("not a complete transcription", text.read_text(encoding="utf-8"))
            tagged = write_tagged_text(pages_path, root / "exports")
            self.assertIn('scope="pages 1-1 of 3"', tagged.read_text(encoding="utf-8"))

    def test_pdf_processing_resumes_from_page_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.pdf"
            document = fitz.open()
            for _ in range(3):
                document.new_page()
            document.save(source)
            document.close()

            calls = []

            def fail_after_one_page(page, _fitz, _languages, _do_ocr):
                calls.append(page.number + 1)
                if page.number == 1 and len(calls) == 2:
                    raise RuntimeError("temporary OCR failure")
                return "עמוד", [], "tesseract", []

            with patch("mareches.core._page_text_and_bounds", side_effect=fail_after_one_page):
                with self.assertRaisesRegex(RuntimeError, "resumable"):
                    process_pdf(
                        source,
                        root / "processed",
                        root / "review",
                        None,
                        "heb",
                        crop_mode="none",
                    )

            checkpoint = root / "review" / "source" / "pages.partial.json"
            self.assertTrue(checkpoint.is_file())
            self.assertEqual(len(json.loads(checkpoint.read_text())["pages"]), 1)

            calls.clear()
            with patch(
                "mareches.core._page_text_and_bounds",
                side_effect=fail_after_one_page,
            ):
                _, pages_path = process_pdf(
                    source,
                    root / "processed",
                    root / "review",
                    None,
                    "heb",
                    crop_mode="none",
                )

            self.assertEqual(calls, [2, 3])
            self.assertEqual(len(json.loads(pages_path.read_text())["pages"]), 3)
            self.assertFalse(checkpoint.exists())

    def test_pdf_bookmarks_rename_numeric_outline_entries_from_ocr_headings(self):
        pages = [
            {"page": 1, "height": 800, "blocks": []},
            {
                "page": 2,
                "height": 800,
                "blocks": [
                    {"bbox": [20, 70, 40, 80], "text": "8", "font_size": 8},
                    {"bbox": [20, 104, 220, 125], "text": "בראשית ב", "font_size": 16},
                    {
                        "bbox": [20, 136, 350, 154],
                        "text": "סימני הגאולה בתקופתנו",
                        "font_size": 12,
                    },
                    {"bbox": [20, 180, 400, 200], "text": "גוף הטקסט", "font_size": 10},
                ],
            },
            {
                "page": 3,
                "height": 800,
                "blocks": [
                    {"bbox": [20, 104, 220, 125], "text": "נח א", "font_size": 16},
                    {"bbox": [20, 136, 350, 154], "text": "כותרת הפרק", "font_size": 12},
                    {"bbox": [20, 180, 400, 200], "text": "גוף הטקסט", "font_size": 10},
                ],
            },
        ]
        toc = build_pdf_bookmarks(
            pages,
            [[1, "Start", 1], [1, "01", 2], [1, "02", 3]],
        )
        self.assertEqual(toc, [
            [1, "בראשית ב — סימני הגאולה בתקופתנו", 2],
            [1, "נח א — כותרת הפרק", 3],
        ])

    def test_pdf_bookmarks_detect_headings_when_source_toc_is_invalid(self):
        pages = [
            {
                "page": 1,
                "height": 800,
                "blocks": [
                    {"bbox": [20, 120, 250, 140], "text": "מפתח ענינים", "font_size": 16},
                    {"bbox": [20, 180, 400, 200], "text": "גלות", "font_size": 10},
                ],
            },
            {
                "page": 2,
                "height": 800,
                "blocks": [
                    {"bbox": [20, 120, 250, 140], "text": "הכנת העולם לגאולה", "font_size": 16},
                    {"bbox": [20, 180, 400, 200], "text": "גלות", "font_size": 10},
                ],
            },
        ]
        self.assertEqual(
            build_pdf_bookmarks(pages, [[1, "01", 1], [1, "02", 1]]),
            [[1, "מפתח ענינים", 1], [1, "הכנת העולם לגאולה", 2]],
        )

    def test_pdf_bookmarks_are_written_to_the_finished_pdf(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf_path = root / "book.pdf"
            document = fitz.open()
            document.new_page()
            document.new_page()
            document.set_toc([[1, "Start", 1], [1, "01", 2]])
            document.save(pdf_path)
            document.close()
            pages_path = root / "pages.json"
            pages_path.write_text(
                json.dumps({
                    "total_pages": 2,
                    "pages": [
                        {"page": 1, "height": 800, "blocks": []},
                        {
                            "page": 2,
                            "height": 800,
                            "blocks": [
                                {"bbox": [20, 104, 220, 125], "text": "נח א", "font_size": 16},
                                {
                                    "bbox": [20, 136, 350, 154],
                                    "text": "כותרת הפרק",
                                    "font_size": 12,
                                },
                                {"bbox": [20, 180, 400, 200], "text": "גוף הטקסט", "font_size": 10},
                            ],
                        },
                    ],
                }),
                encoding="utf-8",
            )

            self.assertEqual(add_pdf_bookmarks(pdf_path, pages_path), 1)
            with fitz.open(pdf_path) as processed:
                self.assertEqual(processed.get_toc(), [[1, "נח א — כותרת הפרק", 2]])

    def test_space_savings_report_includes_per_pdf_and_total_savings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_dir = root / "incoming"
            processed_dir = root / "processed"
            source_dir.mkdir()
            processed_dir.mkdir()
            (source_dir / "book.pdf").write_bytes(b"x" * 1000)
            (processed_dir / "book.pdf").write_bytes(b"x" * 700)
            report = _write_space_savings_report(
                source_dir,
                processed_dir,
                root / "data",
                ["book.pdf"],
            )
            text = report.read_text(encoding="utf-8")
            self.assertIn("book.pdf", text)
            self.assertIn("30.00%", text)
            self.assertIn("TOTAL", text)

    def test_review_editor_flags_dictionary_misses_and_saves_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            review_dir = root / "review" / "book"
            review_dir.mkdir(parents=True)
            (root / "dictionaries").mkdir()
            (root / "dictionaries" / "yi.txt").write_text("שלום\n", encoding="utf-8")
            (review_dir / "pages.json").write_text(
                json.dumps({
                    "title": "Book",
                    "pages": [{"page": 1, "text": "שלום טעסט", "method": "tesseract"}],
                }),
                encoding="utf-8",
            )
            client = create_app(root).test_client()
            with patch("mareches.review.spellcheck_hebrew_yiddish", return_value={"טעסט": ["טקסט"]}), patch(
                "mareches.review.contextual_ocr_suggestions",
                return_value=[{
                    "page": 1,
                    "word": "טעסט",
                    "suggestion": "טקסט",
                    "context": "שלום [טעסט]",
                    "evidence": 3,
                }],
            ):
                response = client.get("/book/book")
            self.assertEqual(response.status_code, 200)
            self.assertIn("טעסט", response.get_data(as_text=True))
            self.assertIn("טקסט", response.get_data(as_text=True))
            self.assertIn("Context check (review only)", response.get_data(as_text=True))
            self.assertIn("Text source: tesseract", response.get_data(as_text=True))
            response = client.post("/book/book", data={"page_text": "שלום מתוקן"})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(
                (root / "exports" / "book.txt").read_text(encoding="utf-8"),
                "שלום מתוקן\n",
            )
            self.assertTrue((root / "exports" / "book.tagged.txt").is_file())

    def test_drive_download_stops_at_ten_until_approved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "incoming"
            args = SimpleNamespace(
                url="https://drive.google.com/drive/folders/public",
                output=str(output),
                data=str(root / "data"),
                pilot_size=10,
                include_path=None,
                approve_rest=False,
            )
            listed = [SimpleNamespace(id=f"id-{i}", path=f"{i:02}.pdf") for i in range(12)]

            def download(*, id, output, **kwargs):
                Path(output).write_bytes(id.encode())
                return output

            with patch("gdown.download_folder", return_value=listed), patch(
                "gdown.download", side_effect=download
            ) as download_mock:
                _download(args)
                self.assertEqual(download_mock.call_count, 10)
                _download(args)
                self.assertEqual(download_mock.call_count, 10)
                args.approve_rest = True
                _download(args)
                self.assertEqual(download_mock.call_count, 12)

    def test_drive_download_filters_to_selected_subfolder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = SimpleNamespace(
                url="https://drive.google.com/drive/folders/public",
                output=str(root / "incoming"),
                data=str(root / "data"),
                pilot_size=3,
                include_path="Hebrew/",
                approve_rest=False,
            )
            listed = [
                SimpleNamespace(id="english", path="English/book.pdf"),
                SimpleNamespace(id="hebrew-1", path="Hebrew/01.pdf"),
                SimpleNamespace(id="hebrew-2", path="Hebrew/02.pdf"),
                SimpleNamespace(id="other", path="Other/book.pdf"),
            ]

            def download(*, id, output, **kwargs):
                Path(output).write_bytes(id.encode())
                return output

            with patch("gdown.download_folder", return_value=listed), patch(
                "gdown.download", side_effect=download
            ) as download_mock:
                _download(args)
                self.assertEqual(download_mock.call_count, 2)
            manifest = json.loads((root / "data" / "state" / "download.json").read_text())
            self.assertEqual([entry["path"] for entry in manifest["files"]], [
                "Hebrew/01.pdf",
                "Hebrew/02.pdf",
            ])

    def test_drive_download_can_resume_after_data_folder_moves(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "data"
            old_output = root / "old" / "incoming"
            new_output = root / "new" / "incoming"
            (new_output / "Hebrew").mkdir(parents=True)
            (new_output / "Hebrew" / "01.pdf").write_bytes(b"already downloaded")
            state = data / "state"
            state.mkdir(parents=True)
            (state / "download.json").write_text(
                json.dumps({
                    "url": "https://drive.google.com/drive/folders/public",
                    "output": str(old_output.resolve()),
                    "pilot_size": 1,
                    "include_path": "Hebrew/",
                    "files": [{"id": "book-1", "path": "Hebrew/01.pdf"}],
                    "downloaded": ["Hebrew/01.pdf"],
                }),
                encoding="utf-8",
            )
            args = SimpleNamespace(
                url="https://drive.google.com/drive/folders/public",
                output=str(new_output),
                data=str(data),
                pilot_size=1,
                include_path="Hebrew/",
                approve_rest=False,
            )
            listed = [SimpleNamespace(id="book-1", path="Hebrew/01.pdf")]

            with patch("gdown.download_folder", return_value=listed), patch(
                "gdown.download"
            ) as download_mock:
                _download(args)

            download_mock.assert_not_called()
            manifest = json.loads((state / "download.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["output"], str(new_output.resolve()))

    def test_processing_waits_for_explicit_approval_after_ten(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            incoming = root / "incoming"
            incoming.mkdir()
            for index in range(12):
                (incoming / f"{index:02}.pdf").write_bytes(b"placeholder")
            args = SimpleNamespace(
                input=str(incoming),
                data=str(root / "data"),
                sample_size=10,
                margin_percent=3.0,
                crop="content",
                crop_padding_pt=10.0,
                languages="heb+yid+eng",
                no_ocr=True,
                ocr_page_limit=None,
                reprocess_pilot=False,
                approve_rest=False,
            )
            with patch("mareches.cli.ProcessPoolExecutor", ThreadPoolExecutor), patch(
                "mareches.cli.process_pdf",
                return_value=(Path("output.pdf"), None),
            ) as process_mock:
                _process(args)
                self.assertEqual(process_mock.call_count, 10)
                _process(args)
                self.assertEqual(process_mock.call_count, 10)
                args.approve_rest = True
                _process(args)
                self.assertEqual(process_mock.call_count, 12)

    def test_processing_runs_multiple_pdfs_in_worker_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            incoming = root / "incoming"
            incoming.mkdir()
            for index in range(3):
                document = fitz.open()
                page = document.new_page()
                page.insert_text((72, 72), f"Book {index}")
                document.save(incoming / f"{index:02}.pdf")
                document.close()
            args = SimpleNamespace(
                input=str(incoming),
                data=str(root / "data"),
                sample_size=3,
                margin_percent=3.0,
                crop="content",
                crop_padding_pt=10.0,
                languages="heb+yid+eng",
                no_ocr=True,
                ocr_page_limit=None,
                reprocess_pilot=False,
                approve_rest=False,
                workers=3,
            )
            _process(args)

            manifest = json.loads(
                (root / "data" / "state" / "process.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(manifest["completed"]), 3)
            self.assertEqual(
                len(list((root / "data" / "processed").rglob("*.pdf"))),
                3,
            )

    def test_worker_reuses_completed_ocr_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_dir = root / "incoming"
            source_dir.mkdir()
            source = source_dir / "Book.pdf"
            source.write_bytes(b"source")
            output_dir = root / "data" / "processed"
            output_dir.mkdir(parents=True)
            (output_dir / source.name).write_bytes(b"processed")
            review_dir = root / "data" / "review"
            book_review = review_dir / source.stem
            book_review.mkdir(parents=True)
            pages_path = book_review / "pages.json"
            pages_path.write_text(
                json.dumps({
                    "total_pages": 2,
                    "pages": [{"page": 1, "text": "א"}, {"page": 2, "text": "ב"}],
                }),
                encoding="utf-8",
            )
            args = SimpleNamespace(
                no_ocr=False,
                margin_percent=3.0,
                languages="heb+yid",
                crop="content",
                crop_padding_pt=10.0,
                ocr_page_limit=None,
            )

            with patch("mareches.cli.process_pdf") as process_mock, patch(
                "mareches.cli.load_ocr_corrections", return_value={}
            ), patch("mareches.cli.add_pdf_bookmarks") as bookmarks_mock, patch(
                "mareches.cli.write_text_export"
            ), patch(
                "mareches.cli.write_tagged_text"
            ), patch("mareches.cli.write_spellcheck_report"):
                result = _process_one(
                    "Book.pdf",
                    source_dir,
                    output_dir,
                    review_dir,
                    root / "data",
                    args,
                )

            self.assertEqual(result, "Book.pdf")
            process_mock.assert_not_called()
            bookmarks_mock.assert_called_once_with(output_dir / "Book.pdf", pages_path)


if __name__ == "__main__":
    unittest.main()
