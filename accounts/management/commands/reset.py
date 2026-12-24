import os
import shutil

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Clear migration files from all apps and delete the SQLite database"

    def handle(self, *args, **options):
        # Project root directory (where manage.py is located)
        project_root = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
        )

        database_file = os.path.join(project_root, "db.sqlite3")

        # Find all app migration folders
        for item in os.listdir(project_root):
            app_path = os.path.join(project_root, item)

            if not os.path.isdir(app_path):
                continue

            migrations_dir = os.path.join(app_path, "migrations")

            if not os.path.isdir(migrations_dir):
                continue

            # Delete everything except __init__.py
            for migration_item in os.listdir(migrations_dir):
                item_path = os.path.join(migrations_dir, migration_item)

                if migration_item == "__init__.py":
                    continue

                if os.path.isfile(item_path) or os.path.islink(item_path):
                    os.remove(item_path)
                elif os.path.isdir(item_path):
                    shutil.rmtree(item_path)

            self.stdout.write(
                self.style.SUCCESS(
                    f"Cleared migrations: {item}"
                )
            )

        # Delete SQLite database
        if os.path.exists(database_file):
            os.remove(database_file)
            self.stdout.write(
                self.style.SUCCESS("db.sqlite3 deleted.")
            )
        else:
            self.stdout.write("db.sqlite3 not found.")

        self.stdout.write(
            self.style.SUCCESS("Project reset complete!")
        )
