from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class BaseInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")


class GetItemPriceInput(BaseInput):
    item_id: str = Field(min_length=1, max_length=100)
    pricebook_id: str | None = Field(default=None, max_length=100)

    @field_validator("pricebook_id", mode="before")
    @classmethod
    def blank_pricebook_to_none(cls, value):
        if value is None:
            return None
        value = str(value).strip()
        return value or None


class InvoiceIdInput(BaseInput):
    invoice_id: str = Field(min_length=1, max_length=100)


class CustomerIdInput(BaseInput):
    customer_id: str = Field(min_length=1, max_length=100)


class CustomerPaymentsInput(BaseInput):
    customer_id: str = Field(min_length=1, max_length=100)
    from_date: date | None = None
    to_date: date | None = None

    @model_validator(mode="after")
    def validate_date_range(self):
        if self.from_date and self.to_date and self.to_date < self.from_date:
            raise ValueError("to_date must be on or after from_date.")
        return self


class PreviewPaymentInput(BaseInput):
    customer_id: str = Field(min_length=1, max_length=100)
    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    payment_date: date
    bank_ref: str = Field(min_length=1, max_length=100)
    allow_remainder: bool = False


class RecordPaymentInput(BaseInput):
    preview_id: str = Field(min_length=10, max_length=256)
