from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from accounts.models import LoginCode, LoginCodeError


class Command(BaseCommand):
    help = (
        "Print a one-time login code for an address without emailing it. "
        "For signing in from the host when outgoing email is down."
    )

    def add_arguments(self, parser):
        parser.add_argument("email")

    def handle(self, *args, **options):
        try:
            _, code = LoginCode.issue(options["email"])
        except LoginCodeError as exc:
            raise CommandError(str(exc))
        self.stdout.write(
            f"Login code for {options['email']}: {code} "
            f"(valid for {settings.LOGIN_CODE_TTL_MINUTES} minutes). "
            f"Enter the address at {settings.BASE_URL}/accounts/login/, then this code."
        )
