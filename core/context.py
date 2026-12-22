"""What every page can say about this installation: whose office it is and which AI pieces it runs. The legal pages are
written from it, so no page names a firm, a supplier or an AI service that the installation's settings do not."""

from django.conf import settings


def installation(request):
    return {
        "installation": settings.INSTALLATION,
        "ai_active": sorted(settings.AI_KINDS),
        "backup_keep": settings.BACKUP_KEEP,
    }
