from django_rich.management import RichCommand

from stats.weekly_report import build_weekly_report, render_weekly_report, send_weekly_report


class Command(RichCommand):
    help = "Email the weekly stats report"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Print the plain-text report instead of sending it")

    def handle(self, *args, dry_run=False, **options):
        if dry_run:
            subject, text, _ = render_weekly_report(build_weekly_report())
            self.stdout.write(f"{subject}\n\n{text}")
            return
        send_weekly_report()
        self.console.print("Weekly report sent")
