# Mareches

Local tools for preparing PDFs from a publicly shared Google Drive folder,
reviewing OCR, exporting EPUBs, and packaging results into downloadable batches.

Generated files live under `data/`, which is intentionally excluded from Git so
large scans and exports are not accidentally committed.

## Setup

Requirements:

- Python 3.11 or newer.
- Python packages installed by the project: Flask, gdown, and PyMuPDF.
- Tesseract OCR with the `eng`, `heb`, and `yid` language models.
- Hunspell with the Hebrew `he_IL` dictionary.
- Yiddish Hunspell data is bundled with this project; you do not need to
  install a separate Yiddish spell-check package.
- Internet access is needed to download the public Google Drive PDFs.

```sh
python -m venv .venv
# Linux/macOS:
. .venv/bin/activate
# Windows PowerShell:
# .venv\Scripts\Activate.ps1
python -m pip install -e .
```

OCR needs the Tesseract executable plus its Hebrew (`heb`), Yiddish (`yid`), and
English (`eng`) language data installed on your computer. The Python PDF library
does not install these system packages. On Debian/Ubuntu:

```sh
sudo apt-get update
sudo apt-get install tesseract-ocr tesseract-ocr-eng tesseract-ocr-heb tesseract-ocr-yid
sudo apt-get install hunspell hunspell-he
tesseract --list-langs
```

On Windows, WSL with Ubuntu is the recommended way to install the Linux OCR
dependencies above. `python run.py --status` checks the saved progress without
starting OCR; `python run.py` downloads/resumes the selected Hebrew folder and
continues processing with up to four workers. Use `--workers 1` on a low-memory
computer.

To continue the Codespaces job on another computer without repeating finished
OCR, copy the entire `data/hebrew-pilot/` directory, including `incoming/`,
`state/`, `review/`, `processed/`, and `exports/`. This folder is gitignored and
does not travel with a Git clone. If you do not copy it, `run.py` starts a fresh
download from Drive. After copying, run `python run.py --status`, then
`python run.py`.

The Yiddish spell-check dictionary is bundled locally from
[alephreish/hunspell-yi](https://github.com/alephreish/hunspell-yi), pinned to
revision `9f537e5a46caf571c91d86e8a3cf5d0f4ac77192`. It is based on Yiddish
corpora credited by that project and distributed under GPL-3.0; its license is
included beside the dictionary files.

## Workflow

1. Download the first 10 PDFs from the publicly accessible Drive folder:

   ```sh
   mareches download --url "https://drive.google.com/drive/folders/1ogqJN44aeDy2UvGZXcZ2PXEajyarILgo?usp=drive_link"
   ```

   The command lists the folder, downloads only the first 10 PDFs to
   `data/incoming`, and leaves the rest untouched. Google Drive must allow access
   to anyone with the link.

2. Tightly crop/optimize and OCR just those 10, then review the results:

   ```sh
   mareches process --crop content --crop-padding-pt 10 --languages heb+yid+eng
   mareches review
   ```

   PDF processing runs in separate worker processes (safe for PyMuPDF) and
   defaults to up to five workers, limited by available CPUs. Set `--workers N`
   to tune concurrency; OCR is CPU-intensive, so more workers than CPU cores
   may slow processing down.

   OCR page results are checkpointed every five pages. If processing is
   interrupted, rerunning the same command resumes the current PDF from its
   checkpoint; a source PDF or OCR-language change invalidates that checkpoint.

   Originals remain in `data/incoming`; processed PDFs go to `data/processed`.
   The content crop follows detected text regions (including separate columns,
   headers, and footnotes) and leaves the requested padding. Existing selectable
   PDF text is reused only when it matches the requested script; for example,
   Latin transliteration is not accepted as Hebrew and triggers local Tesseract
   OCR. OCR page text, layout blocks, and JSON are written under `data/review`,
   with the extraction method recorded per page. Review samples for diagrams
   or edge content before using the results broadly. To use a fixed percent crop instead, use
   `--crop percent --margin-percent 3`; use `--crop none` to preserve the page.
   Each book also gets a plain `exports/BOOK.txt` and a tagged
   `exports/BOOK.tagged.txt`. The tagged version preserves page/block tags and
   marks likely footnotes inline only when the numeric reference matches
   uniquely; ambiguous notes remain under a `<footnotes placement="page-bottom">`
   tag. A local `exports/BOOK.spellcheck.txt` checks Hebrew against `he_IL` and
   Yiddish against the bundled Yiddish dictionary. A token accepted by either
   dictionary is treated as a word; words neither accepts are listed with
   suggestions. Dictionary misses can be valid names, abbreviations, or rare
   forms; review them instead of blindly accepting suggestions. The report also
   has a context-review section. It looks for rare words that differ by a
   common OCR-confusable letter from a dictionary word whose neighboring
   bigram repeats in the same OCR document. Those are review-only suggestions,
   never automatic corrections; this local heuristic is not a grammar or
   meaning proofreader. Known corrections are in the package's
   `hebrew_ocr_corrections.json`; add project-specific substitutions to
   `data/dictionaries/corrections.json`. Confirmed corrections are applied to
   page text and layout blocks before text exports are written.

   Finished PDFs get a bookmark outline. Existing numeric section bookmarks are
   renamed using OCR headings near their start pages. PDFs without a usable
   outline get conservative heading-based bookmarks instead. OCR headings can
   be imperfect, so check the PDF outline in the review step; partial OCR
   samples are not used to replace a full PDF's outline. The
   `data/exports/space-savings.txt` report compares each processed PDF with its
   original and gives total bytes and percentage saved (negative values mean a
   PDF grew).

3. Open `http://127.0.0.1:8765`, inspect/edit the pilot text, and save. Add local
   one-word-per-line dictionaries as UTF-8 `.txt` files under
   `data/dictionaries/`. Unknown words are only *not found in those files*;
   they are not automatically treated as misspellings or rewritten.

4. To change processing settings and redo the pilot before approving the rest:

   ```sh
   mareches process --crop content --crop-padding-pt 10 --languages heb+yid+eng --reprocess-pilot
   ```

   After you have checked the pilot, explicitly approve downloading and
   processing the rest:

   ```sh
   mareches download --url "https://drive.google.com/drive/folders/1ogqJN44aeDy2UvGZXcZ2PXEajyarILgo?usp=drive_link" --approve-rest
   mareches process --crop content --crop-padding-pt 10 --languages heb+yid+eng --approve-rest
   ```

5. Export a reviewed book as EPUB and prepare batches:

   ```sh
   mareches export-epub BOOK_FILENAME_STEM --title "Book title"
   mareches package
   ```

   EPUB and text exports are placed in `data/exports`; batch ZIPs are in
   `data/batches`. Each archive is capped at 10,000,000,000 bytes. Packaging is
   resumable: new or changed files are placed in later batches and unchanged
   files are not repeated. The ZIPs can be copied or downloaded from that local
   folder. The batches contain processed PDFs, review data, and available text
   and EPUB exports.

Use `mareches --help` and `mareches <command> --help` for options. No PDF text is
sent to a remote OCR service.

## Example cases

**Case 1: Check ten Drive PDFs before processing the collection**

```sh
mareches download --url "https://drive.google.com/drive/folders/1ogqJN44aeDy2UvGZXcZ2PXEajyarILgo?usp=drive_link"
mareches process --crop content --crop-padding-pt 10 --languages heb+yid+eng
mareches review
# Review/correct the pilot in the browser. Only after approving:
mareches download --url "https://drive.google.com/drive/folders/1ogqJN44aeDy2UvGZXcZ2PXEajyarILgo?usp=drive_link" --approve-rest
mareches process --crop content --crop-padding-pt 10 --languages heb+yid+eng --approve-rest
mareches export-epub BOOK_FILENAME_STEM --title "Book title"
mareches package
```

The first two commands stop at the pilot. The later commands require the
explicit `--approve-rest` flag, and the resulting archives are under
`data/batches`.

**Case 2: PDFs already on disk, but OCR is not set up yet**

Put PDFs in `data/incoming`, then prepare compact, margin-cropped PDFs without
calling Tesseract:

```sh
mareches process --no-ocr --crop content --crop-padding-pt 10
mareches package --max-gb 2
```

This processes only the first ten local PDFs. After reviewing them, approve the
rest with `mareches process --no-ocr --crop content --crop-padding-pt 10 --approve-rest`.

**Case 3: Hebrew subfolder pilot from the parent Drive folder**

Download three volumes from the Hebrew *Likkutei Sichos — Geulah and Mashiach*
subfolder, without retrieving the English subfolder or the remaining Hebrew PDFs:

```sh
mareches download \
  --url "https://drive.google.com/drive/folders/1P_HX-GSgRfMarH97Jcn7v3MdmKmUZRsF?usp=drive_link" \
  --include-path "לקוטי שיחות - גאולה ומשיח/" \
  --pilot-size 3 \
  --data data/hebrew-pilot \
  --output data/hebrew-pilot/incoming

mareches process \
  --input data/hebrew-pilot/incoming \
  --data data/hebrew-pilot \
  --sample-size 3 \
  --ocr-page-limit 20 \
  --languages heb+yid+eng
```

This OCRs the first 20 pages per book and still crops/prepares every page of
each PDF. The TXT exports are marked as partial samples. After reviewing them,
rerun with `--reprocess-pilot` and without `--ocr-page-limit` to OCR the full
three books; the rest of the Drive folder stays untouched.

The local review UI uses the same data root:

```sh
mareches review --data data/hebrew-pilot
```

## Tests

```sh
python -m unittest discover -s tests
```
