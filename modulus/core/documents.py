# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The text of a document, for agents to read: a PDF, a Word file (.docx), or any text file.

PDFs are read with pypdf when it's installed, and otherwise, on macOS, with the system's own PDF
reader (PDFKit, through osascript), so they work without installing anything there. A PDF of
scanned pages has no text to read; that's an error rather than an empty answer.
"""
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import List, Union

# PDFKit through JavaScript for Automation: each page's text, as a JSON list
PDFKIT_SCRIPT = """
ObjC.import('PDFKit');
function run(argv) {
  var doc = $.PDFDocument.alloc.initWithURL($.NSURL.fileURLWithPath(argv[0]));
  if (!doc || doc.isNil()) throw new Error('not a PDF this Mac can open');
  var pages = [];
  for (var i = 0; i < doc.pageCount; i++) {
    var text = doc.pageAtIndex(i).string;
    pages.push(text && !text.isNil() ? text.js : '');
  }
  return JSON.stringify(pages);
}
"""


class DocumentError(ValueError):
    """The file can't be read as text: it's missing, binary, a scanned PDF, ..."""


def read_pages(path: Union[str, Path]) -> List[str]:
    """A document's text, one entry per page for a PDF, or a single entry for anything else."""
    path = Path(path).expanduser()
    if not path.is_file():
        raise DocumentError(f"There's no file {path}")
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        pages = _pdf_pages(path)
        if not any(p.strip() for p in pages):
            raise DocumentError(f"{path.name} has no text to read: its pages are probably scanned images")
        return pages
    if suffix == ".docx":
        return [_docx_text(path)]
    data = path.read_bytes()
    if b"\0" in data[:4096]:
        raise DocumentError(f"{path.name} isn't a text file, a PDF or a Word file, so it can't be read as text")
    return [data.decode("utf-8", errors="replace")]


def read_document(path: Union[str, Path]) -> str:
    """A document's text. A PDF's pages are marked ("[Page 3]"), so answers can say where things are."""
    pages = read_pages(path)
    if len(pages) == 1 and Path(path).suffix.lower() != ".pdf":
        return pages[0]
    return "\n\n".join(f"[Page {i}]\n{text.strip()}" for i, text in enumerate(pages, 1))


def _pdf_pages(path: Path) -> List[str]:
    try:
        from pypdf import PdfReader
    except ImportError:
        PdfReader = None
    if PdfReader is not None:
        try:
            return [page.extract_text() or "" for page in PdfReader(str(path)).pages]
        except Exception as e:
            raise DocumentError(f"{path.name} can't be read as a PDF: {e}") from None
    if sys.platform == "darwin":
        result = subprocess.run(["osascript", "-l", "JavaScript", "-e", PDFKIT_SCRIPT, str(path)],
                                capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            raise DocumentError(f"{path.name} can't be read as a PDF: {result.stderr.strip() or 'osascript failed'}")
        return json.loads(result.stdout)
    raise DocumentError("Reading PDFs needs pypdf: pip install pypdf")


def _docx_text(path: Path) -> str:
    """A Word file's paragraphs (its text runs, without formatting)."""
    try:
        with zipfile.ZipFile(path) as archive:
            xml = archive.read("word/document.xml").decode("utf-8", errors="replace")
    except (zipfile.BadZipFile, KeyError) as e:
        raise DocumentError(f"{path.name} can't be read as a Word file: {e}") from None
    paragraphs = []
    for paragraph in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S):
        runs = re.findall(r"<w:t(?: [^>]*)?>(.*?)</w:t>", paragraph, re.S)
        paragraphs.append("".join(runs))
    text = "\n".join(paragraphs)
    for entity, char in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'"), ("&amp;", "&")):
        text = text.replace(entity, char)
    return text.strip()
