from django.core.management.base import BaseCommand

from core.services import process_due_reminders, refresh_due_donors


class Command(BaseCommand):
    help = ('Re-activate donors whose next eligible date has arrived and send due '
            'seven-day reminders. Run daily (or hourly) from cron / Windows Task Scheduler.')

    def handle(self, *args, **opts):
        n = refresh_due_donors()
        stats = process_due_reminders()
        self.stdout.write(self.style.SUCCESS(f'Donors re-evaluated: {n}; reminders: {stats}'))
