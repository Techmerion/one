"""Pure input rules. No network access, no database and no executable content."""

import codecs
import hashlib
import io
import json
import re
import unicodedata
from html.parser import HTMLParser
import zipfile
import zlib
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath
from urllib.parse import urlsplit
from .errors import DomainError

MAX_FILE = 64 * 1024 * 1024
ALLOWED = {
    "pdf",
    "html",
    "htm",
    "txt",
    "csv",
    "json",
    "xml",
    "xlsx",
    "docx",
    "png",
    "jpg",
    "jpeg",
    "wav",
    "ogg",
    "webm",
    "mp3",
    "m4a",
    "mp4",
}
# What the person who chose the file reads. Without them the page showed the code
# itself («file_type_or_size», «utf8_required») to a client who sent an old .xls or a CSV saved in the Greek Windows
# encoding.
NOT_TAKEN = (
    "Αυτός ο τύπος αρχείου δεν γίνεται δεκτός. "
    "Στείλτε το ως PDF, Word (.docx), Excel (.xlsx), CSV ή εικόνα (.jpg, .png)."
)
EMPTY_FILE = "Το αρχείο είναι κενό. Ελέγξτε το και στείλτε το ξανά."
OVER_LIMIT = "Το αρχείο ξεπερνά τα 64 MB."
NOT_ITS_TYPE = (
    "Το αρχείο δεν είναι αυτό που λέει η κατάληξή του. Αποθηκεύστε το ξανά στη σωστή μορφή και στείλτε το."
)
NOT_UTF8 = (
    "Το αρχείο κειμένου δεν είναι σε κωδικοποίηση UTF-8. "
    "Αποθηκεύστε το ως «CSV UTF-8» ή ως Excel (.xlsx) και στείλτε το ξανά."
)
NOT_TEXT = (
    "Το αρχείο δεν είναι απλό κείμενο. Στείλτε το στη μορφή που έχει πράγματι, π.χ. Excel (.xlsx) ή PDF."
)
DOES_NOT_OPEN = "Το αρχείο δεν ανοίγει. Αποθηκεύστε το ξανά ή στείλτε το ως PDF."


def safe_filename(value: str) -> str:
    name = value.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable() and c not in "\r\n")
    name = name.strip(" .")
    if len(name) > 160:  # shortened before its extension, which says what the file is
        stem, dot, extension = name.rpartition(".")
        name = (
            stem[: 159 - len(extension)].rstrip(" .") + dot + extension
            if dot and len(extension) <= 10
            else name[:160]
        )
    return name or "document.bin"


def text(value, limit: int, code: str = "text_too_long") -> str:
    """Words someone typed, kept whole or refused: never cut, as a cut once dropped an instruction's last line."""
    if not isinstance(value, str):
        raise TypeError("text expected")  # an endpoint answers invalid_request
    if len(value) > limit:
        raise DomainError(
            code, f"Το κείμενο ξεπερνά τους {limit:,} χαρακτήρες. Συντομεύστε το.".replace(",", ".")
        )
    return value


def email_address(value) -> str:
    """An address, lowercased. A list or an object is refused before the address check reads it as text: one holding
    an "@" reached `.rsplit` as a server error."""
    from django.core.validators import validate_email

    validate_email(text(value, 254, "invalid_email"))  # the length a person's address is kept in
    return value.lower()


def walkthrough_steps(value) -> list[dict]:
    """Where a narrated video's camera goes: checked when the office asks for it and again by the worker that films
    it."""
    if not isinstance(value, list) or len(value) > 40:
        raise DomainError("invalid_walkthrough")
    result = []
    for step in value:
        if not isinstance(step, dict) or set(step) - {"selector", "seconds", "x", "y", "scroll_y"}:
            raise DomainError("invalid_walkthrough_step")
        selector = step.get("selector", "")
        if not isinstance(selector, str) or len(selector) > 200:
            raise DomainError("invalid_selector")
        seconds = float(step.get("seconds", 3))
        if not 0.2 <= seconds <= 60:
            raise DomainError("invalid_step_duration")
        for key in ("x", "y", "scroll_y"):
            number = step.get(key, 0)
            if (
                not isinstance(number, (int, float))
                or isinstance(number, bool)
                or not -10000 <= number <= 10000
            ):
                raise DomainError("invalid_coordinates")
        result.append({**step, "seconds": seconds})
    return result


def safe_relative(value: str) -> str:
    path = PurePosixPath(value.replace("\\", "/"))
    if not value or path.is_absolute() or ".." in path.parts or ":" in value or "\x00" in value:
        raise DomainError("unsafe_path")
    return str(path)


def json_object(raw: bytes | str, max_bytes: int = 1_000_000) -> dict:
    if len(raw) > max_bytes:
        raise DomainError("too_large", status=413)

    def pairs(items):
        result = {}
        for k, v in items:
            if k in result:
                raise DomainError("duplicate_json_key")
            result[k] = v
        return result

    def bad_constant(value):
        raise DomainError("invalid_json_number")

    try:
        value = json.loads(raw, object_pairs_hook=pairs, parse_constant=bad_constant)
    except (ValueError, UnicodeError) as e:
        raise DomainError("invalid_json") from e
    if not isinstance(value, dict):
        raise DomainError("json_object_required")
    return value


def period(value: str) -> str:
    """A month (2026-09), a quarter (2026-Q3) or a whole year (2026): VAT and payroll are monthly or quarterly,
    statements and income tax are annual."""
    if not re.fullmatch(r"20\d{2}(-(0[1-9]|1[0-2]|Q[1-4]))?", value or ""):
        raise DomainError("invalid_period")
    return value


_PERIOD_TOKEN = re.compile(r"(?<!\d)20\d{2}-(?:0[1-9]|1[0-2]|Q[1-4])(?![\dA-Za-z])")
_YEAR = re.compile(r"(?<!\d)20\d{2}(?!\d)")
# As Greek public and payroll documents write them (an e-ΕΦΚΑ ΑΠΔ receipt, a TAXISnet ΦΜΥ payment note, a payroll
# receipt): «Α.Φ.Μ. : 123456789», «9/2026», «01/09/2026-30/09/2026», «ΣΕΠΤΕΜΒΡΙΟΣ 2026».
_NINE_DIGITS = re.compile(r"(?<!\d)\d{9}(?!\d)")
_AFM_LABEL = re.compile(r"(?:AFM|VAT|Α\s*\.?\s*Φ\s*\.?\s*Μ)\s*\.?\s*[:=]?\s*(\d{9})(?!\d)", re.I)
_GREEK_MONTHS = (
    "ΙΑΝΟΥΑΡΙ",
    "ΦΕΒΡΟΥΑΡΙ",
    "ΜΑΡΤΙ",
    "ΑΠΡΙΛΙ",
    "ΜΑΙ",
    "ΙΟΥΝΙ",
    "ΙΟΥΛΙ",
    "ΑΥΓΟΥΣΤ",
    "ΣΕΠΤΕΜΒΡΙ",
    "ΟΚΤΩΒΡΙ",
    "ΝΟΕΜΒΡΙ",
    "ΔΕΚΕΜΒΡΙ",
)
_MONTH_NAME = re.compile(r"(?<![Α-Ω])(" + "|".join(_GREEK_MONTHS) + r")(?:ΟΣ|ΟΥ)\s+(20\d{2})(?!\d)")
_MONTH_SLASH = re.compile(r"(?<![\d/.])(0?[1-9]|1[0-2])\s*/\s*(20\d{2})(?![\d/])")  # never the end of a date
_DATE_RANGE = re.compile(
    r"(?<![\d/])(\d{1,2})/(\d{1,2})/(20\d{2})\s*[-–]\s*(\d{1,2})/(\d{1,2})/(20\d{2})(?![\d/])"
)


def written_periods(text: str) -> set[str]:
    """The months and quarters a document names in the forms above, as 2026-09 / 2026-Q3. A single date (an issue or
    a payment date) names no period; a range names one only when it runs from the 1st to a month's end."""
    plain = "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c)).upper()
    found = {f"{year}-{_GREEK_MONTHS.index(stem) + 1:02d}" for stem, year in _MONTH_NAME.findall(plain)}
    found |= {f"{year}-{int(month):02d}" for month, year in _MONTH_SLASH.findall(text)}
    for first, start, year, last, end, end_year in _DATE_RANGE.findall(text):
        start, end = int(start), int(end)
        if year != end_year or int(first) != 1 or int(last) < 28 or not 1 <= start <= end <= 12:
            continue
        if start == end:
            found.add(f"{year}-{start:02d}")
        elif start % 3 == 1 and end == start + 2:
            found.add(f"{year}-Q{(start + 2) // 3}")
    return found


def period_covers(value: str) -> set[str]:
    """The month/quarter labels inside a period: a quarter's three months, a year's months and quarters."""
    year, _, part = value.partition("-")
    if not part:
        return {f"{year}-{m:02d}" for m in range(1, 13)} | {f"{year}-Q{q}" for q in range(1, 5)}
    if part.startswith("Q"):
        first = (int(part[1]) - 1) * 3 + 1
        return {value} | {f"{year}-{m:02d}" for m in range(first, first + 3)}
    return {value}


def afm(value: str) -> str:
    # Format only; business identities must be verified outside this parser.
    if not re.fullmatch(r"\d{9}", value):
        raise DomainError("invalid_afm")
    return value


def kad_codes(values: list[str]) -> list[str]:
    if not isinstance(values, list) or len(values) > 50:
        raise DomainError("invalid_kad")
    result = []
    for value in values:
        if not isinstance(value, str) or not re.fullmatch(r"\d{2}(?:\.?\d{1,2}){0,3}", value):
            raise DomainError("invalid_kad")
        result.append(value.replace(".", ""))
    return sorted(set(result))


def audience_match(codes: list[str], prefixes: list[str]) -> bool:
    wanted = kad_codes(prefixes)
    return bool(wanted) and any(c.startswith(p) for c in kad_codes(codes) for p in wanted)


def deep_link(business_id: str, relative: str) -> str:
    if relative.startswith("/") or ".." in relative or urlsplit(relative).scheme or "\\" in relative:
        raise DomainError("invalid_deep_link")
    return f"/b/{business_id}/{relative}"


def check_container(raw: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) > 1500 or sum(e.file_size for e in entries) > MAX_FILE:
                raise DomainError("archive_limits", DOES_NOT_OPEN)
            names = set()
            for entry in entries:
                # A name twice: testzip() reads the last one each time, past the sizes counted above.
                try:
                    name = safe_relative(entry.filename).casefold()
                except DomainError as refusal:
                    raise DomainError(refusal.code, DOES_NOT_OPEN) from None
                if (
                    name in names
                    or entry.flag_bits & 1
                    or entry.file_size > max(1024, entry.compress_size) * 100
                ):
                    raise DomainError("archive_limits", DOES_NOT_OPEN)
                names.add(name)
            corrupt = archive.testzip() is not None
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError):
        corrupt = True  # a ZIP that does not open is refused like any other bad file, not a server error
    if corrupt:
        raise DomainError("archive_corrupt", DOES_NOT_OPEN)


def check_utf8(data: bytes) -> None:
    """UnicodeError unless `data` is UTF-8, with its mark or without, as data.decode("utf-8-sig") says: read a megabyte
    at a time, because decoding a 64 MB file whole builds a string of up to four times its size only to drop it."""
    decoder = codecs.getincrementaldecoder("utf-8-sig")("strict")
    with memoryview(data) as view:
        for start in range(0, len(view), 1024 * 1024):
            with view[start : start + 1024 * 1024] as part:
                decoder.decode(part)
    decoder.decode(b"", final=True)


def detect_type(name: str, data: bytes) -> str:
    ext = name.lower().rsplit(".", 1)[-1]
    if ext not in ALLOWED or not data or len(data) > MAX_FILE:
        raise DomainError(
            "file_type_or_size", NOT_TAKEN if ext not in ALLOWED else OVER_LIMIT if data else EMPTY_FILE
        )
    mime = {
        "pdf": "application/pdf",
        "html": "text/html",
        "htm": "text/html",
        "txt": "text/plain",
        "csv": "text/csv",
        "json": "application/json",
        "xml": "application/xml",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "wav": "audio/wav",
        "ogg": "audio/ogg",
        "webm": "audio/webm",
        "mp3": "audio/mpeg",
        "m4a": "audio/mp4",
        "mp4": "video/mp4",
    }[ext]
    signatures = {
        "pdf": data.startswith(b"%PDF-"),
        "png": data.startswith(b"\x89PNG\r\n\x1a\n"),
        "jpg": data.startswith(b"\xff\xd8\xff"),
        "jpeg": data.startswith(b"\xff\xd8\xff"),
        "wav": data.startswith(b"RIFF") and data[8:12] == b"WAVE",
        "ogg": data.startswith(b"OggS"),
        "webm": data.startswith(b"\x1aE\xdf\xa3"),
        "mp3": data.startswith(b"ID3") or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"),
        "m4a": data[4:8] == b"ftyp",
        "mp4": data[4:8] == b"ftyp",
    }
    if ext in signatures and not signatures[ext]:
        raise DomainError("file_signature_mismatch", NOT_ITS_TYPE)
    if ext in {"docx", "xlsx"}:
        check_container(data)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            required = "word/document.xml" if ext == "docx" else "xl/workbook.xml"
            if required not in z.namelist():
                raise DomainError("office_container_mismatch", NOT_ITS_TYPE)
    if ext in {"txt", "csv", "json", "xml", "html", "htm"}:
        try:
            check_utf8(data)
        except UnicodeError as e:
            raise DomainError("utf8_required", NOT_UTF8) from e
        if b"\x00" in data:
            raise DomainError("binary_in_text", NOT_TEXT)
    return mime


@dataclass(frozen=True)
class PublicationCheck:
    ok: bool
    errors: tuple[str, ...]
    digest: str


def check_publication(
    raw: bytes,
    filename: str,
    extracted_text: str,
    expected_afm: str,
    expected_period: str,
    expected_sha256: str,
) -> PublicationCheck:
    afm(expected_afm)
    period(expected_period)
    actual = hashlib.sha256(raw).hexdigest()
    errors = []
    if actual != expected_sha256:
        errors.append("integrity_mismatch")
    try:
        detect_type(filename, raw)
    except DomainError:
        errors.append("invalid_file")
    names = set(_NINE_DIGITS.findall(filename))
    ids = names | set(_AFM_LABEL.findall(extracted_text))
    # The client's own ΑΦΜ anywhere in the text names it (a payroll receipt prints the label and the number apart);
    # another number stops the file only as a labelled ΑΦΜ, as before.
    if expected_afm not in ids | set(_NINE_DIGITS.findall(extracted_text)):
        errors.append("afm_missing")
    if ids - {expected_afm}:
        errors.append("afm_mismatch")
    annual = "-" not in expected_period
    both = filename + "\n" + extracted_text
    found = set(_PERIOD_TOKEN.findall(both)) | written_periods(both)
    if not found & period_covers(expected_period) and not (annual and expected_period in _YEAR.findall(both)):
        errors.append("period_missing")
    # A report may show historical comparative periods. The filename is its authoritative period envelope.
    file_periods = set(_PERIOD_TOKEN.findall(filename)) | written_periods(filename)
    if annual and (file_periods or set(_YEAR.findall(filename)) - {expected_period}):
        errors.append("period_mismatch")
    elif not annual and file_periods and file_periods != {expected_period}:
        errors.append("period_mismatch")
    return PublicationCheck(not errors, tuple(errors), actual)


class _ActiveContent(HTMLParser):
    # A drawing that shows another (use, an image) and a formula, whose markup can show strings of its attributes. A
    # drawing's own text is read by both checks, so a chart passes on its labels.
    EMBEDDED = {
        "iframe",
        "frame",
        "object",
        "embed",
        "img",
        "picture",
        "source",
        "video",
        "audio",
        "track",
        "canvas",
        "image",
        "use",
        "feimage",
        "portal",
        "template",
        "math",
    }
    # What the page shows as written, tags and all, while the checks read it as markup.
    RAW = {"xmp", "plaintext", "textarea"}
    URL_ATTRIBUTES = {
        "href",
        "src",
        "xlink:href",
        "action",
        "formaction",
        "data",
        "srcset",
        "poster",
        "background",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.reasons = set()
        self.in_style = 0

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.reasons.add("active_script")
        if tag in self.EMBEDDED or (
            tag == "input" and any(k == "type" and (v or "").strip().lower() == "image" for k, v in attrs)
        ):
            self.reasons.add("embedded_media")  # an image button shows its picture too
        # A list numbered from a value of the page's choosing shows that number, which neither check reads.
        if (
            tag in self.RAW
            or (tag == "ol" and any(k == "start" for k, _ in attrs))
            or (tag == "li" and any(k == "value" for k, _ in attrs))
        ):
            self.reasons.add("unread_shown_text")
        # A refresh can take the reader to another page. Content-Type and the other headers a page declares only
        # describe it, and every exported page has one: "contains code" on each taught the office to approve it.
        if tag == "meta" and any(
            k == "http-equiv" and (v or "").strip().lower() == "refresh" for k, v in attrs
        ):
            self.reasons.add("active_script")
        if tag == "style":
            self.in_style += 1
        for key, value in attrs:
            value = (value or "").strip().lower()
            if key.startswith("on"):
                self.reasons.add("active_script")
            elif key in self.URL_ATTRIBUTES:
                url = re.sub(r"[\s\x00-\x1f]", "", value)
                if url.startswith(("javascript:", "vbscript:", "data:text/html")):
                    self.reasons.add("active_script")
                elif url.startswith(
                    "data:"
                ):  # the page may show it (a table's background); the checks never read it
                    self.reasons.add("embedded_media")
            elif key == "style":
                self._css(value)

    handle_startendtag = handle_starttag

    def handle_endtag(self, tag):
        if tag == "style":
            self.in_style = max(0, self.in_style - 1)

    def handle_data(self, data):
        if self.in_style:
            self._css(data.lower())

    def unknown_decl(self, data):
        # A drawing or formula shows the text of a CDATA section, which neither check reads.
        if data[:6].upper() == "CDATA[":
            self.reasons.add("unread_shown_text")

    def _css(self, css):
        css = css.lower()
        if "\\" in css or "/*" in css:
            # Escapes (c\6f ntent) and comments read differently to a browser than to a pattern: a person looks.
            self.reasons.add("css_unreadable")
        # Text the style draws, which neither check reads: generated content, and the strings shown by a list marker,
        # quotation marks, a counter style, cut or hyphenated text and emphasis marks, also through a variable or an
        # attribute, and under a browser's prefixed name.
        if re.search(r"(?<![\w-])content\s*:|@counter-style|attr\(", css) or re.search(
            r"(?<![\w-])(-[a-z]+-)?(list-style(-type)?|quotes|text-overflow|hyphenate-character|text-emphasis(-style)?)\s*:"
            r"[^;}]*([\"']|var\()",
            css,
        ):
            self.reasons.add("css_generated_text")
        if re.search(r"(?<![\w-])counter-(reset|set|increment)\s*:[^;}]*(\d|var\()", css):
            self.reasons.add("unread_shown_text")  # a list counter set to a number of the page's choosing
        if "url(" in css or "@import" in css or "image-set(" in css:
            self.reasons.add("embedded_media")


def html_review_reasons(raw: bytes) -> list[str]:
    """What an HTML deliverable can show that the text checks (scripted and DGX) never read: scripts (and
    the data they carry), embedded images/media/frames, drawings that show another and formulas, CDATA text,
    CSS-generated text and list numbers. Any of these means a person reviews the rendered page before it is published,
    and only then may its scripts run for the client."""
    parser = _ActiveContent()
    try:
        parser.feed(raw.decode("utf-8-sig"))
        parser.close()
    except (UnicodeDecodeError, ValueError):
        return ["unparseable_html"]
    return sorted(parser.reasons)


LOCAL_DB_HOSTS = {"localhost", "127.0.0.1", "::1"}


def db_transport_error(host: str, sslmode: str, rootcert: str) -> str:
    """A connection to a database on another machine must verify the server: TLS with sslmode=verify-full
    (certificate chain AND host name) against a CA file we supply. libpq's default ("prefer") encrypts only if
    the server offers it and checks nobody's identity. A unix socket or loopback (e.g. a local TLS proxy) is local.
    Returns "" when acceptable, otherwise the reason."""
    host = (host or "").strip()
    if host.startswith("/") or host in LOCAL_DB_HOSTS:
        return ""
    if sslmode != "verify-full":
        return "database TLS must use sslmode=verify-full (PGSSLMODE)"
    if not rootcert:
        return "database TLS needs the provider CA file (PGSSLROOTCERT)"
    import os

    if not os.path.isfile(rootcert):
        return "database CA file not readable: " + rootcert
    return ""


def ai_pieces(value, production: bool, pieces) -> set:
    """settings.AI_KINDS from the AI_KINDS line of an installation: the AI pieces it runs. "none", or no line in
    production: no AI at all, so a forgotten line sends nothing to a model and a person of the office reviews every
    report before it is published (publishing.after_scan). Any piece named brings the check before publication with
    it. No line elsewhere (tests, development): every piece. A name that is no piece is a ValueError, and the
    installation does not start."""
    if value is None:
        value = "none" if production else ",".join(pieces)
    if value.strip() in {"", "none"}:
        return set()
    named = {name.strip() for name in value.split(",") if name.strip()}
    if not named <= set(pieces):
        raise ValueError("unknown AI piece")
    return {"publication_check"} | named


def backup_keep(daily, weekly, monthly):
    """settings.BACKUP_KEEP from the three BACKUP_KEEP_ lines of an installation: how many daily, weekly and
    monthly backups the server keeps, for the privacy page to say. The
    same three lines in backup.env are what tools/backup.py prunes by. None of them: None, and the page says
    that no period is set and every backup stays. Anything else than three positive whole numbers: ValueError."""
    values = [str(value or "").strip() for value in (daily, weekly, monthly)]
    if not any(values):
        return None
    if not all(value.isascii() and value.isdigit() and int(value) > 0 for value in values):
        raise ValueError("backup keep")
    return dict(zip(("daily", "weekly", "monthly"), map(int, values)))


ENVELOPE_FIELDS = ("title", "summary", "change_note")


def envelope_figures(metadata: dict) -> list[dict]:
    """The customer-visible text of a numbers mapping: each figure's label, explanation and unit (and the column it
    is read from). Sorted, so the digest does not depend on dictionary order."""
    figures = ((metadata.get("mapping") or {}).get("figures")) or {}
    if not isinstance(figures, dict):
        return []
    rows = []
    for label, spec in figures.items():
        spec = spec if isinstance(spec, dict) else {}
        row = {
            "label": str(label),
            "explanation": str(spec.get("explanation") or ""),
            "unit": str(spec.get("unit") or "EUR"),
            "column": str(spec.get("column") or ""),
        }
        if spec.get("kind"):  # only when set, so envelopes approved before figure kinds keep their digest
            row["kind"] = str(spec["kind"])
        rows.append(row)
    return sorted(rows, key=lambda r: (r["label"], r["column"]))


def publication_envelope(file_sha256: str, metadata: dict) -> dict:
    """Everything the client will see for a publication: the file plus the words shown next to it, including the
    labels, explanations and units of a numbers mapping. Checks approve this whole envelope, never the file
    alone. Changing the shape changes every digest: an envelope approved before the change fails closed."""
    return {
        "file_sha256": file_sha256,
        **{k: str(metadata.get(k) or "") for k in ENVELOPE_FIELDS},
        "figures": envelope_figures(metadata),
    }


def envelope_text(envelope: dict) -> str:
    parts = [str(envelope.get(k) or "") for k in ENVELOPE_FIELDS]
    for row in envelope.get("figures") or []:
        parts += [row.get("label", ""), row.get("explanation", ""), row.get("unit", "")]
    return "\n".join(parts)


def envelope_digest(envelope: dict) -> str:
    return hashlib.sha256(
        json.dumps(envelope, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def check_envelope(envelope: dict, expected_afm: str) -> list[str]:
    """Scripted guard on the customer-visible text: no labelled tax number other than this client's.
    Only labelled identifiers count (as in check_publication): a bare nine-digit figure is usually an amount.
    The DGX envelope check reads the same text for anything unlabelled."""
    text = envelope_text(envelope)
    found = re.findall(
        r"(?<![^\W\d_])(?:Α\.?\s?Φ\.?\s?Μ\.?|AFM|VAT|TIN)\s*(?:no\.?|αρ\.?)?\s*[:=]?\s*(?:EL|GR)?\s*(\d{9})(?!\d)",
        text,
        re.I,
    )
    return ["envelope_foreign_afm"] if any(n != expected_afm for n in found) else []


_NUMBER = re.compile(
    r"(?<![\w.,])-?\d{1,3}(?:[.,\u00a0 ]\d{3})+(?:[.,]\d{1,2})?(?![\w.,]\d)|(?<![\w.,])-?\d+(?:[.,]\d{1,2})?(?![\w]|[.,]\d)"
)
_DATES = re.compile(r"\d{4}-\d{2}(?:-\d{2})?|\d{1,2}/\d{1,2}/\d{2,4}")
_MONEY = re.compile(r"€|EUR|ευρώ", re.I)


def _readings(token: str) -> set[Decimal]:
    """Every value a written number can mean: 48.210,40 (Greek), 48,210.40 (English), 48210.40, 1.234 (thousands)."""
    token = token.replace("\u00a0", "").replace(" ", "")
    found = set()
    for thousands, point in ((".", ","), (",", ".")):
        text = token
        if point in text and text.rfind(point) < len(text) - 3:
            continue  # a decimal point is followed by at most two digits
        whole, _, fraction = text.rpartition(point) if point in text else (text, "", "")
        try:
            found.add(Decimal(whole.replace(thousands, "") + ("." + fraction if fraction else "")))
        except InvalidOperation:
            pass
    return found


def unsupported_amounts(envelope: dict, document_text: str) -> list[str]:
    """An amount written in the words beside a file must be in the file. Amounts are numbers next to €/EUR or
    of 1,000 and more; percentages, dates and years are left to the AI check. A figure rounded to whole euros still
    counts as found. Each miss sends the publication to a person."""
    document = set()
    for token in _NUMBER.findall(_DATES.sub(" ", document_text)):
        for value in _readings(token):
            document |= {value, value.quantize(Decimal(1))}
    misses = []
    text = _DATES.sub(" ", envelope_text(envelope))
    for match in _NUMBER.finditer(text):
        token, after = match.group(), text[match.end() : match.end() + 6]
        if after.lstrip().startswith("%"):
            continue
        values = _readings(token)
        money = bool(_MONEY.search(text[max(0, match.start() - 5) : match.end() + 6]))
        big = any(abs(v) >= 1000 for v in values)
        year = re.fullmatch(r"(19|20)\d{2}", token) is not None
        if (money or big) and not year and not values & document:
            misses.append(token)
    return misses


def ai_publication_matches(
    result: dict,
    expected_afm: str,
    expected_period: str,
    source_hash: str,
    envelope_sha256: str | None = None,
) -> bool:
    """With envelope_sha256 (always, for publishing) the AI must also have confirmed that exact envelope."""
    if envelope_sha256 is not None and not (
        result.get("envelope_confirmed") is True and result.get("envelope_sha256") == envelope_sha256
    ):
        return False
    return (
        result.get("confirmed") is True
        and result.get("afm") == expected_afm
        and result.get("period") == expected_period
        and result.get("source_sha256") == source_hash
        and bool(result.get("evidence"))
        and not result.get("conflicts")
    )


def reconcile(expected: list[str], processed: list[str]) -> bool:
    return (
        bool(expected)
        and len(expected) == len(set(expected))
        and len(processed) == len(set(processed))
        and set(expected) == set(processed)
    )


def decimal_value(value) -> str:
    if isinstance(value, (bool, float)):
        raise DomainError("decimal_string_required")
    try:
        number = Decimal(str(value))
    except InvalidOperation as e:
        raise DomainError("invalid_decimal") from e
    if not number.is_finite() or abs(number) > Decimal("1000000000000000"):
        raise DomainError("invalid_decimal")
    return str(number)


def euro_amount(value, negative: bool = False) -> Decimal:
    """An amount in euro as people type it: 1.234,56 or 1234,56 or 1234.56 (a JSON number too), to the cent. Payments
    are positive; a month's income or expenses may be zero, and a result negative when `negative`."""
    if isinstance(value, bool):
        raise DomainError("invalid_amount")
    raw = re.sub(r"[\s\u00a0\u20ac]", "", str(value if value is not None else ""))
    if "," in raw and "." in raw:  # the last mark is the decimal one
        raw = (
            raw.replace(".", "").replace(",", ".")
            if raw.rfind(",") > raw.rfind(".")
            else raw.replace(",", "")
        )
    elif "," in raw:
        raw = raw.replace(",", ".")
    elif isinstance(value, str) and re.fullmatch(
        r"-?\d{1,3}(\.\d{3})+", raw
    ):  # typed 1.234 or 1.234.567: thousands,
        # as Greek readers write them; a JSON number's point is a decimal one (412.305 is refused, never 412.305,00 €)
        raw = raw.replace(".", "")
    if not re.fullmatch(r"-?\d{1,12}(\.\d{1,2})?", raw):
        raise DomainError("invalid_amount", "Γράψτε το ποσό σε ευρώ, π.χ. 1.234,56.")
    number = Decimal(raw).quantize(Decimal("0.01"))
    if number < 0 and not negative:
        raise DomainError("invalid_amount", "Το ποσό δεν μπορεί να είναι αρνητικό.")
    return number


def payment_code(value) -> str:
    """A payment code as e-banking takes it, spaces removed: an RF creditor reference (ISO 11649: RF, two check
    digits and up to 21 letters or digits, the check verified, so a mistyped code is refused), or a numeric payment
    identity of 10 to 30 digits (such as e-ΕΦΚΑ issues)."""
    code = re.sub(r"[\s\-]", "", str(value or "")).upper()
    if code.isdigit() and 10 <= len(code) <= 30:
        return code
    if re.fullmatch(r"RF\d{2}[0-9A-Z]{1,21}", code):
        moved = code[4:] + code[:4]
        if int("".join(str(int(char, 36)) for char in moved)) % 97 == 1:
            return code
    raise DomainError(
        "invalid_payment_code", "Ο κωδικός πληρωμής δεν είναι σωστός. Ελέγξτε τον ξανά (π.χ. RF…)."
    )
