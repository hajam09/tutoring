from django import forms
from django.test import SimpleTestCase
from django.template import engines


class SharedFormFieldsTemplateTests(SimpleTestCase):
    def test_field_errors_are_linked_to_invalid_controls(self):
        class ContactForm(forms.Form):
            email = forms.EmailField(help_text="Use the address for your account.")
            confirm = forms.BooleanField(label="I confirm")

        form = ContactForm(data={"email": "not-an-email"})
        self.assertFalse(form.is_valid())

        template = engines["django"].from_string(
            '{% include "shared/form_fields.html" with form=form %}'
        )
        rendered = template.render({"form": form})

        self.assertIn('aria-invalid="true"', rendered)
        self.assertIn(
            'aria-describedby="id_email_help id_email_errors"',
            rendered,
        )
        self.assertIn('id="id_email_errors"', rendered)
        self.assertIn("Enter a valid email address.", rendered)
        self.assertIn("Use the address for your account.", rendered)
        self.assertIn('class="form-check-input"', rendered)
