from __future__ import annotations

import hashlib
import json
import re
import shutil
import statistics
import subprocess
import zipfile
from pathlib import Path
from typing import Iterable
from xml.sax.saxutils import escape, quoteattr


YIDDISH_DICTIONARY = Path(__file__).with_name("dictionaries") / "yiddish" / "yi"
OCR_CONFUSABLES = (
    ("ר", "ד"), ("ד", "ר"), ("ו", "י"), ("י", "ו"),
    ("ה", "ח"), ("ח", "ה"), ("ב", "כ"), ("כ", "ב"),
    ("ס", "ם"), ("ם", "ס"), ("ן", "ו"), ("ו", "ן"),
    ("צ", "ע"), ("ע", "צ"),
)
TORAH_PORTION_NAMES = tuple(sorted({
    "בראשית", "נח", "לךלך", "וירא", "חיישרה", "תולדות", "ויצא", "וישלח",
    "וישב", "מקץ", "ויגש", "ויחי", "שמות", "וארא", "בא", "בשלח", "יתרו",
    "משפטים", "תרומה", "תצוה", "כיתשא", "ויקהל", "פקודי", "ויקרא", "צו",
    "שמיני", "תזריע", "מצורע", "אחרימות", "קדושים", "אמור", "בהר",
    "בחוקותי", "במדבר", "נשא", "בהעלותך", "שלח", "קרח", "חוקת", "בלק",
    "פינחס", "מטות", "מסעי", "דברים", "ואתחנן", "עקב", "ראה", "שופטים",
    "כיתצא", "כיתבוא", "נצבים", "וילך", "האזינו", "וזאתהברכה",
}, key=len, reverse=True))


def load_dictionary_words(directory: Path) -> set[str]:
    words: set[str] = set()
    if not directory.exists():
        return words
    for path in sorted(directory.glob("*.txt")):
        for line in path.read_text(encoding="utf-8").splitlines():
            word = line.strip()
            if word and not word.startswith("#"):
                words.add(word.casefold())
    return words


def unknown_words(text: str, dictionary: set[str]) -> list[str]:
    tokens = re.findall(r"[^\W_]+", text, flags=re.UNICODE)
    return sorted({word for word in tokens if word.casefold() not in dictionary}, key=str.casefold)


def hebrew_script_words(text: str) -> list[str]:
    raw_words = re.findall(
        r"[\u05d0-\u05ea\u05f0-\u05f2][\u0591-\u05c7\u05d0-\u05ea\u05f0-\u05f2]*",
        text,
    )
    return list(dict.fromkeys(
        "".join(character for character in word if not "\u0591" <= character <= "\u05c7")
        for word in raw_words
    ))


def _hunspell_lookup(words: list[str], dictionary: str) -> dict[str, tuple[bool, list[str]]]:
    if not words:
        return {}
    if not shutil.which("hunspell"):
        raise RuntimeError("Spellchecking requires Hunspell. Install hunspell and hunspell-he.")
    result = subprocess.run(
        ["hunspell", "-a", "-d", dictionary],
        input="\n".join(words) + "\n",
        capture_output=True,
        check=True,
        text=True,
    )
    responses = [line for line in result.stdout.splitlines()[1:] if line]
    if len(responses) != len(words):
        raise RuntimeError(
            f"Hunspell returned an unexpected number of word-check results for {dictionary}."
        )
    checked = {}
    for word, response in zip(words, responses):
        if response.startswith(("& ", "# ")):
            _, _, remainder = response.partition(" ")
            _, separator, suggestions = remainder.partition(":")
            checked[word] = (
                False,
                [item.strip() for item in suggestions.split(",") if item.strip()]
                if separator else [],
            )
        elif response.startswith(("*", "+", "-")):
            checked[word] = (True, [])
        else:
            raise RuntimeError(f"Unrecognized Hunspell response for {word!r}: {response}")
    return checked


def _with_known_ocr_corrections(
    words: list[str],
    misspellings: dict[str, list[str]],
) -> dict[str, list[str]]:
    for word, correction in _default_ocr_corrections().items():
        if word in words:
            misspellings[word] = [correction]
    return misspellings


def spellcheck_hebrew(text: str) -> dict[str, list[str]]:
    words = hebrew_script_words(text)
    checked = _hunspell_lookup(words, "he_IL")
    misspellings = {
        word: suggestions
        for word, (valid, suggestions) in checked.items()
        if not valid
    }
    return _with_known_ocr_corrections(words, misspellings)


def spellcheck_yiddish(text: str) -> dict[str, list[str]]:
    words = hebrew_script_words(text)
    if not words:
        return {}
    if not (
        YIDDISH_DICTIONARY.with_suffix(".aff").is_file()
        and YIDDISH_DICTIONARY.with_suffix(".dic").is_file()
    ):
        raise RuntimeError(f"Bundled Yiddish dictionary is missing at {YIDDISH_DICTIONARY.parent}.")
    return {
        word: suggestions
        for word, (valid, suggestions) in _hunspell_lookup(words, str(YIDDISH_DICTIONARY)).items()
        if not valid
    }


def spellcheck_hebrew_yiddish(text: str) -> dict[str, list[str]]:
    words = hebrew_script_words(text)
    if not words:
        return {}
    hebrew = _hunspell_lookup(words, "he_IL")
    yiddish = _hunspell_lookup(words, str(YIDDISH_DICTIONARY))
    misspellings = {
        word: list(dict.fromkeys(hebrew[word][1] + yiddish[word][1]))
        for word in words
        if not hebrew[word][0] and not yiddish[word][0]
    }
    return _with_known_ocr_corrections(words, misspellings)


def _ocr_variants(word: str) -> set[str]:
    return {
        word[:index] + replacement + word[index + 1:]
        for index, character in enumerate(word)
        for source, replacement in OCR_CONFUSABLES
        if character == source
    }


def contextual_ocr_suggestions(pages: list[dict]) -> list[dict[str, str | int]]:
    tokenized_pages = [(page, hebrew_script_words(page.get("text", ""))) for page in pages]
    word_counts: dict[str, int] = {}
    bigram_counts: dict[tuple[str, str], int] = {}
    for _, tokens in tokenized_pages:
        for word in tokens:
            word_counts[word] = word_counts.get(word, 0) + 1
        for left, right in zip(tokens, tokens[1:]):
            pair = (left, right)
            bigram_counts[pair] = bigram_counts.get(pair, 0) + 1

    variants_by_word = {
        word: {
            candidate
            for candidate in _ocr_variants(word)
            if word_counts.get(candidate, 0) >= 2
        }
        for word, count in word_counts.items()
        if count <= 2 and len(word) >= 3
    }
    candidates = sorted(set().union(*variants_by_word.values()) if variants_by_word else set())
    if not candidates:
        return []
    hebrew = _hunspell_lookup(candidates, "he_IL")
    yiddish = _hunspell_lookup(candidates, str(YIDDISH_DICTIONARY))
    valid = {
        candidate
        for candidate in candidates
        if hebrew[candidate][0] or yiddish[candidate][0]
    }
    findings = []
    seen = set()
    for page, tokens in tokenized_pages:
        for index, word in enumerate(tokens):
            if word_counts.get(word, 0) > 2:
                continue
            left = tokens[index - 1] if index else None
            right = tokens[index + 1] if index + 1 < len(tokens) else None
            current_pairs = [(left, word), (word, right)]
            current_support = sum(
                bigram_counts.get(pair, 0)
                for pair in current_pairs
                if pair[0] is not None and pair[1] is not None
            )
            ranked = []
            for candidate in variants_by_word.get(word, set()) & valid:
                candidate_pairs = [(left, candidate), (candidate, right)]
                support = sum(
                    bigram_counts.get(pair, 0)
                    for pair in candidate_pairs
                    if pair[0] is not None and pair[1] is not None
                )
                if support >= 3 and support >= current_support + 2:
                    ranked.append((support, candidate))
            ranked.sort(reverse=True)
            if not ranked or (len(ranked) > 1 and ranked[0][0] == ranked[1][0]):
                continue
            support, candidate = ranked[0]
            key = (page.get("page", 0), word, candidate)
            if key in seen:
                continue
            seen.add(key)
            findings.append({
                "page": int(page.get("page", 0)),
                "word": word,
                "suggestion": candidate,
                "context": " ".join(
                    token for token in (left, f"[{word}]", right) if token is not None
                ),
                "evidence": support,
            })
    return findings


def write_spellcheck_report(pages_path: Path, target: Path) -> Path:
    data = json.loads(pages_path.read_text(encoding="utf-8"))
    pages = data["pages"]
    text = "\n".join(page.get("text", "") for page in pages)
    misspellings = spellcheck_hebrew_yiddish(text)
    contextual = contextual_ocr_suggestions(pages)
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "Local Hunspell Hebrew and Yiddish spelling check.",
        "Words absent from both dictionaries may be valid names, abbreviations, or rare forms.",
        "Suggestions are hints; review before changing the text.",
        "",
    ]
    for word, suggestions in misspellings.items():
        suffix = f" -> {', '.join(suggestions)}" if suggestions else ""
        lines.append(f"{word}{suffix}")
    lines.extend(["", "Context review (heuristic; never auto-corrected):"])
    if not contextual:
        lines.append("No repeated-context OCR anomalies detected.")
    for finding in contextual:
        lines.append(
            f"Page {finding['page']}: {finding['context']} -> {finding['suggestion']} "
            f"(similar neighboring-word context repeated {finding['evidence']} times)"
        )
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def load_ocr_corrections(path: Path) -> dict[str, str]:
    data = _default_ocr_corrections()
    if path.exists():
        user_data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(user_data, dict):
            raise ValueError(f"OCR corrections in {path} must be a JSON object.")
        data.update(user_data)
    if not isinstance(data, dict) or any(
        not isinstance(source, str)
        or not source
        or not isinstance(target, str)
        or not target
        for source, target in data.items()
    ):
        raise ValueError(f"OCR corrections in {path} must map nonempty words to nonempty words.")
    return data


def _default_ocr_corrections() -> dict[str, str]:
    defaults_path = Path(__file__).with_name("hebrew_ocr_corrections.json")
    data = json.loads(defaults_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or any(
        not isinstance(source, str)
        or not source
        or not isinstance(target, str)
        or not target
        for source, target in data.items()
    ):
        raise ValueError(f"Built-in OCR corrections in {defaults_path} must map nonempty words.")
    return data


def apply_ocr_corrections(pages_path: Path, corrections: dict[str, str]) -> int:
    data = json.loads(pages_path.read_text(encoding="utf-8"))
    corrected_count = 0
    for page in data["pages"]:
        for field in ("text",):
            text = page.get(field, "")
            for source, target in corrections.items():
                text, count = re.subn(
                    rf"(?<!\w){re.escape(source)}(?!\w)",
                    lambda _: target,
                    text,
                )
                if field == "text":
                    corrected_count += count
            page[field] = text
        for block in page.get("blocks", []):
            text = block.get("text", "")
            for source, target in corrections.items():
                text, count = re.subn(
                    rf"(?<!\w){re.escape(source)}(?!\w)",
                    lambda _: target,
                    text,
                )
            block["text"] = text
    temp = pages_path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(pages_path)
    return corrected_count


def write_text_export(
    review_dir: Path,
    export_dir: Path,
    book_id: str | None = None,
) -> Path:
    data = json.loads((review_dir / "pages.json").read_text(encoding="utf-8"))
    text = "\n\n".join(page["text"].rstrip() for page in data["pages"]).strip() + "\n"
    if data.get("is_sample"):
        text = (
            f"[OCR SAMPLE: pages 1-{len(data['pages'])} of {data['total_pages']}; "
            "this is not a complete transcription]\n\n"
            + text
        )
    export_dir.mkdir(parents=True, exist_ok=True)
    target = export_dir / f"{book_id or review_dir.name}.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def _note_marker(text: str) -> tuple[str | None, str]:
    match = re.match(r"^\s*(\d{1,3}|[א-ת]{1,3})[.)。：]\s*(.+)$", text, flags=re.DOTALL)
    if not match:
        return None, text.strip()
    return match.group(1), match.group(2).strip()


def _needs_ocr_for_languages(text: str, languages: str) -> bool:
    if "heb" not in languages.split("+"):
        return False
    letters = [character for character in text if character.isalpha()]
    if not letters:
        return True
    hebrew_letters = sum("\u0590" <= character <= "\u05ff" for character in letters)
    return hebrew_letters / len(letters) < 0.15


def _tagged_page(page: dict) -> str:
    page_number = int(page["page"])
    width = float(page.get("width", 0))
    height = float(page.get("height", 0))
    blocks = page.get("blocks", [])
    page_text = page.get("text", "").strip()
    direction = (
        "rtl"
        if any("\u0590" <= character <= "\u05ff" for character in page_text)
        else "ltr"
    )
    if not blocks or page.get("reviewed"):
        blocks = [{"text": page_text, "bbox": None, "font_size": None}]

    sizes = [
        float(block["font_size"])
        for block in blocks
        if block.get("font_size") and float(block["font_size"]) > 0
    ]
    typical_size = sorted(sizes)[len(sizes) // 2] if sizes else None
    footnote_indexes = []
    for index, block in enumerate(blocks):
        bbox = block.get("bbox")
        text = block.get("text", "").strip()
        if not bbox or not height or not text:
            continue
        marker, _ = _note_marker(text)
        small_type = (
            typical_size is not None
            and block.get("font_size") is not None
            and float(block["font_size"]) <= typical_size * 0.78
            and sum(character.isalpha() for character in text) >= 6
        )
        if bbox[1] >= height * 0.72 and (marker is not None or small_type):
            footnote_indexes.append(index)

    inline_notes: dict[int, tuple[str, str]] = {}
    bottom_notes: list[tuple[str | None, str]] = []
    body_text = "\n\n".join(
        block.get("text", "").strip()
        for index, block in enumerate(blocks)
        if index not in footnote_indexes and block.get("text", "").strip()
    )
    for index in footnote_indexes:
        marker, note = _note_marker(blocks[index].get("text", ""))
        marker_pattern = (
            re.compile(rf"(?<!\d){re.escape(marker)}(?!\d)")
            if marker and marker.isdigit()
            else None
        )
        matches = list(marker_pattern.finditer(body_text)) if marker_pattern else []
        if len(matches) == 1:
            inline_notes[index] = (marker, note)
            body_text = (
                body_text[:matches[0].start()]
                + f"\x00FN{index}\x00"
                + body_text[matches[0].end():]
            )
        else:
            bottom_notes.append((marker, note))

    lines = [
        f"<page n={quoteattr(str(page_number))} "
        f"width={quoteattr(f'{width:g}')} height={quoteattr(f'{height:g}')}"
        f" dir={quoteattr(direction)}>"
    ]
    if footnote_indexes:
        tagged_body = escape(body_text)
        for index, (marker, note) in inline_notes.items():
            tagged_body = tagged_body.replace(
                f"\x00FN{index}\x00",
                f"<footnote id={quoteattr(marker)}>{escape(note)}</footnote>",
            )
        if tagged_body:
            lines.append(f'<body dir="{direction}">{tagged_body}</body>')
    else:
        for block in blocks:
            if block.get("text", "").strip():
                bbox = block.get("bbox")
                block_type = "heading" if (
                    bbox and height and bbox[1] < height * 0.28
                    and len(block["text"].strip()) <= 80
                    and typical_size and block.get("font_size")
                    and float(block["font_size"]) >= typical_size * 1.3
                ) else "block"
                lines.append(
                    f'<{block_type} dir="{direction}">'
                    f"{escape(block['text'].strip())}</{block_type}>"
                )
    if bottom_notes:
        lines.append('<footnotes placement="page-bottom">')
        for marker, note in bottom_notes:
            marker_attribute = f" marker={quoteattr(marker)}" if marker else ""
            lines.append(f"<footnote{marker_attribute}>{escape(note)}</footnote>")
        lines.append("</footnotes>")
    lines.append("</page>")
    return "\n".join(lines)


def write_tagged_text(
    pages_path: Path,
    export_dir: Path,
    book_id: str | None = None,
) -> Path:
    data = json.loads(pages_path.read_text(encoding="utf-8"))
    export_dir.mkdir(parents=True, exist_ok=True)
    target = export_dir / f"{book_id or pages_path.parent.name}.tagged.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    all_text = "".join(page.get("text", "") for page in data["pages"])
    direction = (
        "rtl"
        if any("\u0590" <= character <= "\u05ff" for character in all_text)
        else "ltr"
    )
    language = "he" if direction == "rtl" else "und"
    scope = (
        quoteattr(f"pages 1-{len(data['pages'])} of {data['total_pages']}")
        if data.get("is_sample")
        else None
    )
    lines = [
        f"<document title={quoteattr(data.get('title', pages_path.parent.name))} "
        f"lang={quoteattr(language)} dir={quoteattr(direction)}"
        + (f" scope={scope}" if scope else "")
        + ">",
        *(_tagged_page(page) for page in data["pages"]),
        "</document>",
    ]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def write_epub(
    review_dir: Path,
    export_dir: Path,
    title: str | None = None,
    book_id: str | None = None,
) -> Path:
    data = json.loads((review_dir / "pages.json").read_text(encoding="utf-8"))
    title = title or data.get("title") or review_dir.name
    pages = data["pages"]
    export_dir.mkdir(parents=True, exist_ok=True)
    target = export_dir / f"{book_id or review_dir.name}.epub"
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".epub.tmp")
    xhtml_pages = []
    for page in pages:
        body = escape(page["text"]).replace("\n", "<br />\n")
        xhtml_pages.append(
            '<section xmlns="http://www.w3.org/1999/xhtml">'
            f"<h2>Page {page['page']}</h2><p>{body}</p></section>"
        )
    content = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml">'
        '<head><title>' + escape(title) + '</title>'
        '<meta charset="utf-8" /></head><body>'
        + "".join(xhtml_pages)
        + "</body></html>"
    )
    nav = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops">'
        '<head><title>Contents</title></head><body><nav epub:type="toc">'
        '<h1>Contents</h1><ol><li><a href="content.xhtml">'
        + escape(title)
        + "</a></li></ol></nav></body></html>"
    )
    package = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
        'unique-identifier="book-id"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:identifier id="book-id">urn:uuid:mareches-'
        + hashlib.sha256(review_dir.name.encode()).hexdigest()
        + '</dc:identifier><dc:title>'
        + escape(title)
        + '</dc:title><dc:language>yi</dc:language></metadata>'
        '<manifest><item id="content" href="content.xhtml" '
        'media-type="application/xhtml+xml"/><item id="nav" href="nav.xhtml" '
        'media-type="application/xhtml+xml" properties="nav"/></manifest>'
        '<spine><itemref idref="content"/></spine></package>'
    )
    container = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/package.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    with zipfile.ZipFile(temp, "w") as archive:
        archive.writestr(
            "mimetype",
            "application/epub+zip",
            compress_type=zipfile.ZIP_STORED,
        )
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/package.opf", package)
        archive.writestr("OEBPS/nav.xhtml", nav)
        archive.writestr("OEBPS/content.xhtml", content)
    temp.replace(target)
    return target


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def batch_groups(paths: Iterable[Path], max_bytes: int) -> list[list[Path]]:
    groups: list[list[Path]] = []
    current: list[Path] = []
    current_size = 0
    for path in sorted(paths, key=lambda item: str(item)):
        estimated_size = path.stat().st_size + len(path.name.encode("utf-8")) + 200
        if estimated_size > max_bytes:
            raise ValueError(f"{path} is too large to fit in a {max_bytes}-byte batch")
        if current and current_size + estimated_size > max_bytes:
            groups.append(current)
            current, current_size = [], 0
        current.append(path)
        current_size += estimated_size
    if current:
        groups.append(current)
    return groups


def create_batches(data_dir: Path, max_bytes: int) -> list[Path]:
    sources = []
    for folder in ("processed", "review", "exports"):
        root = data_dir / folder
        if root.exists():
            sources.extend(path for path in root.rglob("*") if path.is_file())

    state_dir = data_dir / "state"
    ledger_path = state_dir / "batches.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.exists() else {
        "packaged": {},
        "next_batch": 1,
    }
    new_sources = []
    for path in sources:
        relative = path.relative_to(data_dir).as_posix()
        digest = _file_digest(path)
        if ledger["packaged"].get(relative) != digest:
            new_sources.append((path, relative, digest))
    if not new_sources:
        return []

    batch_dir = data_dir / "batches"
    batch_dir.mkdir(parents=True, exist_ok=True)
    groups = batch_groups((item[0] for item in new_sources), max_bytes)
    archives = []
    next_batch = ledger.get("next_batch", 1)
    for group in groups:
        while (batch_dir / f"batch-{next_batch:04d}.zip").exists():
            next_batch += 1
        archive_path = batch_dir / f"batch-{next_batch:04d}.zip"
        temp_path = archive_path.with_suffix(".zip.tmp")
        with zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_STORED) as archive:
            for path in group:
                archive.write(path, path.relative_to(data_dir).as_posix())
        if temp_path.stat().st_size > max_bytes:
            temp_path.unlink()
            raise ValueError(
                f"Archive overhead exceeded the {max_bytes}-byte batch limit; "
                "use a slightly smaller --max-gb value."
            )
        temp_path.replace(archive_path)
        archives.append(archive_path)
        for path in group:
            relative = path.relative_to(data_dir).as_posix()
            ledger["packaged"][relative] = _file_digest(path)
        next_batch += 1

    ledger["next_batch"] = next_batch
    state_dir.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    return archives


def _page_text_and_bounds(page, fitz, languages: str, do_ocr: bool):
    extracted = page.get_text("dict", sort=True)
    text_blocks = []
    layout_blocks = []
    text_characters = 0
    for block in extracted["blocks"]:
        if block.get("type") != 0:
            continue
        lines = [
            "".join(span["text"] for span in line.get("spans", []))
            for line in block.get("lines", [])
        ]
        text = "\n".join(lines).strip()
        if text:
            text_blocks.append(fitz.Rect(block["bbox"]))
            sizes = [
                float(span["size"])
                for line in block.get("lines", [])
                for span in line.get("spans", [])
                if span.get("size")
            ]
            layout_blocks.append({
                "bbox": list(block["bbox"]),
                "text": text,
                "font_size": sum(sizes) / len(sizes) if sizes else None,
            })
            text_characters += len(text)
    embedded_text = page.get_text("text", sort=True)
    if text_characters >= 12 and not _needs_ocr_for_languages(embedded_text, languages):
        return (
            embedded_text,
            text_blocks,
            "embedded-text",
            layout_blocks,
        )
    if not do_ocr:
        return "", text_blocks, "not-ocr-processed", layout_blocks

    text_page = page.get_textpage_ocr(language=languages, dpi=300, full=True)
    ocr_dict = text_page.extractDICT()
    ocr_blocks = []
    layout_blocks = []
    for block in ocr_dict["blocks"]:
        if block.get("type") != 0:
            continue
        lines = [
            "".join(span["text"] for span in line.get("spans", []))
            for line in block.get("lines", [])
        ]
        text = "\n".join(lines).strip()
        if text:
            ocr_blocks.append(fitz.Rect(block["bbox"]))
            sizes = [
                float(span["size"])
                for line in block.get("lines", [])
                for span in line.get("spans", [])
                if span.get("size")
            ]
            layout_blocks.append({
                "bbox": list(block["bbox"]),
                "text": text,
                "font_size": sum(sizes) / len(sizes) if sizes else None,
            })
    return text_page.extractText(), ocr_blocks, "tesseract", layout_blocks


def _content_crop(page, fitz, text_bounds, padding: float):
    bounds = None
    for rect in text_bounds:
        bounds = fitz.Rect(rect) if bounds is None else bounds | rect

    page_bounds = page.rect
    for image in page.get_images(full=True):
        for rect in page.get_image_rects(image[0]):
            rect = fitz.Rect(rect)
            if rect.get_area() < page_bounds.get_area() * 0.85:
                bounds = rect if bounds is None else bounds | rect

    if bounds is None:
        return None
    bounds = (bounds + (-padding, -padding, padding, padding)) & page_bounds
    if bounds.is_empty or bounds.get_area() >= page_bounds.get_area() * 0.97:
        return None
    cropbox = page.cropbox
    if page.rotation:
        return None
    return fitz.Rect(
        bounds.x0 + cropbox.x0,
        bounds.y0 + cropbox.y0,
        bounds.x1 + cropbox.x0,
        bounds.y1 + cropbox.y0,
    )


def _write_json_atomic(path: Path, data: dict) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def _chapter_label(page: dict, min_size_ratio: float = 1.0) -> str | None:
    height = float(page.get("height") or 0)
    blocks = [
        block for block in page.get("blocks", [])
        if block.get("bbox") and block.get("text", "").strip()
    ]
    sizes = [
        float(block["font_size"])
        for block in blocks
        if block.get("font_size") and float(block["font_size"]) > 0
    ]
    if not height or not sizes:
        return None
    typical_size = statistics.median(sizes)
    candidates = []
    for block in sorted(blocks, key=lambda item: float(item["bbox"][1])):
        text = " ".join(block.get("text", "").split()).strip(" |")
        y_ratio = float(block["bbox"][1]) / height
        size = float(block.get("font_size") or 0)
        hebrew_letters = sum("\u05d0" <= character <= "\u05ea" for character in text)
        latin_letters = sum(character.isascii() and character.isalpha() for character in text)
        noise = re.sub(
            r"[\w\s\u0590-\u05ff׳״'\"־.,:;!?()\[\]–—-]",
            "",
            text,
            flags=re.UNICODE,
        )
        if (
            not 0.10 <= y_ratio <= 0.28
            or size < typical_size * min_size_ratio
            or hebrew_letters < 2
            or latin_letters > max(2, hebrew_letters * 0.15)
            or len(text) > 70
            or len(noise) > max(2, len(text) // 4)
            or "לקוטי שיחות" in text
        ):
            continue
        candidates.append((y_ratio, text))
    if not candidates:
        return None
    def normalize_spaced_letters(text: str) -> str:
        normalized = []
        single_letters = []

        def append_letter_group() -> None:
            if not single_letters:
                return
            joined = "".join(single_letters)
            portion = next(
                (
                    candidate for candidate in TORAH_PORTION_NAMES
                    if joined.startswith(candidate) and len(joined) - len(candidate) <= 1
                ),
                None,
            )
            if portion:
                normalized.append(portion)
                if len(joined) > len(portion):
                    normalized.append(joined[len(portion):])
            elif len(single_letters) >= 3:
                normalized.append(joined)
            else:
                normalized.extend(single_letters)
            single_letters.clear()

        for word in text.split():
            if len(word) == 1 and "\u05d0" <= word <= "\u05ea":
                single_letters.append(word)
                continue
            append_letter_group()
            normalized.append(word)
        append_letter_group()
        return " ".join(normalized)

    selected = [normalize_spaced_letters(candidates[0][1])]
    if (
        len(candidates) > 1
        and len(candidates[0][1]) <= 15
        and candidates[1][0] - candidates[0][0] <= 0.09
        and len(candidates[1][1]) <= 60
    ):
        selected.append(normalize_spaced_letters(candidates[1][1]))
    return " — ".join(selected)


def build_pdf_bookmarks(
    pages: list[dict],
    existing_toc: list[list],
    fallback_min_size_ratio: float = 1.0,
) -> list[list]:
    page_data = {int(page["page"]): page for page in pages if page.get("page")}
    valid_targets = {
        int(item[2])
        for item in existing_toc
        if len(item) >= 3 and 1 < int(item[2]) <= len(pages)
    }
    if valid_targets:
        toc = []
        for level, title, page_number, *extra in existing_toc:
            page_number = int(page_number)
            if not 1 <= page_number <= len(pages):
                continue
            normalized_title = str(title).strip()
            if page_number == 1 and normalized_title.casefold() == "start":
                continue
            if re.fullmatch(r"\d{1,3}", normalized_title):
                label = _chapter_label(page_data.get(page_number, {}))
                normalized_title = label or f"Section {normalized_title}"
            toc.append([int(level), normalized_title, page_number, *extra])
        return toc

    toc = []
    seen = set()
    for page in pages:
        page_number = int(page.get("page", 0))
        label = _chapter_label(page, fallback_min_size_ratio)
        if not label:
            continue
        key = label.casefold()
        if key in seen:
            continue
        seen.add(key)
        toc.append([1, label, page_number])
    return toc


def add_pdf_bookmarks(pdf_path: Path, pages_path: Path) -> int:
    try:
        import pymupdf as fitz
    except ImportError as error:
        raise RuntimeError("PDF bookmarks require PyMuPDF. Install the project dependencies.") from error

    data = json.loads(pages_path.read_text(encoding="utf-8"))
    if data.get("is_sample"):
        return 0
    pages = data.get("pages", [])
    fallback_min_size_ratio = 1.15 if "מפתח" in pdf_path.stem else 1.6
    temp = pdf_path.with_name(pdf_path.stem + ".bookmarks.tmp.pdf")
    if temp.exists():
        temp.unlink()
    with fitz.open(pdf_path) as document:
        existing_toc = document.get_toc()
        toc = build_pdf_bookmarks(pages, existing_toc, fallback_min_size_ratio)
        if not toc:
            return 0
        if toc == existing_toc:
            return len(toc)
        document.set_toc(toc)
        document.save(
            temp,
            garbage=4,
            deflate=True,
            deflate_images=True,
            deflate_fonts=True,
            clean=True,
        )
    temp.replace(pdf_path)
    return len(toc)


def process_pdf(
    source: Path,
    processed_dir: Path,
    review_dir: Path,
    margin_percent: float | None,
    languages: str,
    do_ocr: bool = True,
    crop_mode: str = "content",
    crop_padding_pt: float = 10.0,
    ocr_page_limit: int | None = None,
) -> tuple[Path, Path | None]:
    try:
        import pymupdf as fitz
    except ImportError as error:
        raise RuntimeError("PDF processing requires PyMuPDF. Install the project dependencies.") from error

    if crop_mode not in {"content", "percent", "none"}:
        raise ValueError("Crop mode must be 'content', 'percent', or 'none'.")
    if crop_mode == "percent" and (margin_percent is None or not 0 <= margin_percent < 25):
        raise ValueError("Margin percentage must be between 0 and 25.")
    if not 0 <= crop_padding_pt <= 72:
        raise ValueError("Crop padding must be between 0 and 72 points.")
    if ocr_page_limit is not None and ocr_page_limit < 1:
        raise ValueError("OCR page limit must be at least 1.")
    processed_dir.mkdir(parents=True, exist_ok=True)
    destination = processed_dir / source.name
    temp = destination.with_name(destination.stem + ".tmp.pdf")
    if temp.exists():
        temp.unlink()
    target_dir = review_dir / source.stem
    pages_path = target_dir / "pages.json"
    checkpoint_path = target_dir / "pages.partial.json"
    pages: list[dict] = []
    total_pages = 0
    try:
        with fitz.open(source) as document:
            total_pages = document.page_count
            checkpoint_settings = {
                "source_sha256": _file_digest(source),
                "languages": languages,
                "ocr_page_limit": ocr_page_limit,
            }
            if do_ocr and checkpoint_path.exists():
                checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
                if checkpoint.get("checkpoint_settings") == checkpoint_settings:
                    pages = checkpoint.get("pages", [])
                    print(
                        f"Resuming {source.name} at page "
                        f"{len(pages) + 1} of {total_pages}.",
                        flush=True,
                    )
                else:
                    checkpoint_path.unlink()
            page_results = {int(item["page"]): item for item in pages}
            new_checkpoint_pages = 0
            for index, page in enumerate(document, start=1):
                page_width, page_height = page.rect.width, page.rect.height
                should_ocr = do_ocr and (
                    ocr_page_limit is None or index <= ocr_page_limit
                )
                if should_ocr and index in page_results:
                    saved_page = page_results[index]
                    text = saved_page.get("text", "")
                    method = saved_page["method"]
                    layout_blocks = saved_page.get("blocks", [])
                    text_bounds = [
                        fitz.Rect(block["bbox"])
                        for block in layout_blocks
                        if block.get("bbox")
                    ]
                else:
                    text, text_bounds, method, layout_blocks = _page_text_and_bounds(
                        page, fitz, languages, should_ocr
                    )
                if crop_mode == "content":
                    cropbox = _content_crop(page, fitz, text_bounds, crop_padding_pt)
                    if cropbox is not None:
                        page.set_cropbox(cropbox)
                elif crop_mode == "percent":
                    box = page.cropbox
                    margin = (margin_percent or 0) / 100
                    inset_x, inset_y = box.width * margin, box.height * margin
                    page.set_cropbox(
                        fitz.Rect(
                            box.x0 + inset_x,
                            box.y0 + inset_y,
                            box.x1 - inset_x,
                            box.y1 - inset_y,
                        )
                    )
                if should_ocr:
                    if index not in page_results:
                        page_result = {
                            "page": index,
                            "text": text,
                            "method": method,
                            "width": page_width,
                            "height": page_height,
                            "blocks": layout_blocks,
                        }
                        pages.append(page_result)
                        page_results[index] = page_result
                        new_checkpoint_pages += 1
                    if new_checkpoint_pages >= 5 or index == min(
                        total_pages, ocr_page_limit or total_pages
                    ):
                        target_dir.mkdir(parents=True, exist_ok=True)
                        _write_json_atomic(
                            checkpoint_path,
                            {
                                "title": source.stem,
                                "total_pages": total_pages,
                                "checkpoint_settings": checkpoint_settings,
                                "pages": pages,
                            },
                        )
                        new_checkpoint_pages = 0
                    if index % 25 == 0 or index == total_pages:
                        print(
                            f"OCR {source.name}: page {index} of {total_pages}.",
                            flush=True,
                        )
            document.save(
                temp,
                garbage=4,
                deflate=True,
                deflate_images=True,
                deflate_fonts=True,
                clean=True,
            )
        temp.replace(destination)

        if not do_ocr:
            return destination, None

        target_dir.mkdir(parents=True, exist_ok=True)
        is_sample = len(pages) < total_pages
        _write_json_atomic(
            pages_path,
            {
                "title": source.stem,
                "total_pages": total_pages,
                "is_sample": is_sample,
                "pages": pages,
            },
        )
        if checkpoint_path.exists():
            checkpoint_path.unlink()
    except Exception as error:
        if do_ocr and pages:
            target_dir.mkdir(parents=True, exist_ok=True)
            _write_json_atomic(
                checkpoint_path,
                {
                    "title": source.stem,
                    "total_pages": total_pages,
                    "checkpoint_settings": checkpoint_settings,
                    "pages": pages,
                },
            )
            raise RuntimeError(
                f"PDF/OCR processing failed for {source.name}. Check that Tesseract and "
                f"language data ({languages}) are installed. Partial page results, "
                f"if any, are resumable from {checkpoint_path}."
            ) from error
        raise
    return destination, pages_path
