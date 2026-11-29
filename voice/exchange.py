"""Fetch reference rates; normalize every financial write to THB before preview."""

import asyncio
from dataclasses import dataclass, replace
from decimal import Decimal

import httpx

from .models import (
    Conversion,
    SUPPORTED_CURRENCIES,
    ValidationError,
    converted_amount,
    strict_json,
    validate_operations,
    validate_rate,
)


class ExchangeRateError(RuntimeError):
    pass


@dataclass(frozen=True)
class ExchangeRate:
    rate: Decimal
    date: str


class FrankfurterRates:
    """Only currency codes and a date leave the bot; no amounts or transcripts."""

    async def get(self, currency, occurred_at):
        if currency not in SUPPORTED_CURRENCIES[1:]:
            raise ExchangeRateError("Unsupported currency")
        try:
            async with (
                asyncio.timeout(12),
                httpx.AsyncClient(
                    timeout=httpx.Timeout(10, connect=5),
                    trust_env=False,
                    follow_redirects=False,
                ) as client,
                client.stream(
                    "GET",
                    f"https://api.frankfurter.dev/v2/rate/{currency}/THB",
                    params={"date": occurred_at},
                ) as response,
            ):
                response.raise_for_status()
                output = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=4096):
                    output.extend(chunk)
                    if len(output) > 16000:
                        raise ExchangeRateError("Exchange rate response too large")
            value = strict_json(output.decode("utf-8"))
            if not isinstance(value, dict) or set(value) != {"base", "quote", "date", "rate"}:
                raise ValidationError("Invalid exchange rate response")
            if value["base"] != currency or value["quote"] != "THB":
                raise ValidationError("Wrong currency pair")
            rate = value["rate"]
            if isinstance(rate, bool) or not isinstance(rate, (Decimal, int)):
                raise ValidationError("Invalid exchange rate")
            rate = Decimal(rate)
            validate_rate(rate, value["date"], occurred_at)
            return ExchangeRate(rate, value["date"])
        except (httpx.HTTPError, TimeoutError, ValueError, UnicodeError) as error:
            raise ExchangeRateError("Exchange rate unavailable or invalid") from error


class CurrencyConverter:
    def __init__(self, settings, rates=None):
        self.settings = settings
        self.rates = rates if rates is not None else FrankfurterRates()

    async def convert(self, operations):
        # Reuse one quote for each currency/date in a batch. The resulting amount
        # and quote are persisted together; confirmation never fetches a new rate.
        quotes = {}
        converted = []
        try:
            async with asyncio.timeout(30):
                for operation in operations:
                    if operation.is_write and operation.currency != "THB":
                        key = (operation.currency, operation.occurred_at)
                        if key not in quotes:
                            quotes[key] = await self.rates.get(*key)
                        quote = quotes[key]
                        conversion = Conversion(
                            operation.amount, operation.currency, quote.rate, quote.date
                        )
                        operation = replace(
                            operation,
                            amount=converted_amount(operation.amount, quote.rate),
                            currency="THB",
                            conversion=conversion,
                        )
                    converted.append(operation)
        except TimeoutError as error:
            raise ExchangeRateError("Exchange rate lookup timed out") from error
        # Enforce the THB limit after conversion, and validate the complete batch
        # before it can become confirmable, including the saved calculation.
        return validate_operations(
            [operation.to_dict() for operation in converted], self.settings, stored=True
        )
