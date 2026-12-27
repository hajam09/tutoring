from django.core.mail.backends.console import EmailBackend as ConsoleEmailBackend


class RedactedConsoleEmailBackend(ConsoleEmailBackend):
    def write_message(self, message):
        self.stream.write(
            f"Development email suppressed ({len(message.to)} recipient(s)).\n"
        )
