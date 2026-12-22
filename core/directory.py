"""Service directory for background workers: which businesses exist and whether they are active. Nothing else.

Backed by the SECURITY DEFINER function service_business_directory() (apps/audit/migrations/0004), which only the
techmerion_worker role may execute (deploy/grants.sql). The web application role gets a permission error, so a
customer request can never enumerate businesses. Every business is then processed in its own tenant context."""

from django.db import connection


def active_business_ids():
    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM service_business_directory() WHERE active")
        return [str(row[0]) for row in cursor.fetchall()]


def all_business_ids():
    """Every business, the inactive too: what is stored for a closed client is still stored (core/rekey.py)."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM service_business_directory() ORDER BY id")
        return [str(row[0]) for row in cursor.fetchall()]
