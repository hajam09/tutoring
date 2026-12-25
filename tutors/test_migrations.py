from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class TutorProfileTransferMigrationTests(TransactionTestCase):
    migrate_from = ("accounts", "0009_parentlink_adult_consent_at_and_more")
    migrate_to = ("tutors", "0003_alter_tutorprofile_public_id")

    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_from])
        old_apps = executor.loader.project_state([self.migrate_from]).apps
        old_user = old_apps.get_model("accounts", "User")
        old_profile = old_apps.get_model("accounts", "TutorProfile")
        user = old_user.objects.create(
            email="existing-tutor@example.com",
            role="TUTOR",
            password="!",
            first_name="Existing",
            last_name="Tutor",
        )
        self.old_profile = old_profile.objects.create(user=user)
        self.old_profile_id = self.old_profile.pk
        self.old_user_id = user.pk

        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_to])
        self.new_apps = executor.loader.project_state([self.migrate_to]).apps

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_existing_tutor_profile_row_is_preserved_and_gets_a_public_id(self):
        profile_model = self.new_apps.get_model("tutors", "TutorProfile")
        profile = profile_model.objects.get(pk=self.old_profile_id)

        self.assertEqual(profile.user_id, self.old_user_id)
        self.assertIsNotNone(profile.public_id)
