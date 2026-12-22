"""A published dataset as the client reads it: the headline figures first, then the rest, each VAT balance with
its status in words, and the date the office published it."""

from decimal import Decimal, InvalidOperation
from core.templatetags.labels import amount


def vat_status(value):
    """A VAT balance in words: positive is payable, negative is a credit. None when the value is unreadable."""
    try:
        value = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return "Χρεωστικό" if value > 0 else "Πιστωτικό" if value < 0 else "Μηδενικό"


def shown_figure(label, figure):
    kind = figure.get("kind", "")
    status = vat_status(figure.get("value")) if kind == "vat" else None
    # With a status the words carry the sign: «1.234,00 € Πιστωτικό», never «-1.234,00 € Πιστωτικό».
    value = str(figure.get("value")).lstrip("-") if status else figure.get("value")
    return {
        "label": label,
        "kind": kind,
        "status": status,
        "explanation": figure.get("explanation", ""),
        "shown": amount({"value": value, "unit": figure.get("unit")}),
    }


def present(dataset):
    """Datasets published before figures carried their position keep the stored order."""
    items = list((dataset.figures or {}).items())
    items.sort(key=lambda item: item[1].get("order", len(items)) if isinstance(item[1], dict) else len(items))
    figures = [shown_figure(label, figure) for label, figure in items if isinstance(figure, dict)]
    return {
        "id": dataset.id,
        "title": dataset.title,
        "period": dataset.period,
        "source": dataset.source,
        "updated_at": dataset.version.published_at if dataset.version_id else None,
        "headline": [f for f in figures if f["kind"] == "headline"],
        "figures": [f for f in figures if f["kind"] != "headline"],
    }
