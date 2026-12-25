import re
from datetime import datetime

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone


class ParentLinkCodeMigrationTests(TransactionTestCase):
    migrate_from = ("accounts", "0003_user_picture")
    migrate_to = ("accounts", "0004_parentprofile_link_code_parentlinklookuplimit")

    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_from])
        old_apps = executor.loader.project_state([self.migrate_from]).apps
        old_user = old_apps.get_model("accounts", "User")
        old_parent_profile = old_apps.get_model("accounts", "ParentProfile")

        for index in range(3):
            user = old_user.objects.create(
                email=f"existing-parent-{index}@example.com",
                role="PARENT",
                password="!",
                first_name="Existing",
                last_name="Parent",
            )
            old_parent_profile.objects.create(user=user)

        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_to])
        self.new_apps = executor.loader.project_state([self.migrate_to]).apps

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_existing_parent_profiles_receive_unique_valid_codes(self):
        parent_profile = self.new_apps.get_model("accounts", "ParentProfile")
        codes = list(
            parent_profile.objects.values_list("link_code", flat=True)
        )

        self.assertEqual(len(codes), 3)
        self.assertEqual(len(set(codes)), 3)
        self.assertTrue(
            all(re.fullmatch(r"[A-HJ-KM-NP-Z2-9]{8}", code) for code in codes)
        )


class StudentProfileUuidMigrationTests(TransactionTestCase):
    migrate_from = ("accounts", "0006_parentlink_consent_given_at_and_more")
    migrate_to = ("accounts", "0008_alter_studentprofile_uuid")

    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_from])
        old_apps = executor.loader.project_state([self.migrate_from]).apps
        old_user = old_apps.get_model("accounts", "User")
        old_student_profile = old_apps.get_model("accounts", "StudentProfile")

        for index in range(3):
            user = old_user.objects.create(
                email=f"existing-student-{index}@example.com",
                role="STUDENT",
                password="!",
                first_name="Existing",
                last_name="Student",
            )
            old_student_profile.objects.create(user=user)

        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_to])
        self.new_apps = executor.loader.project_state([self.migrate_to]).apps

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_existing_student_profiles_receive_unique_uuids(self):
        student_profile = self.new_apps.get_model("accounts", "StudentProfile")
        uuids = list(student_profile.objects.values_list("uuid", flat=True))

        self.assertEqual(len(uuids), 3)
        self.assertEqual(len(set(uuids)), 3)
        self.assertTrue(all(uuids))


class ParentLinkAdultConsentMigrationTests(TransactionTestCase):
    migrate_from = ("accounts", "0008_alter_studentprofile_uuid")
    migrate_to = ("accounts", "0009_parentlink_adult_consent_at_and_more")

    def setUp(self):
        super().setUp()
        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_from])
        old_apps = executor.loader.project_state([self.migrate_from]).apps
        old_user = old_apps.get_model("accounts", "User")
        old_student_profile = old_apps.get_model("accounts", "StudentProfile")
        old_parent_link = old_apps.get_model("accounts", "ParentLink")
        parent = old_user.objects.create(
            email="parent@example.com",
            role="PARENT",
            password="!",
        )
        request_at = timezone.make_aware(datetime(2026, 12, 25, 12))

        for index, (email, date_of_birth) in enumerate(
            (
                ("seventeen@example.com", datetime(2008, 12, 26).date()),
                ("eighteen@example.com", datetime(2008, 12, 25).date()),
            )
        ):
            student = old_user.objects.create(
                email=email,
                role="STUDENT",
                password="!",
            )
            old_student_profile.objects.create(
                user=student,
                date_of_birth=date_of_birth,
            )
            link = old_parent_link.objects.create(
                student=student,
                parent=parent,
                status="approved",
            )
            old_parent_link.objects.filter(pk=link.pk).update(
                requested_at=request_at,
            )

        executor = MigrationExecutor(connection)
        executor.migrate([self.migrate_to])
        self.new_apps = executor.loader.project_state([self.migrate_to]).apps

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_only_links_requested_at_eighteen_or_over_receive_consent(self):
        parent_link = self.new_apps.get_model("accounts", "ParentLink")
        links = {
            link.student.email: link
            for link in parent_link.objects.select_related("student")
        }

        self.assertIsNone(links["seventeen@example.com"].adult_consent_at)
        self.assertEqual(
            links["eighteen@example.com"].adult_consent_at,
            links["eighteen@example.com"].requested_at,
        )
