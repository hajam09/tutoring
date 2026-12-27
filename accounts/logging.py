import logging
import re


class RedactSensitiveDataFilter:
    sensitive_paths = re.compile(
        r"(/accounts/(?:verify|reset|child/setup)/)[^\s/?]+"
        r"(?:/[^\s/?]+)?",
        re.IGNORECASE,
    )
    email_addresses = re.compile(
        r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b",
        re.IGNORECASE,
    )

    def filter(self, record):
        message = record.getMessage()
        message = self.sensitive_paths.sub(r"\1[redacted]", message)
        message = self.email_addresses.sub("[redacted email]", message)
        record.msg = message
        record.args = ()
        if record.exc_info:
            exception_text = logging.Formatter().formatException(record.exc_info)
            exception_text = self.email_addresses.sub(
                "[redacted email]",
                self.sensitive_paths.sub(r"\1[redacted]", exception_text),
            )
            record.exc_text = exception_text
            record.exc_info = None
        if record.exc_text:
            record.exc_text = self.email_addresses.sub(
                "[redacted email]",
                self.sensitive_paths.sub(r"\1[redacted]", record.exc_text),
            )
        if record.stack_info:
            record.stack_info = self.email_addresses.sub(
                "[redacted email]",
                self.sensitive_paths.sub(r"\1[redacted]", record.stack_info),
            )
        if hasattr(record, "request"):
            record.request = None
        return True
