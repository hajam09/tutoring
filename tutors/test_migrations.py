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


class UnpublishProfilesWithoutOffersMigrationTests(TransactionTestCase):
    account_migration = ("accounts", "0010_remove_tutorprofile_state")
    migrate_from = [
        account_migration,
        ("tutors", "0007_subjectoffered"),
    ]
    migrate_to = [
        account_migration,
        ("tutors", "0008_unpublish_profiles_without_subject_offers"),
    ]

    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old_apps = executor.loader.project_state(self.migrate_from).apps
        User = old_apps.get_model("accounts", "User")
        TutorProfile = old_apps.get_model("tutors", "TutorProfile")
        Subject = old_apps.get_model("tutors", "Subject")
        SubjectOffered = old_apps.get_model("tutors", "SubjectOffered")

        unpublished_user = User.objects.create(
            email="no-offer-migration@example.com",
            role="TUTOR",
            password="!",
        )
        no_offer_profile = TutorProfile.objects.create(
            user=unpublished_user,
            is_published=True,
        )
        self.no_offer_profile_id = no_offer_profile.pk

        offered_user = User.objects.create(
            email="with-offer-migration@example.com",
            role="TUTOR",
            password="!",
        )
        offered_profile = TutorProfile.objects.create(
            user=offered_user,
            is_published=True,
        )
        subject = Subject.objects.create(name="Migration Subject")
        SubjectOffered.objects.create(
            tutor=offered_profile,
            subject=subject,
            level="gcse",
            price_per_hour="20.00",
        )
        self.offered_profile_id = offered_profile.pk

        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_to)
        self.new_apps = executor.loader.project_state(self.migrate_to).apps

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_only_profiles_without_existing_offers_are_unpublished(self):
        TutorProfile = self.new_apps.get_model("tutors", "TutorProfile")

        self.assertFalse(
            TutorProfile.objects.get(pk=self.no_offer_profile_id).is_published
        )
        self.assertTrue(
            TutorProfile.objects.get(pk=self.offered_profile_id).is_published
        )
