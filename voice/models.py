import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from catalog import ACTION_LABELS, CATEGORY_LABELS, NAVIGATION_ACTIONS, WRITE_ACTIONS

SUPPORTED_CURRENCIES = ("THB", "EUR", "RUB", "USD", "MYR")
RATE_SOURCE = "Frankfurter"
MAX_RATE_AGE_DAYS = 14


class ValidationError(ValueError):
    pass


def money_amount(value, *, stored=False, maximum=None):
    if isinstance(value, bool) or not isinstance(
        value, (int, Decimal, str) if stored else (int, Decimal)
    ):
        raise ValidationError("Amount must be numeric")
    try:
        amount = Decimal(value)
        if (
            not amount.is_finite()
            or amount <= 0
            or (maximum is not None and amount > maximum)
            or amount != amount.quantize(Decimal("0.01"))
        ):
            raise ValidationError("Invalid amount")
    except (InvalidOperation, ValueError) as error:
        raise ValidationError("Invalid amount") from error
    return amount


def validate_rate(rate, rate_date, occurred_at):
    if not isinstance(rate, Decimal) or not rate.is_finite() or not 0 < rate <= 1_000_000:
        raise ValidationError("Invalid exchange rate")
    # Bound precision and display length, including values such as 1e-999999.
    if rate.as_tuple().exponent < -12:
        raise ValidationError("Invalid exchange rate precision")
    try:
        observed = date.fromisoformat(rate_date)
        requested = date.fromisoformat(occurred_at)
    except (TypeError, ValueError) as error:
        raise ValidationError("Invalid exchange rate date") from error
    if (
        rate_date != observed.isoformat()
        or not 0 <= (requested - observed).days <= MAX_RATE_AGE_DAYS
    ):
        raise ValidationError("Exchange rate outside requested date range")


def converted_amount(amount, rate):
    try:
        return (amount * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation as error:
        raise ValidationError("Invalid converted amount") from error


@dataclass(frozen=True)
class Conversion:
    original_amount: Decimal
    original_currency: str
    rate: Decimal
    rate_date: str
    rate_source: str = RATE_SOURCE

    def to_dict(self):
        return {
            **self.__dict__,
            "original_amount": str(self.original_amount),
            "rate": str(self.rate),
        }

    @classmethod
    def from_dict(cls, value, amount, occurred_at):
        if not isinstance(value, dict) or set(value) != {
            "original_amount",
            "original_currency",
            "rate",
            "rate_date",
            "rate_source",
        }:
            raise ValidationError("Invalid conversion fields")
        if value["original_currency"] not in SUPPORTED_CURRENCIES[1:]:
            raise ValidationError("Unsupported original currency")
        original = money_amount(value["original_amount"], stored=True)
        if not isinstance(value["rate"], str):
            raise ValidationError("Invalid stored exchange rate")
        try:
            rate = Decimal(value["rate"])
        except InvalidOperation as error:
            raise ValidationError("Invalid exchange rate") from error
        validate_rate(rate, value["rate_date"], occurred_at)
        if value["rate_source"] != RATE_SOURCE or converted_amount(original, rate) != amount:
            raise ValidationError("Conversion does not match THB amount")
        return cls(original, value["original_currency"], rate, value["rate_date"])

    def describe(self):
        return (
            f"{self.original_amount:,.2f} {self.original_currency}; "
            f"1 {self.original_currency} = {self.rate:f} THB; "
            f"курс {self.rate_date}, {self.rate_source}"
        )


@dataclass(frozen=True)
class Operation:
    action: str
    amount: Decimal | None
    currency: str
    category_id: str | None
    occurred_at: str
    conversion: Conversion | None = None

    def to_dict(self):
        result = {
            "action": self.action,
            "amount": str(self.amount) if self.amount is not None else None,
            "currency": self.currency,
            "category_id": self.category_id,
            "occurred_at": self.occurred_at,
        }
        if self.conversion is not None:
            result["conversion"] = self.conversion.to_dict()
        return result

    @property
    def is_write(self):
        return self.action in WRITE_ACTIONS

    def describe(self):
        category = f" — {CATEGORY_LABELS[self.category_id]}" if self.category_id else ""
        if not self.is_write:
            period = f" ({self.occurred_at[:7]})" if self.action == "report" else ""
            return f"{ACTION_LABELS[self.action]}{category}{period}"
        detail = f"\n   Исходно: {self.conversion.describe()}" if self.conversion else ""
        return f"{ACTION_LABELS[self.action]}{category} — {self.amount:,.2f} {self.currency} ({self.occurred_at}){detail}"


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError("Duplicate JSON key")
        result[key] = value
    return result


def strict_json(text):
    def reject(_):
        raise ValidationError("Non-finite JSON number")

    try:
        return json.loads(
            text, parse_float=Decimal, parse_constant=reject, object_pairs_hook=_unique_object
        )
    except (ValueError, TypeError) as error:
        raise ValidationError("Invalid JSON") from error


def validate_operations(items, settings, now=None, stored=False):
    if settings.currency != "THB":
        raise ValidationError("The accounting currency must be THB")
    if not isinstance(items, list) or not 1 <= len(items) <= settings.max_operations:
        raise ValidationError("Invalid operation count")
    today = (
        (now or datetime.now(ZoneInfo(settings.timezone)))
        .astimezone(ZoneInfo(settings.timezone))
        .date()
    )
    operations = []
    for item in items:
        fields = {
            "action",
            "amount",
            "currency",
            "category_id",
            "occurred_at",
        }
        if not isinstance(item, dict) or (
            set(item) != fields and not (stored and set(item) == fields | {"conversion"})
        ):
            raise ValidationError("Invalid operation fields")
        action, category = item["action"], item["category_id"]
        if not isinstance(action, str) or action not in ACTION_LABELS:
            raise ValidationError("Unknown action")
        if action in ("expense_add", "expense_sub"):
            if not isinstance(category, str) or category not in CATEGORY_LABELS:
                raise ValidationError("Unknown category")
        elif action in ("expense_add_prompt", "expense_sub_prompt"):
            if category is not None and (
                not isinstance(category, str) or category not in CATEGORY_LABELS
            ):
                raise ValidationError("Unknown category")
        elif category is not None:
            raise ValidationError("This action does not have a category")
        currency = item["currency"]
        if currency is None and action not in WRITE_ACTIONS:
            currency = settings.currency
        currencies = SUPPORTED_CURRENCIES if not stored and action in WRITE_ACTIONS else ("THB",)
        if not isinstance(currency, str) or currency not in currencies:
            raise ValidationError("Unsupported currency")
        amount = item["amount"]
        if action in WRITE_ACTIONS:
            amount = money_amount(
                amount, stored=stored, maximum=settings.max_amount if currency == "THB" else None
            )
        elif amount is not None:
            raise ValidationError("Read and menu commands must have amount=null")
        raw_date = item["occurred_at"]
        if raw_date is None:
            date = today
        else:
            try:
                if not isinstance(raw_date, str):
                    raise ValueError("Invalid date type")
                dt = datetime.fromisoformat(raw_date)
                date = dt.astimezone(ZoneInfo(settings.timezone)).date() if dt.tzinfo else dt.date()
            except ValueError as error:
                raise ValidationError("Invalid date") from error
        if not today - timedelta(days=366) <= date <= today:
            raise ValidationError("Date outside supported range")
        # Personal budgets store a current balance, not a historical ledger.
        if action not in ("expense_add", "expense_sub", "report") and date != today:
            raise ValidationError("Historical dates are supported only for expenses and reports")
        conversion = None
        if "conversion" in item:
            if action not in WRITE_ACTIONS:
                raise ValidationError("Only writes can have a conversion")
            conversion = Conversion.from_dict(item["conversion"], amount, date.isoformat())
        operations.append(
            Operation(action, amount, currency, category, date.isoformat(), conversion)
        )
    if len(operations) > 1 and any(op.action in NAVIGATION_ACTIONS for op in operations):
        raise ValidationError("A menu/prompt command must be sent separately")
    return operations


def parse_result(text, settings, now=None):
    if not isinstance(text, str) or len(text) > 20000:
        raise ValidationError("Response too large")
    data = strict_json(text)
    if not isinstance(data, dict) or set(data) != {"operations", "clarification"}:
        raise ValidationError("Invalid result fields")
    clarification = data["clarification"]
    if clarification is not None:
        if (
            not isinstance(clarification, str)
            or not clarification.strip()
            or len(clarification) > 400
            or data["operations"] != []
        ):
            raise ValidationError("Invalid clarification")
        return [], clarification
    return validate_operations(data["operations"], settings, now), None
