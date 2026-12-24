from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin


class VerifiedEmailRequiredMixin(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return self.request.user.is_email_verified
