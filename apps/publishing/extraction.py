"""Text from a file ClamAV passed: in the resource-limited file worker, and in the AI worker on the copy it pulled.
No network; a PDF of pictures is read by OCR on this server (ocr_text)."""

import contextlib
import functools
import io
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import warnings
from pathlib import Path
import zipfile
from html.parser import HTMLParser
from defusedxml import ElementTree
from core.validation import check_container
from core.errors import DomainError

WORKBOOK_CELL_LIMIT = 300_000
_NO_CAPTURE = object()
_FIRST_SHEET = object()
FIRST_SHEET = _FIRST_SHEET
# What both AI checks of a publication read (dgx/worker.py); a longer text goes to a person. One budget: the check that
# compares the summary with the report read 60,000 characters while review started above 160,000.
AI_TEXT_LIMIT = 60_000
# The PDF parser logs what it finds wrong in a file with the words it found ("AcroForm is not a dictionary: ..."), and
# those logs reached the worker's in plain text. They go nowhere.
logging.getLogger("pypdf").addHandler(logging.NullHandler())
logging.getLogger("pypdf").propagate = False
# Parts of an Office file that carry layout, not words, by the content type the package declares for them: Office reads
# a part by its type whatever its name, so a header named settings.xml or header1.XML is read like any other.
# Every other part is read: headers, footers, comments, notes, text boxes, chart labels and file properties reach the
# client with the download, so the checks must see them too.
OFFICE_LAYOUT_TYPES = re.compile(
    r"\.(styles|stylesWithEffects|settings|webSettings|fontTable|numbering|calcChain|theme|"
    r"themeOverride)\+xml$",
    re.I,
)
# A part Office reads as XML, by its declared type: a header stored as word/header1.dat is still a header.
OFFICE_XML_TYPES = re.compile(r"(\+xml|/xml|\.vmlDrawing)$", re.I)
# Parts Office keeps as bytes: pictures (shown, not read: no OCR), fonts, a page setup's printer settings (never shown)
# and a signature's empty mark. Any other part that is not XML is opened another way, an embedded workbook or object
# whatever its name, and Office opens a package or an object through these relationships by the type the target
# declares.
KEPT_AS_BYTES = re.compile(
    r"(image/|application/(vnd\.openxmlformats-officedocument\.(obfuscatedFont|"
    r"(spreadsheetml|wordprocessingml)\.printerSettings)|"
    r"vnd\.openxmlformats-package\.digital-signature-origin)$)",
    re.I,
)
EMBEDDING_RELATIONSHIPS = {"package", "oleobject"}
WORKSHEET = "spreadsheetml.worksheet+xml"
SHARED_STRINGS = "spreadsheetml.sharedStrings+xml"
# The extracted text a check reads at most; the workbook reader counts as it goes.
EXTRACTED_TEXT_LIMIT = 1_000_000
# Attribute values Word and Excel show to the reader: hyperlink screen tips, the alternative text and names of
# pictures, shapes, sheets and tables, a cell's input message and error alert, the choices of a content control,
# WordArt, a slicer's heading, field instructions (a link's \o tip), the authors of comments and changes.
OFFICE_SHOWN_ATTRIBUTES = {
    "tooltip",
    "descr",
    "title",
    "alt",
    "name",
    "displayName",
    "prompt",
    "promptTitle",
    "error",
    "errorTitle",
    "displayText",
    "string",
    "caption",
    "instr",
    "author",
}
# Word keeps formatting in `val` too, so `val` counts only on the elements that show it (content-control titles,
# form-field choices and help, a table's alternative text, scenario values, form-control items); a pivot table keeps
# its source rows in `v`, and Excel shows them on a double-click.
OFFICE_SHOWN_VALUES = {
    "val": {
        "alias",
        "listEntry",
        "statusText",
        "helpText",
        "default",
        "tblCaption",
        "tblDescription",
        "inputCells",
        "item",
    },
    "v": {"s"},
}
# What a sheet's XML shows besides its cells: print headers and footers, and the choices of a drop-down list.
SHEET_TEXT = {
    "oddHeader",
    "oddFooter",
    "evenHeader",
    "evenFooter",
    "firstHeader",
    "firstFooter",
    "formula1",
    "formula2",
}
# Attribute values a browser shows as text (tooltips, alternative text, form values): checked like body text.
VISIBLE_ATTRIBUTES = {
    "alt",
    "title",
    "placeholder",
    "value",
    "label",
    "aria-label",
    "aria-description",
    "summary",
}
# What a PDF reader shows besides the page text: comments, form field names, values, tooltips and choices.
PDF_ANNOTATION_KEYS = ("/Contents", "/T", "/TU", "/TM", "/V", "/DV", "/RC", "/Subj", "/Opt")
# Annotations that carry a file or media: a person, as with an Office embedding.
PDF_EMBEDDING_ANNOTATIONS = {"/FileAttachment", "/RichMedia", "/Movie", "/Sound", "/Screen", "/3D"}
# Actions that only move within the file or open a web address.
PDF_PLAIN_ACTIONS = {"/GoTo", "/URI", "/Named"}


def quietly(parse):
    """The workbook reader warns with words from the file (a custom property's name), and Django sends warnings to
    the log: nothing a parse warns leaves it. One thread parses per process."""

    @functools.wraps(parse)
    def run(*args, **kwargs):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return parse(*args, **kwargs)

    return run


class TextOnly(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.ignored = 0

    def handle_starttag(self, tag, attrs):
        self.parts.extend(v for k, v in attrs if k in VISIBLE_ATTRIBUTES and v)
        if tag in {"script", "style"}:
            self.ignored += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.ignored = max(0, self.ignored - 1)

    def handle_data(self, data):
        if not self.ignored:
            self.parts.append(data)


def shown_attributes(element):
    """The values of `element`'s attributes that Word or Excel shows to the reader."""
    tag = element.tag.rsplit("}", 1)[-1]
    for key, value in element.attrib.items():
        key = key.rsplit("}", 1)[-1]
        if value.strip() and (key in OFFICE_SHOWN_ATTRIBUTES or tag in OFFICE_SHOWN_VALUES.get(key, ())):
            yield value


def part_types(z):
    """{part name: the content type the package declares for it}. Office finds a part through relationships and reads
    it by this type, whatever its name."""
    defaults, overrides = {}, {}
    for entry in ElementTree.fromstring(z.read("[Content_Types].xml")):
        tag = entry.tag.rsplit("}", 1)[-1]
        if tag == "Default":
            defaults[entry.get("Extension", "").lower()] = entry.get("ContentType", "")
        elif tag == "Override":
            overrides[entry.get("PartName", "").lstrip("/").lower()] = entry.get("ContentType", "")
    return {
        name: overrides.get(name.lower(), defaults.get(name.rsplit(".", 1)[-1].lower(), ""))
        for name in z.namelist()
        if name != "[Content_Types].xml"
    }


def _office_text(z, types, read_elsewhere=()):
    """Words in every part of an open Office ZIP except layout parts and types in `read_elsewhere`."""
    parts = []
    for name, kind in types.items():
        lower = name.lower()
        # Pictures and fonts are not read; every part Office reads as XML is, by its declared
        # type or its name (legacy drawings, .vml, hold the captions of Excel's buttons and labels). One that does
        # not parse fails the check: a person looks. Any other part goes by its declared type, not its name: an
        # embedded object declares one Office opens another way, Excel's printerSettings1.bin one it keeps.
        if not (OFFICE_XML_TYPES.search(kind) or lower.endswith((".xml", ".vml", ".rels"))):
            if not KEPT_AS_BYTES.match(kind):
                raise DomainError("embedded_object_requires_manual_review")
            continue
        root = ElementTree.fromstring(z.read(name))
        if lower.endswith(".rels"):
            # Word imports another part (HTML, RTF, text, a document) where an altChunk stands, and these checks
            # read only XML: a person looks at it, or the office sends a flattened copy. The type is read
            # as Word reads it, character references and all. So is an embedded package or
            # object, under any name.
            kinds = [(r.get("Type") or "").lower() for r in root]
            if any("afchunk" in t or t.rsplit("/", 1)[-1] in EMBEDDING_RELATIONSHIPS for t in kinds):
                raise DomainError("embedded_object_requires_manual_review")
            # A link's address shows when the reader points at it, as in a PDF, and a linked picture,
            # template or workbook names where it lives.
            parts.extend(
                r.get("Target") for r in root if r.get("TargetMode") == "External" and r.get("Target")
            )
            if kind.endswith("relationships+xml"):
                continue  # anything else named .rels is read as what it declares to be, below
        if OFFICE_LAYOUT_TYPES.search(kind) or kind.endswith(read_elsewhere):
            continue
        if any(e.tag.rsplit("}", 1)[-1] == "altChunk" for e in root.iter()):
            raise DomainError("embedded_object_requires_manual_review")
        text = " ".join(
            [
                *(t for t in root.itertext() if t.strip()),
                *(v for e in root.iter() for v in shown_attributes(e)),
            ]
        )
        if text:
            parts.append(text)
        if sum(map(len, parts)) > EXTRACTED_TEXT_LIMIT:
            raise DomainError("missing_or_oversized_extracted_text")
    return "\n".join(parts)


def office_text(raw, read_elsewhere=()):
    """Words in every part of an Office package except layout parts and those of a type in `read_elsewhere`: the text,
    the attributes the reader sees, and the addresses of links. An embedded file (another workbook, document or
    object) cannot be read here and goes to a person."""
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        return _office_text(z, part_types(z), read_elsewhere)


def _sheet_text(z, types):
    """What each sheet's XML shows besides its cells, on an open ZIP and pre-parsed content types."""
    for name, kind in types.items():
        if kind.endswith((WORKSHEET, SHARED_STRINGS)):
            for _event, element in ElementTree.iterparse(z.open(name)):
                tag = element.tag.rsplit("}", 1)[-1]
                # A phonetic guide shows above its cell, and the cell reader drops it: a person looks.
                if tag == "rPh":
                    raise DomainError("workbook_requires_manual_review")
                if kind.endswith(WORKSHEET):
                    if tag in SHEET_TEXT:
                        text = "".join(element.itertext())  # a list's choices may sit in a nested <xm:f>
                        if text.strip():
                            yield text
                    yield from shown_attributes(element)
                if tag in {"row", "si"}:
                    element.clear()


def sheet_text(raw):
    """What each sheet's XML shows besides its cells, which are read with their values: SHEET_TEXT and the attributes
    the reader sees (a link's tip, a cell's input message and error alert)."""
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        yield from _sheet_text(z, part_types(z))


def _attribute_text(z, types, kind, tag, attribute):
    return [
        v
        for name, declared in types.items()
        if declared.endswith(kind)
        for e in ElementTree.fromstring(z.read(name)).iter()
        if e.tag.rsplit("}", 1)[-1] == tag
        for k, v in e.attrib.items()
        if k.rsplit("}", 1)[-1] == attribute and v
    ]


def attribute_text(raw, kind, tag, attribute):
    """Words Office keeps in an attribute yet shows on the page: Excel custom number formats ("AFM 000000002 salary"
    0.00) and Word list labels ("B AFM 000000002 %1."), in the parts of content type `kind`. The checks read them
    too."""
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        return _attribute_text(z, part_types(z), kind, tag, attribute)


def _pdf(raw):
    from pypdf import PdfReader

    pdf = PdfReader(io.BytesIO(raw), strict=True)
    # A PDF locked only against copying or changes opens in every reader without a password, and here too: it is read
    # like any other. Refusing it sent back ordinary exports. One that asks for a password stays out.
    if (pdf.is_encrypted and not pdf.decrypt("")) or len(pdf.pages) > 100:
        raise DomainError("pdf_requires_manual_review")
    return pdf


def _pdf_strings(value, depth=0):
    """Every string in a PDF value: text, a list of choices, a rich-text stream."""
    value = value.get_object() if hasattr(value, "get_object") else value
    if isinstance(value, str):
        yield str(value)
    elif isinstance(value, bytes):
        yield value.decode("latin-1")
    elif hasattr(value, "get_data"):
        yield value.get_data().decode("utf-8", "replace")
    elif isinstance(value, list) and depth < 4:
        for item in value:
            yield from _pdf_strings(item, depth + 1)


def _pdf_annotations(pdf):
    """Each annotation with its kind, both read through indirect references."""
    for page in pdf.pages:
        for annotation in page["/Annots"] if "/Annots" in page else []:
            annotation = annotation.get_object()
            if isinstance(annotation, dict):
                yield annotation, (annotation["/Subtype"] if "/Subtype" in annotation else None)


def _outline_titles(items, depth=0):
    for item in items:
        if isinstance(item, list):
            if item and depth >= 20:  # a deeper bookmark would go unread: a person looks
                raise DomainError("pdf_requires_manual_review")
            yield from _outline_titles(item, depth + 1)
        else:
            yield str(item.title or "")


def _pdf_extract_text(pdf, page_texts=None):
    """Extract all shown text from an already-parsed PdfReader (reusing page_texts if already read)."""
    parts = (
        list(page_texts)
        if page_texts is not None
        else [page.extract_text() or "" for page in pdf.pages]  # never truncated: what is shown is checked
    )
    if pdf.attachments:
        raise DomainError("embedded_object_requires_manual_review")
    for annotation, subtype in _pdf_annotations(pdf):
        if subtype in PDF_EMBEDDING_ANNOTATIONS:
            raise DomainError("embedded_object_requires_manual_review")
        parts.extend(
            s for key in PDF_ANNOTATION_KEYS if key in annotation for s in _pdf_strings(annotation[key])
        )
        action = annotation["/A"] if "/A" in annotation else None
        if isinstance(action, dict) and "/URI" in action:
            parts.extend(_pdf_strings(action["/URI"]))
    for field in (pdf.get_fields() or {}).values():
        parts.extend(s for key in PDF_ANNOTATION_KEYS if key in field for s in _pdf_strings(field[key]))
    for value in (pdf.metadata or {}).values():
        parts.extend(_pdf_strings(value))
    parts.extend(_outline_titles(pdf.outline))
    root = pdf.trailer["/Root"]
    if "/Metadata" in root:  # XMP: the same properties, as XML
        parts.append(" ".join(ElementTree.fromstring(root["/Metadata"].get_data()).itertext()))
    form = root["/AcroForm"] if "/AcroForm" in root else {}
    if isinstance(form, dict) and "/XFA" in form:  # an XML form: its words and values as written
        parts.extend(_pdf_strings(form["/XFA"]))
    return "\n".join(part for part in parts if part.strip())


def pdf_text(raw):
    """The page text and every other string a PDF reader shows: comments and other annotations, form fields, link
    addresses, bookmarks and the document properties. Another client's details in a comment or a field value passed
    unseen when only the pages were read. An attached file cannot be read here and goes to a person."""
    return _pdf_extract_text(_pdf(raw))


def _active(action, depth=0):
    """An action that does more than move within the file or open a web address (a script, launching a program,
    sending form data), here or in the actions it leads to."""
    action = action.get_object() if hasattr(action, "get_object") else action
    if depth > 10:
        return True
    if not isinstance(action, dict):
        return False
    if (action["/S"] if "/S" in action else None) not in PDF_PLAIN_ACTIONS:
        return True
    following = action["/Next"] if "/Next" in action else None
    return any(
        _active(item, depth + 1) for item in (following if isinstance(following, list) else [following])
    )


def _pdf_pictured_cache(pdf):
    """Memoise _pictured(page, pdf) per page index across scanned-detection and review-reason checks."""
    cache = {}

    def has_picture(index, page):
        if index not in cache:
            cache[index] = _pictured(page, pdf)
        return cache[index]

    return has_picture


def _pdf_review_reasons(pdf, has_picture=None):
    has_picture = has_picture or _pdf_pictured_cache(pdf)
    reasons = set()
    if any(has_picture(i, page) for i, page in enumerate(pdf.pages)):
        reasons.add("pdf_images")
    for annotation, subtype in _pdf_annotations(pdf):
        if subtype == "/Widget":
            reasons.add("pdf_form")
        elif subtype != "/Link" or "/AP" in annotation:  # a link with its own drawing can show anything
            reasons.add("pdf_annotations")
        if "/AA" in annotation or _active(annotation["/A"] if "/A" in annotation else None):
            reasons.add("pdf_actions")
    root = pdf.trailer["/Root"]
    form = root["/AcroForm"] if "/AcroForm" in root else {}
    if isinstance(form, dict) and "/XFA" in form:  # a reader can draw an XML form without any widget
        reasons.add("pdf_form")
    names = root["/Names"] if "/Names" in root else {}
    if (
        "/JavaScript" in names
        or "/AA" in root
        or any("/AA" in page for page in pdf.pages)
        or _active(root["/OpenAction"] if "/OpenAction" in root else None)
    ):
        reasons.add("pdf_actions")
    return sorted(reasons)


@quietly
def pdf_review_reasons(raw):
    """What text extraction cannot establish: images, an annotation's or a form field's own drawing, and scripts.
    Text beside a picture does not prove that the picture belongs to the same client. A person reviews it."""
    return _pdf_review_reasons(_pdf(raw))


SCANNED_TEXT_PER_PAGE = 40  # letters and digits: a page of words shows many times more


def _pdf_is_scanned(pdf, page_texts, has_picture):
    return any(
        len("".join(text.split())) < SCANNED_TEXT_PER_PAGE and has_picture(i, page)
        for i, (page, text) in enumerate(zip(pdf.pages, page_texts))
    )


@quietly
def pdf_scanned(raw):
    """OCR assists whenever an image-bearing page has little text, including an appendix after a readable cover.
    This is only an OCR decision: pdf_review_reasons requires a person for images even beside abundant text."""
    pdf = _pdf(raw)
    has_picture = _pdf_pictured_cache(pdf)
    return any(
        len("".join((page.extract_text() or "").split())) < SCANNED_TEXT_PER_PAGE and has_picture(i, page)
        for i, page in enumerate(pdf.pages)
    )


OCR_PAGES = 20  # a picture-only report longer than this is read on its first pages; the rest a person reads
OCR_SECONDS = 120
OCR_TOTAL_SECONDS = 240


def ocr_text(raw):
    """The words on a PDF's pictures, read here with Tesseract in Greek and English. The page images never leave the
    worker. Without the tools (a development PC) nothing is read and the PDF waits for a person, as before."""
    if not (shutil.which("pdftoppm") and shutil.which("tesseract")):
        return ""
    quiet = {**os.environ, "OMP_THREAD_LIMIT": "1"}  # one core: the worker's other files keep theirs
    try:
        return _ocr(raw, quiet)
    except subprocess.TimeoutExpired:
        logging.getLogger(__name__).warning("ocr_budget_exhausted")
        return ""
    except (
        OSError,
        subprocess.SubprocessError,
    ):  # a page it cannot draw or read in time: a person reads the PDF
        return ""


def _ocr(raw, quiet):
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / "source.pdf"
        source.write_bytes(raw)
        # OCR_PAGES still limits rendering to 20 pages. Rendering and all those pages share one time budget.
        deadline = time.monotonic() + OCR_TOTAL_SECONDS
        subprocess.run(
            [
                "pdftoppm",
                "-r",
                "300",
                "-gray",
                "-png",
                "-l",
                str(OCR_PAGES),
                str(source),
                str(Path(folder) / "page"),
            ],
            check=True,
            capture_output=True,
            timeout=min(OCR_SECONDS, OCR_TOTAL_SECONDS),
            env=quiet,
        )
        pages = []
        for image in sorted(Path(folder).glob("page*.png")):  # numbered with leading zeros: in page order
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(["tesseract", str(image)], OCR_TOTAL_SECONDS)
            done = subprocess.run(
                ["tesseract", str(image), "stdout", "-l", "ell+eng"],
                check=True,
                capture_output=True,
                timeout=min(OCR_SECONDS, remaining),
                env=quiet,
            )
            pages.append(done.stdout.decode("utf-8", "replace"))
    return "\n".join(pages)


def ocr_read(words):
    """Whether OCR found a document's worth of words: a picture of a page, not a stamp or a logo."""
    return len("".join(words.split())) >= SCANNED_TEXT_PER_PAGE


@quietly
def scanned_text(raw):
    """What a pictured PDF holds as text (a date, its properties, a comment) and what OCR reads on its pictures,
    checked like any PDF's: empty is no refusal here, as it is for a PDF of words. Returns the text and the OCR
    words."""
    shown = pdf_text(raw)  # its refusals (an attachment, a password) before the slow part
    words = ocr_text(raw)
    text = "\n".join(part for part in (shown, words) if part.strip())
    if len(text) > EXTRACTED_TEXT_LIMIT:
        raise DomainError("missing_or_oversized_extracted_text")
    return text, words


@quietly
def inspect_pdf(raw):
    """Parse a PDF once during scan preparation: returns (text, ocr_words, scanned, review_reasons) with identical
    refusals and coverage to calling pdf_scanned, scanned_text/extract_text and pdf_review_reasons separately."""
    pdf = _pdf(raw)
    page_texts = [page.extract_text() or "" for page in pdf.pages]
    has_picture = _pdf_pictured_cache(pdf)
    scanned = _pdf_is_scanned(pdf, page_texts, has_picture)
    shown = _pdf_extract_text(pdf, page_texts)  # refusals (attachments, deep outlines) before slow OCR
    if scanned:
        words = ocr_text(raw)
        text = "\n".join(part for part in (shown, words) if part.strip())
        if len(text) > EXTRACTED_TEXT_LIMIT:
            raise DomainError("missing_or_oversized_extracted_text")
        review = [("ocr_review" if ocr_read(words) else "scanned_review")] + [
            reason for reason in _pdf_review_reasons(pdf, has_picture) if reason != "pdf_images"
        ]
    else:
        words = ""
        text = shown
        if len(text) > EXTRACTED_TEXT_LIMIT or not text.strip():
            raise DomainError("missing_or_oversized_extracted_text")
        review = _pdf_review_reasons(pdf, has_picture)
    return text, words, scanned, review


def _pictured(holder, pdf, depth=0, seen=None):
    """Images in page/form resources or inline streams, without decoding image pixels. Shared resources are visited
    once; reaching a depth/node limit requires review instead of permitting automatic publication."""
    from pypdf.generic import ContentStream, StreamObject

    if depth >= 10:
        return True
    seen = set() if seen is None else seen
    if id(holder) in seen:
        return False
    if len(seen) >= 1000:
        return True
    seen.add(id(holder))
    resources = holder["/Resources"].get_object() if "/Resources" in holder else {}
    objects = (
        resources["/XObject"].get_object() if isinstance(resources, dict) and "/XObject" in resources else {}
    )
    for item in objects.values() if isinstance(objects, dict) else ():
        item = item.get_object()
        subtype = item.get("/Subtype") if isinstance(item, dict) else None
        if subtype == "/Image" or (subtype == "/Form" and _pictured(item, pdf, depth + 1, seen)):
            return True
    stream = holder if isinstance(holder, StreamObject) else holder.get("/Contents")
    return stream is not None and any(
        operator == b"INLINE IMAGE" for _, operator in ContentStream(stream, pdf).operations
    )


def _read_workbook(raw, capture_sheet=_NO_CAPTURE):
    """Every cell of a workbook, then the rest of its package. The text is counted as it is read: a workbook that
    repeats one long shared string in every cell built gigabytes before the length check. When
    `capture_sheet` is a nonempty name or FIRST_SHEET, also capture that sheet's raw rows from the
    formula workbook (`data_only=False`) so mapped number exports do not re-open the workbook a third time."""
    from itertools import chain, zip_longest
    from openpyxl import load_workbook
    from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula

    def formula(
        value,
    ):  # an array formula is an object, not a string: neither it nor its result was read
        return (
            isinstance(value, (ArrayFormula, DataTableFormula))
            or isinstance(value, str)
            and value.startswith("=")
        )

    def shown(value):  # a data table keeps no formula of its own; its stored results are read below
        return (
            (value.text or "")
            if isinstance(value, ArrayFormula)
            else ""
            if isinstance(value, DataTableFormula)
            else str(value)
        )

    result = []
    cells = chars = 0

    def keep(words):
        nonlocal chars
        chars += sum(map(len, words)) + len(words)
        if chars > EXTRACTED_TEXT_LIMIT:
            raise DomainError("missing_or_oversized_extracted_text")
        if words:
            result.append(" ".join(words))

    # A formula cell holds the formula and the result stored when the file was saved, which a reader shows until it
    # recalculates: both are read.
    captured = None
    with contextlib.ExitStack() as stack:
        book = load_workbook(io.BytesIO(raw), read_only=True, data_only=False)
        stack.callback(book.close)
        stored = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        stack.callback(stored.close)
        if capture_sheet is _NO_CAPTURE:
            target_sheet = None
        elif capture_sheet is _FIRST_SHEET:
            target_sheet = book.sheetnames[0] if book.sheetnames else None
        elif isinstance(capture_sheet, str) and capture_sheet:
            target_sheet = capture_sheet
        else:
            target_sheet = None
        # Every cell is read, or the workbook goes to a person: a check that read only the first rows would let
        # another client's rows further down publish unseen. check_container already bounds the size.
        for sheet, results in zip(book, stored):
            # Read-only mode trusts the size the file declares about itself; a file that understates it would hide
            # every row below. Forget it and read to the real end.
            sheet.reset_dimensions()
            results.reset_dimensions()
            recording = captured is None and target_sheet is not None and sheet.title == target_sheet
            if recording:
                captured = []
            for row, saved in zip_longest(
                sheet.iter_rows(values_only=True), results.iter_rows(values_only=True), fillvalue=()
            ):
                if recording and len(captured) < 10_002:
                    captured.append(row)
                # Empty rows and cells count too: a tiny file with one cell on a far-away row made the library walk
                # every row in between while the budget saw two values.
                cells += max(1, len(row), len(saved))
                if cells > WORKBOOK_CELL_LIMIT:
                    raise DomainError("workbook_requires_manual_review")
                keep(
                    [shown(v) for v in row if v is not None]
                    + [str(v) for f, v in zip_longest(row, saved) if formula(f) and v is not None]
                )
        # The cells are read above with their values; the rest of the package (comments, headers and footers, text
        # boxes, charts, file properties) is read as text from a single open ZIP handle.
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            types = part_types(z)
            for text in chain(
                [_office_text(z, types, (WORKSHEET, SHARED_STRINGS))],
                _sheet_text(z, types),
                _attribute_text(z, types, "spreadsheetml.styles+xml", "numFmt", "formatCode"),
            ):
                keep([text])
    return "\n".join(result), captured


def workbook_text(raw):
    """Every cell of a workbook, then the rest of its package."""
    return _read_workbook(raw)[0]


@quietly
def extract_workbook(raw, sheet_name=_FIRST_SHEET):
    """Extract text and raw rows in one pass. Only an omitted sheet name defaults to the first sheet."""
    check_container(raw)
    result, captured = _read_workbook(raw, capture_sheet=sheet_name)
    if len(result) > EXTRACTED_TEXT_LIMIT or not result.strip():
        raise DomainError("missing_or_oversized_extracted_text")
    return result, captured


@quietly
def extract_text(raw, mime):
    if mime == "application/pdf":
        # Parse the PDF once (also used by the AI worker): check refusals before running OCR on scanned pages.
        pdf = _pdf(raw)
        page_texts = [page.extract_text() or "" for page in pdf.pages]
        has_picture = _pdf_pictured_cache(pdf)
        scanned = _pdf_is_scanned(pdf, page_texts, has_picture)
        shown = _pdf_extract_text(pdf, page_texts)
        if scanned:
            words = ocr_text(raw)
            result = "\n".join(part for part in (shown, words) if part.strip())
        else:
            result = shown
    elif mime == "text/html":
        parser = TextOnly()
        parser.feed(raw.decode("utf-8-sig"))
        result = " ".join(parser.parts)
    elif mime.endswith("wordprocessingml.document"):
        check_container(raw)
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            types = part_types(z)
            result = "\n".join(
                [
                    _office_text(z, types),
                    *_attribute_text(z, types, "wordprocessingml.numbering+xml", "lvlText", "val"),
                ]
            )
    elif mime.endswith("spreadsheetml.sheet"):
        check_container(raw)
        result = workbook_text(raw)
    elif mime == "application/xml":
        root = ElementTree.fromstring(raw)
        result = " ".join(root.itertext())
    elif mime.startswith("text/") or mime == "application/json":
        result = raw.decode("utf-8-sig")
    else:
        raise DomainError("format_requires_manual_review")
    if len(result) > EXTRACTED_TEXT_LIMIT or not result.strip():
        raise DomainError("missing_or_oversized_extracted_text")
    return result
