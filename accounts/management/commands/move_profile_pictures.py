import hashlib
import os
import shutil
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from accounts.models import User
from tutors.storage import PrivateCertificateStorage


def _digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.digest()


class Command(BaseCommand):
    help = "Move existing profile pictures from MEDIA_ROOT to private storage."

    def handle(self, *args, **options):
        media_root = Path(settings.MEDIA_ROOT).resolve()
        storage = PrivateCertificateStorage()
        private_root = Path(storage.location).resolve()
        moved = 0

        for user in User.objects.exclude(picture="").iterator():
            name = user.picture.name
            source = (media_root / name).resolve()
            destination = (private_root / name).resolve()
            if media_root not in source.parents or private_root not in destination.parents:
                raise CommandError("A profile picture path is outside its storage root.")
            if source == destination:
                continue
            if not source.is_file():
                if storage.exists(name):
                    continue
                raise CommandError(
                    f"Profile picture for account {user.pk} is missing from both stores."
                )

            destination.parent.mkdir(parents=True, exist_ok=True)
            if storage.exists(name):
                if _digest(source) != _digest(destination):
                    raise CommandError(
                        "A private profile picture exists with different contents."
                    )
            else:
                descriptor, temporary_name = tempfile.mkstemp(
                    dir=destination.parent,
                    prefix=f".{destination.name}.",
                    suffix=".tmp",
                )
                os.close(descriptor)
                temporary_path = Path(temporary_name)
                try:
                    shutil.copy2(source, temporary_path)
                    if _digest(source) != _digest(temporary_path):
                        raise CommandError("Could not verify a copied profile picture.")
                    os.replace(temporary_path, destination)
                finally:
                    if temporary_path.exists():
                        temporary_path.unlink()

            source.unlink()
            moved += 1

        self.stdout.write(f"Moved {moved} profile picture(s).")
