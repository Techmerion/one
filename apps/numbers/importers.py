"""Explicit mapping of Epsilon/automation exports; no undocumented ERP API or guessed columns."""

import csv
import io
import json
from decimal import Decimal
from defusedxml import ElementTree
from core.validation import decimal_value, check_container, period, afm
from core.errors import DomainError
from apps.publishing.extraction import quietly

# How a figure is shown. "headline": one of up to three large numbers at the top (income, expenses, result).
# "vat": a VAT balance, positive when payable, shown as an amount with «Χρεωστικό» or «Πιστωτικό».
FIGURE_KINDS = ("", "headline", "vat")
MAX_HEADLINES = 3


def once(headings, mapping):
    """Every heading the mapping reads occurs once in the export: of two columns with one name the last one was read,
    without a word. Checked on the
    headings as the file has them, before a row becomes a dictionary and the first of the two is lost."""
    headings = [str(heading) for heading in headings]
    read = [mapping["afm"], mapping["period"]] + [
        spec.get("column") for spec in mapping["figures"].values() if isinstance(spec, dict)
    ]
    for heading in read:
        if isinstance(heading, str) and headings.count(heading) > 1:
            raise DomainError(
                "ambiguous_export_column",
                f"Η στήλη «{heading}» υπάρχει {headings.count(heading)} φορές στην εξαγωγή αριθμών: "
                "κάθε στήλη που διαβάζεται πρέπει να υπάρχει μία φορά.",
            )


def blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def aligned(headings, cells, exact=False):
    """Every value of a row stands under the heading it belongs to. One value too many
    moves the later ones a column to the right or drops the last: in a comma-separated file 12345,67 was read as
    income 12345 and expenses 67, the expenses stood as the VAT and the VAT was dropped, and a workbook row with one
    cell more than its headings lost that cell, without a word; the report was published with those numbers. So no
    value stands beyond the last heading that has a name, and a line of a CSV (`exact`) has as many fields as the
    heading line: there a value has no column of its own, only its place in the line. A workbook's empty cells after
    the last heading are how a sheet is saved and say nothing; a cell left out before them is the missing value the
    mapping refuses by itself."""
    named = len(headings)
    while named and blank(headings[named - 1]):
        named -= 1
    filled = len(cells)
    while filled > named and blank(cells[filled - 1]):
        filled -= 1
    if filled > named:
        values, columns = filled, named
    elif exact and len(cells) != len(headings):
        values, columns = len(cells), len(headings)
    else:
        return
    raise DomainError(
        "export_row_shape",
        f"Η γραμμή της εξαγωγής αριθμών έχει {values} τιμές κάτω από {columns} επικεφαλίδες: οι τιμές δεν "
        "αντιστοιχούν στις στήλες τους (π.χ. δεκαδικά με κόμμα σε αρχείο που χωρίζει τις στήλες με κόμμα). "
        "Τίποτα δεν διαβάστηκε.",
    )


def _rows_from_xlsx_iter(cells, mapping):
    first = next(cells)
    headers = [str(x) for x in first]
    once(headers, mapping)
    rows = []
    for i, row in enumerate(cells):
        if i >= 10000:
            raise DomainError("too_many_rows")
        aligned(first, row)
        # A number cell with cents comes back as a float, which the decimal check refuses; the
        # shortest form that reads back as the same number is what the cell holds (48210.4 for 48210.40).
        rows.append(dict(zip(headers, (Decimal(repr(v)) if type(v) is float else v for v in row))))
    return rows


def parse_export_xlsx_rows(raw_rows, mapping: dict, expected_afm: str, expected_period: str):
    """Parse already-extracted XLSX rows (from extraction.extract_workbook) without re-opening the workbook."""
    afm(expected_afm)
    period(expected_period)
    if not {"afm", "period", "figures"} <= set(mapping) or not isinstance(mapping["figures"], dict):
        raise DomainError("explicit_column_mapping_required")
    return _finish_export(
        _rows_from_xlsx_iter(iter(raw_rows), mapping), mapping, expected_afm, expected_period
    )


@quietly  # the workbook reader's warnings quote the file
def parse_export(raw: bytes, extension: str, mapping: dict, expected_afm: str, expected_period: str):
    afm(expected_afm)
    period(expected_period)
    if not {"afm", "period", "figures"} <= set(mapping) or not isinstance(mapping["figures"], dict):
        raise DomainError("explicit_column_mapping_required")
    if extension == "csv":
        # Read as lines of fields, as csv.DictReader does (the first line is the headings, an empty line is no row):
        # a dictionary would hide a field too many under one key and a field too few under None.
        lines = csv.reader(io.StringIO(raw.decode("utf-8-sig")), delimiter=mapping.get("delimiter", ","))
        headers = next(lines, [])
        once(headers, mapping)
        rows = []
        for line in lines:
            if line:
                aligned(headers, line, exact=True)
                rows.append(dict(zip(headers, line)))
    elif extension == "json":
        names = []  # every name of every object, as written: a name given twice keeps only its last value

        def pairs(found):
            names.append([name for name, _value in found])
            return dict(found)

        value = json.loads(raw, parse_float=Decimal, object_pairs_hook=pairs)
        for written in names:
            once(written, mapping)
        rows = value if isinstance(value, list) else [value]
    elif extension == "xml":
        root = ElementTree.fromstring(raw)
        items = root.findall(mapping.get("row_tag", "row"))
        for item in items:
            once([c.tag for c in item], mapping)
        rows = [{c.tag: (c.text or "") for c in item} for item in items]
    elif extension == "xlsx":
        check_container(raw)
        from openpyxl import load_workbook

        book = load_workbook(io.BytesIO(raw), read_only=True, data_only=False)
        try:
            sheet = book[mapping.get("sheet", book.sheetnames[0])]
            sheet.reset_dimensions()  # never trust the declared size
            rows = _rows_from_xlsx_iter(sheet.iter_rows(values_only=True), mapping)
        finally:
            book.close()
    else:
        raise DomainError("unsupported_export_format")
    return _finish_export(rows, mapping, expected_afm, expected_period)


def _finish_export(rows, mapping: dict, expected_afm: str, expected_period: str):
    if len(rows) != 1:
        raise DomainError("one_business_period_row_required")
    row = rows[0]
    if (
        str(row.get(mapping["afm"], "")) != expected_afm
        or str(row.get(mapping["period"], "")) != expected_period
    ):
        raise DomainError("export_business_or_period_mismatch")
    result = {}
    # In the export's own column order: the stored mapping is jsonb, which reorders keys (shortest first), so the
    # client saw «Έξοδα» before «Πωλήσεις». Dataset.figures is jsonb too, so each figure also carries its position.
    order = {column: i for i, column in enumerate(row)}
    headlines = 0
    for position, (key, spec) in enumerate(
        sorted(
            mapping["figures"].items(),
            key=lambda kv: order.get(kv[1].get("column") if isinstance(kv[1], dict) else None, len(order)),
        )
    ):
        if not isinstance(spec, dict) or not {"column", "explanation"} <= set(spec):
            raise DomainError("figure_mapping_incomplete")
        kind = spec.get("kind", "")
        if kind not in FIGURE_KINDS:
            raise DomainError("figure_kind_unknown")
        if kind == "vat" and spec.get("unit", "EUR") != "EUR":
            raise DomainError("vat_figure_must_be_euro")
        headlines += kind == "headline"
        if headlines > MAX_HEADLINES:
            raise DomainError("too_many_headline_figures")
        value = row.get(spec["column"])
        if value is None or (isinstance(value, str) and value.startswith("=")):
            raise DomainError("missing_or_formula_value")
        result[key] = {
            "value": decimal_value(value),
            "explanation": spec["explanation"],
            "unit": spec.get("unit", "EUR"),
            "order": position,
        }
        if kind:
            result[key]["kind"] = kind
    return result
