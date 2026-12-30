from __future__ import annotations

import json
from html import escape
from pathlib import Path

from flask import Flask, abort, redirect, render_template_string, request, url_for

from mareches.core import (
    contextual_ocr_suggestions,
    hebrew_script_words,
    load_dictionary_words,
    spellcheck_hebrew_yiddish,
    unknown_words,
    write_tagged_text,
    write_text_export,
)


PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>OCR review - {{ book }}</title>
  <style>
    body { font: 16px system-ui, sans-serif; max-width: 1000px; margin: 2rem auto; padding: 0 1rem; }
    textarea { box-sizing: border-box; width: 100%; min-height: 12rem; font: 1.1rem/1.7 sans-serif; }
    .page { border-top: 1px solid #ccc; padding-top: 1rem; }
    .unknown { color: #8a2c00; }
    button { padding: .6rem 1rem; }
  </style>
</head>
<body>
  <h1>{{ book }}</h1>
  <p>Hebrew words absent from the local Hunspell dictionary are flagged with suggestions.
     Names, abbreviations, and valid rare words may also be flagged.</p>
  <form method="post">
    {% for page in pages %}
      <section class="page">
        <h2>Page {{ page.number }}</h2>
        <p><small>Text source: {{ page.method }}</small></p>
        {% if page.spelling %}
          <p class="unknown">Check:
            {% for item in page.spelling %}
              <span dir="auto">{{ item.word }}</span>{% if item.suggestions %}
                (suggestions: {{ item.suggestions | join(", ") }}){% endif %}{% if not loop.last %}; {% endif %}
            {% endfor %}
          </p>
        {% endif %}
        {% if page.context %}
          <p class="unknown">Context check (review only):
            {% for item in page.context %}
              <span dir="auto">{{ item.word }}</span> in
              <span dir="auto">{{ item.context }}</span> may be
              <span dir="auto">{{ item.suggestion }}</span>
              (neighboring phrase repeated {{ item.evidence }} times){% if not loop.last %}; {% endif %}
            {% endfor %}
          </p>
        {% endif %}
        <textarea name="page_text" dir="auto" aria-label="Text for page {{ page.number }}">{{ page.text }}</textarea>
      </section>
    {% endfor %}
    <p><button type="submit">Save edits</button></p>
  </form>
</body>
</html>"""


def create_app(data_dir: Path) -> Flask:
    app = Flask(__name__)
    data_dir = data_dir.resolve()
    review_root = (data_dir / "review").resolve()
    export_root = data_dir / "exports"
    dictionary = load_dictionary_words(data_dir / "dictionaries")

    def get_review_dir(book: str) -> Path:
        candidate = (review_root / book).resolve()
        if not candidate.is_relative_to(review_root) or not (candidate / "pages.json").is_file():
            abort(404)
        return candidate

    @app.get("/")
    def index():
        books = sorted(
            path.parent.relative_to(review_root).as_posix()
            for path in review_root.rglob("pages.json")
        ) if review_root.exists() else []
        return "<h1>OCR review</h1><ul>" + "".join(
            f'<li><a href="{escape(url_for("book", book=book), quote=True)}">{escape(book)}</a></li>'
            for book in books
        ) + "</ul>"

    @app.route("/book/<path:book>", methods=["GET", "POST"])
    def book(book: str):
        review_dir = get_review_dir(book)
        pages_path = review_dir / "pages.json"
        data = json.loads(pages_path.read_text(encoding="utf-8"))
        if request.method == "POST":
            texts = request.form.getlist("page_text")
            if len(texts) != len(data["pages"]):
                abort(400, "Submitted page count does not match the document.")
            for page, text in zip(data["pages"], texts):
                page["text"] = text
                page["reviewed"] = True
            pages_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            book_id = review_dir.relative_to(review_root).as_posix()
            write_text_export(review_dir, export_root, book_id)
            write_tagged_text(pages_path, export_root, book_id)
            return redirect(url_for("book", book=book))

        all_hebrew_misspellings = spellcheck_hebrew_yiddish(
            "\n".join(page["text"] for page in data["pages"])
        )
        context_by_page: dict[int, list[dict]] = {}
        for finding in contextual_ocr_suggestions(data["pages"]):
            context_by_page.setdefault(int(finding["page"]), []).append(finding)
        pages = []
        for page in data["pages"]:
            hebrew_words = set(hebrew_script_words(page["text"]))
            spelling = [
                {"word": word, "suggestions": suggestions}
                for word, suggestions in all_hebrew_misspellings.items()
                if word in hebrew_words and word.casefold() not in dictionary
            ]
            if not hebrew_words:
                spelling = [
                    {"word": word, "suggestions": []}
                    for word in unknown_words(page["text"], dictionary)
                ]
            pages.append({
                "number": page["page"],
                "text": page["text"],
                "method": page.get("method", "unknown"),
                "spelling": spelling,
                "context": context_by_page.get(int(page["page"]), []),
            })
        return render_template_string(PAGE, book=data.get("title", book), pages=pages)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return app
