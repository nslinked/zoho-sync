class AppError(Exception):
    """Base class for expected application errors."""

    code = "app_error"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class ServiceUnavailableError(AppError):
    code = "service_unavailable"


class ValidationAppError(AppError):
    code = "validation_error"


class NotFoundError(AppError):
    code = "not_found"


class ZohoError(AppError):
    code = "zoho_api_error"

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        zoho_code=None,
        ambiguous: bool = False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.zoho_code = zoho_code
        self.ambiguous = ambiguous


class ZohoDailyLimitError(ZohoError):
    code = "zoho_daily_limit"


class ZohoWriteError(AppError):
    code = "zoho_write_failed"


class DuplicatePaymentError(AppError):
    code = "duplicate_payment"


class DuplicatePreviewError(AppError):
    code = "duplicate_preview"


class RemainderError(AppError):
    code = "unapplied_remainder"


class NoOpenInvoicesError(AppError):
    code = "no_open_invoices"


class PreviewNotFoundError(AppError):
    code = "preview_not_found"


class PreviewExpiredError(AppError):
    code = "preview_expired"


class PreviewAlreadyUsedError(AppError):
    code = "preview_already_used"


class PreviewInUseError(AppError):
    code = "preview_in_progress"


class PreviewFailedError(AppError):
    code = "preview_failed"


class PreviewInvalidError(AppError):
    code = "preview_invalid"


class StalePreviewError(AppError):
    code = "stale_preview"


class AuthError(Exception):
    pass
