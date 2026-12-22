"""Record that a part of the server finished well just now, for the status page (core/heartbeat.py). Only for the
backup, whose own database role may not write: its timer runs this, as techmerion_worker, after a backup that succeeded
(deploy/techmerion-backup.service). The sweep and the operations report record their own. Exit 1 when not written."""

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Record a finished backup, or its copy outside the server, for the status page: manage.py heartbeat backup"

    def add_arguments(self, parser):
        parser.add_argument("name", choices=["backup", "offsite"])

    def handle(self, *args, **options):
        from core.heartbeat import beat

        if not beat(options["name"]):
            raise CommandError("Heartbeat not recorded")
        self.stdout.write("Recorded: " + options["name"])
