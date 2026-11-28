"""Deterministic PDF parser extracting page-indexed text, TOC bookmarks, and scan/garble diagnostics."""

from __future__ import annotations

from pathlib import Path

import pymupdf

from doc2lecture.schemas.stage1 import ParsedBook, ParsedPage, TocEntry


def slice_pdf_book(
    src_pdf: Path,
    dst_pdf: Path,
    start_pdf_page: int,
    end_pdf_page: int,
) -> int:
    """Extract a 1-based inclusive [start_pdf_page, end_pdf_page] slice into a standalone mini-PDF,
    preserving and rebasing matching TOC bookmarks."""
    if not src_pdf.exists():
        raise FileNotFoundError(f"Source PDF not found: {src_pdf}")
    src_doc = pymupdf.open(str(src_pdf))
    try:
        total = src_doc.page_count
        if start_pdf_page < 1 or end_pdf_page < start_pdf_page or end_pdf_page > total:
            raise ValueError(
                f"Invalid page slice [{start_pdf_page}, {end_pdf_page}] for PDF with {total} pages."
            )
        new_doc = pymupdf.open()
        try:
            new_doc.insert_pdf(src_doc, from_page=start_pdf_page - 1, to_page=end_pdf_page - 1)
            rebased_toc: list[list[int | str]] = []
            min_level: int | None = None
            raw_toc = src_doc.get_toc(simple=True)
            for level, title, pno in raw_toc:
                if start_pdf_page <= int(pno) <= end_pdf_page and str(title).strip():
                    lvl = int(level)
                    min_level = lvl if min_level is None else min(min_level, lvl)
                    rebased_toc.append([lvl, str(title).strip(), int(pno) - start_pdf_page + 1])
            if rebased_toc and min_level and min_level > 1:
                # PyMuPDF requires the first TOC item to start at level 1
                shift = min_level - 1
                rebased_toc = [[max(1, int(it[0]) - shift), it[1], it[2]] for it in rebased_toc]
            if rebased_toc:
                new_doc.set_toc(rebased_toc)
            dst_pdf.parent.mkdir(parents=True, exist_ok=True)
            new_doc.save(str(dst_pdf))
            return new_doc.page_count
        finally:
            new_doc.close()
    finally:
        src_doc.close()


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
