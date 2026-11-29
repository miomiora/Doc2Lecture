"""Deterministic multi-source document parser supporting single/multiple PDFs and plain text (.txt/.md)."""

from __future__ import annotations

import re
from pathlib import Path

import pymupdf

from doc2lecture.schemas.stage1 import ParsedBook, ParsedPage, SourceDocSummary, TocEntry

SUPPORTED_TEXT_EXTS = {".txt", ".md", ".markdown", ".rst", ".text"}
SUPPORTED_SOURCE_EXTS = {".pdf", *SUPPORTED_TEXT_EXTS}
_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")


def _read_text_with_fallback(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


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
                    source_file=pdf_path.name,
                    source_page_label=f"p.{pdf_page_num}",
                )
            )

        return ParsedBook(
            source_filename=pdf_path.name,
            total_pages=total_pages,
            toc=toc_entries,
            suspect_pages=suspect_pages,
            pages=pages,
            source_files=[
                SourceDocSummary(
                    filename=pdf_path.name,
                    doc_type="pdf",
                    start_page=1,
                    end_page=total_pages,
                    page_count=total_pages,
                )
            ],
        )
    finally:
        doc.close()


def _split_long_block(text: str, max_chars: int) -> list[str]:
    """Split a long plain-text block into balanced logical pages on paragraph/line boundaries."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    paras = [p.strip() for p in re.split(r"\r?\n\s*\r?\n+", cleaned) if p.strip()]
    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0

    for para in paras:
        if len(para) > max_chars:
            if buf:
                chunks.append("\n\n".join(buf))
                buf, buf_len = [], 0
            # Fallback line/char split for giant unbroken paragraph
            cursor = 0
            while cursor < len(para):
                chunks.append(para[cursor : cursor + max_chars].strip())
                cursor += max_chars
            continue

        if buf and buf_len + len(para) + 2 > max_chars:
            chunks.append("\n\n".join(buf))
            buf, buf_len = [], 0
        buf.append(para)
        buf_len += len(para) + 2

    if buf:
        chunks.append("\n\n".join(buf))
    return [c for c in chunks if c]


def parse_text_document(text_path: Path, max_chars_per_page: int = 2400) -> ParsedBook:
    """Parse a plain-text or Markdown document into logical pages with heading-derived TOC entries."""
    if not text_path.exists():
        raise FileNotFoundError(f"Source text file not found: {text_path}")

    raw_text = _read_text_with_fallback(text_path).strip()
    if not raw_text:
        raise ValueError(f"Text file '{text_path.name}' is empty.")

    lines = raw_text.splitlines()
    sections: list[tuple[int, str, list[str]]] = []  # (level, title, body_lines)
    cur_level = 0
    cur_title = ""
    cur_lines: list[str] = []

    for ln in lines:
        m = _MD_HEADING_RE.match(ln.strip())
        if m:
            if cur_lines or cur_title:
                sections.append((cur_level, cur_title, cur_lines))
            cur_level = len(m.group(1))
            cur_title = m.group(2).strip()
            cur_lines = [ln]
        else:
            cur_lines.append(ln)
    if cur_lines or cur_title:
        sections.append((cur_level, cur_title, cur_lines))

    pages: list[ParsedPage] = []
    toc: list[TocEntry] = []
    page_no = 1

    for lvl, title, body_lines in sections:
        body = "\n".join(body_lines).strip()
        if not body:
            continue
        sub_chunks = _split_long_block(body, max_chars=max_chars_per_page)
        if not sub_chunks:
            continue
        if title and lvl > 0:
            toc.append(TocEntry(level=lvl, title=title, pdf_page=page_no))
        for part_idx, chunk in enumerate(sub_chunks, start=1):
            label = f"{title} ({part_idx})" if (title and len(sub_chunks) > 1) else (title or f"part {page_no}")
            pages.append(
                ParsedPage(
                    pdf_page=page_no,
                    char_count=len(chunk),
                    text=chunk,
                    has_images=False,
                    is_suspect_scan_or_garbled=False,
                    source_file=text_path.name,
                    source_page_label=label,
                )
            )
            page_no += 1

    total = len(pages)
    return ParsedBook(
        source_filename=text_path.name,
        total_pages=total,
        toc=toc,
        suspect_pages=[],
        pages=pages,
        source_files=[
            SourceDocSummary(
                filename=text_path.name,
                doc_type="text",
                start_page=1,
                end_page=total,
                page_count=total,
            )
        ],
    )


def parse_source_documents(
    source_paths: list[Path],
    max_chars_per_text_page: int = 2400,
) -> ParsedBook:
    """Parse one or more PDF / plain-text documents into a single unified virtual ParsedBook."""
    if not source_paths:
        raise ValueError("At least one source document (PDF or plain text) is required.")

    parsed_list: list[ParsedBook] = []
    for p in source_paths:
        ext = p.suffix.lower()
        if ext == ".pdf":
            parsed_list.append(parse_pdf_book(p))
        elif ext in SUPPORTED_TEXT_EXTS:
            parsed_list.append(parse_text_document(p, max_chars_per_page=max_chars_per_text_page))
        else:
            raise ValueError(
                f"Unsupported source format '{p.name}'. Supported formats: PDF (.pdf) and plain text ({', '.join(sorted(SUPPORTED_TEXT_EXTS))})."
            )

    if len(parsed_list) == 1:
        return parsed_list[0]

    merged_pages: list[ParsedPage] = []
    merged_toc: list[TocEntry] = []
    merged_suspects: list[int] = []
    merged_summaries: list[SourceDocSummary] = []
    offset = 0

    for doc_book, src_path in zip(parsed_list, source_paths, strict=True):
        start_p = offset + 1
        end_p = offset + doc_book.total_pages
        merged_toc.append(TocEntry(level=1, title=src_path.stem, pdf_page=start_p))
        for t in doc_book.toc:
            merged_toc.append(
                TocEntry(
                    level=min(4, t.level + 1),
                    title=t.title,
                    pdf_page=t.pdf_page + offset,
                )
            )
        for sp in doc_book.suspect_pages:
            merged_suspects.append(sp + offset)
        for pg in doc_book.pages:
            merged_pages.append(
                pg.model_copy(
                    update={
                        "pdf_page": pg.pdf_page + offset,
                        "source_file": pg.source_file or src_path.name,
                    }
                )
            )
        doc_type = "pdf" if src_path.suffix.lower() == ".pdf" else "text"
        merged_summaries.append(
            SourceDocSummary(
                filename=src_path.name,
                doc_type=doc_type,  # type: ignore[arg-type]
                start_page=start_p,
                end_page=end_p,
                page_count=doc_book.total_pages,
            )
        )
        offset = end_p

    combined_name = " + ".join(p.name for p in source_paths)
    return ParsedBook(
        source_filename=combined_name,
        total_pages=len(merged_pages),
        toc=merged_toc,
        suspect_pages=merged_suspects,
        pages=merged_pages,
        source_files=merged_summaries,
    )


def format_pages_slice(
    parsed_book: ParsedBook,
    start_pdf_page: int,
    end_pdf_page: int,
    max_chars_per_page: int = 4500,
) -> str:
    """Format a 1-based inclusive slice of logical pages with explicit page & source markers."""
    multi = len(parsed_book.source_files) > 1
    chunks: list[str] = []
    for p in parsed_book.pages:
        if start_pdf_page <= p.pdf_page <= end_pdf_page:
            body = p.text[:max_chars_per_page]
            tag = f"PDF Page {p.pdf_page} | {p.source_file}" if (multi and p.source_file) else f"PDF Page {p.pdf_page}"
            chunks.append(f"=== [{tag}] ===\n{body}")
    return "\n\n".join(chunks)
