"""Deterministic PDF parser extracting page-indexed text, TOC bookmarks, and scan/garble diagnostics."""

from __future__ import annotations

from pathlib import Path

import pymupdf

from doc2lecture.schemas.stage1 import ParsedBook, ParsedPage, TocEntry


def parse_pdf_book(pdf_path: Path) -> ParsedBook:
    if not pdf_path.exists():
        raise FileNotFoundError(f"Source PDF not found: {pdf_path}")

    doc = pymupdf.open(str(pdf_path))
    try:
        total_pages = doc.page_count
        if total_pages <= 0:
            raise ValueError(f"PDF '{pdf_path.name}' contains 0 pages.")

        toc_entries: list[TocEntry] = []
        for item in doc.get_toc(simple=True):
            level, title, page_num = int(item[0]), str(item[1]).strip(), int(item[2])
            if 1 <= page_num <= total_pages and title:
                toc_entries.append(TocEntry(level=level, title=title, pdf_page=page_num))

        pages: list[ParsedPage] = []
        suspect_pages: list[int] = []

        for idx in range(total_pages):
            pdf_page_num = idx + 1
            page = doc.load_page(idx)
            raw_text = page.get_text("text") or ""
            cleaned = raw_text.strip()
            has_images = len(page.get_images(full=False)) > 0
            replacement_cnt = cleaned.count("\ufffd")
            is_suspect = (len(cleaned) < 15 and has_images) or (
                len(cleaned) > 0 and (replacement_cnt / max(len(cleaned), 1)) > 0.05
            )
            if is_suspect:
                suspect_pages.append(pdf_page_num)

            pages.append(
                ParsedPage(
                    pdf_page=pdf_page_num,
                    char_count=len(cleaned),
                    text=cleaned,
                    has_images=has_images,
                    is_suspect_scan_or_garbled=is_suspect,
                )
            )

        return ParsedBook(
            source_filename=pdf_path.name,
            total_pages=total_pages,
            toc=toc_entries,
            suspect_pages=suspect_pages,
            pages=pages,
        )
    finally:
        doc.close()


def format_pages_slice(
    parsed_book: ParsedBook,
    start_pdf_page: int,
    end_pdf_page: int,
    max_chars_per_page: int = 4500,
) -> str:
    """Format a 1-based inclusive slice of PDF pages with explicit page markers."""
    chunks: list[str] = []
    for p in parsed_book.pages:
        if start_pdf_page <= p.pdf_page <= end_pdf_page:
            body = p.text[:max_chars_per_page]
            chunks.append(f"=== [PDF Page {p.pdf_page}] ===\n{body}")
    return "\n\n".join(chunks)
