from django.contrib.auth import authenticate, get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

User = get_user_model()


class UserModelTests(TestCase):
    def test_create_user_for_each_role(self):
        for role in (User.Role.TUTOR, User.Role.STUDENT, User.Role.PARENT):
            with self.subTest(role=role):
                user = User.objects.create_user(
                    email=f"{role.lower()}@example.com",
                    role=role,
                    password="Valid-password-123",
                )
                self.assertEqual(user.role, role)

    def test_create_superuser_sets_admin_permissions_and_role(self):
        user = User.objects.create_superuser(
            email="ADMIN@example.com",
            password="Valid-password-123",
        )

        self.assertEqual(user.email, "admin@example.com")
        self.assertEqual(user.role, User.Role.ADMIN)
        self.assertTrue(user.is_staff)
        self.assertTrue(user.is_superuser)

    def test_create_user_requires_email_and_role(self):
        with self.assertRaises(TypeError):
            User.objects.create_user(role=User.Role.STUDENT)
        with self.assertRaises(ValueError):
            User.objects.create_user(email="", role=User.Role.STUDENT)
        with self.assertRaises(TypeError):
            User.objects.create_user(email="student@example.com")
        with self.assertRaises(ValueError):
            User.objects.create_user(
                email="student@example.com",
                role="",
            )

    def test_create_user_rejects_admin_role(self):
        with self.assertRaises(ValueError):
            User.objects.create_user(
                email="admin@example.com",
                role=User.Role.ADMIN,
            )

    def test_email_uniqueness_is_case_insensitive(self):
        User.objects.create_user(
            email="Student@example.com",
            role=User.Role.STUDENT,
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.create_user(
                    email="STUDENT@EXAMPLE.COM",
                    role=User.Role.PARENT,
                )

    def test_email_is_lowercase_when_user_is_edited(self):
        user = User.objects.create_user(
            email="student@example.com",
            role=User.Role.STUDENT,
        )
        user.email = "STUDENT@EXAMPLE.COM"
        user.save()

        self.assertEqual(user.email, "student@example.com")
        self.assertEqual(User.objects.get(pk=user.pk).email, "student@example.com")

    def test_login_accepts_mixed_case_email(self):
        user = User.objects.create_user(
            email="student@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
        )

        authenticated_user = authenticate(
            username="StUdEnT@Example.COM",
            password="Valid-password-123",
        )

        self.assertEqual(authenticated_user, user)


class UserAdminTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            email="admin@example.com",
            password="Valid-password-123",
            first_name="Site",
            last_name="Admin",
        )
        self.client.force_login(self.admin)

    def test_add_page_loads_with_role_and_without_username(self):
        response = self.client.get(reverse("admin:accounts_user_add"))

        self.assertEqual(response.status_code, 200)
        self.assertIn("role", response.context["adminform"].form.fields)
        self.assertNotIn("username", response.context["adminform"].form.fields)

    def test_change_page_loads_with_role_and_without_username(self):
        response = self.client.get(
            reverse("admin:accounts_user_change", args=(self.admin.pk,))
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("role", response.context["adminform"].form.fields)
        self.assertNotIn("username", response.context["adminform"].form.fields)
