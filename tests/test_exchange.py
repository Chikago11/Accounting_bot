import json
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import httpx

from voice.exchange import CurrencyConverter, ExchangeRate, ExchangeRateError, FrankfurterRates
from voice.models import Conversion, ValidationError, parse_result, validate_operations
from voice.settings import VoiceSettings
from tests.test_voice import item, response


class ExchangeProviderTests(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, payload=None, *, status=200, raw=None, error=None):
        def handler(request):
            self.assertEqual(request.url.path, "/v2/rate/RUB/THB")
            self.assertEqual(dict(request.url.params), {"date": "2026-11-29"})
            if error:
                raise error
            if raw is not None:
                return httpx.Response(status, content=raw)
            return httpx.Response(status, json=payload)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch("voice.exchange.httpx.AsyncClient", return_value=client):
            return await FrankfurterRates().get("RUB", "2026-11-29")

    async def test_historical_rate_preserves_decimal_and_publication_date(self):
        quote = await self.fetch(
            raw=b'{"base":"RUB","quote":"THB","date":"2026-11-27","rate":0.41355}'
        )
        self.assertEqual(quote, ExchangeRate(Decimal("0.41355"), "2026-11-27"))

    async def test_invalid_quotes_fail_closed(self):
        good = {"base": "RUB", "quote": "THB", "date": "2026-11-29", "rate": 0.41}
        for changes in (
            {"base": "USD"},
            {"quote": "EUR"},
            {"rate": 0},
            {"rate": -1},
            {"rate": True},
            {"rate": "0.41"},
            {"rate": None},
            {"rate": 1e-99},
            {"rate": 1e99},
            {"date": "2026-11-30"},
            {"date": "2026-11-14"},
            {"date": None},
            {"date": "yesterday"},
            {"date": "20261129"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ExchangeRateError):
                await self.fetch(good | changes)
        for payload in ([], {}, None):
            with self.subTest(payload=payload), self.assertRaises(ExchangeRateError):
                await self.fetch(payload)

    async def test_network_http_and_malformed_responses_fail_closed(self):
        for status in (302, 404, 429, 500):
            with self.subTest(status=status), self.assertRaises(ExchangeRateError):
                await self.fetch({}, status=status)
        for raw in (
            b"not json",
            b"\xff",
            b"x" * 16001,
            b'{"base":"RUB","quote":"THB","date":"2026-11-29","rate":NaN}',
            b'{"base":"RUB","quote":"THB","date":"2026-11-29","rate":1,"rate":2}',
        ):
            with self.subTest(raw=raw[:80]), self.assertRaises(ExchangeRateError):
                await self.fetch(raw=raw)
        with self.assertRaises(ExchangeRateError):
            await self.fetch(error=httpx.ReadTimeout("synthetic timeout"))


class CurrencyConversionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = VoiceSettings()
        self.today = datetime.now(ZoneInfo(self.settings.timezone)).date()
        self.rates = AsyncMock()
        self.converter = CurrencyConverter(self.settings, self.rates)

    def operations(self, *items):
        return parse_result(response(list(items)), self.settings)[0]

    async def test_mixed_currencies_and_actions_all_become_thb(self):
        rates = {"EUR": "37.281", "RUB": "0.4135", "USD": "33.989", "MYR": "8.2534"}

        async def get(currency, occurred_at):
            return ExchangeRate(Decimal(rates[currency]), occurred_at)

        self.rates.get.side_effect = get
        operations = self.operations(
            item(amount=100, currency="EUR"),
            item(amount=1000, currency="RUB"),
            item(action="max_add", category_id=None, amount=10, currency="USD"),
            item(action="expense_sub", amount=10, currency="MYR"),
            item(action="andrei_sub", category_id=None, amount=50),
            item(action="max_show", amount=None, category_id=None),
        )
        converted = await self.converter.convert(operations)
        self.assertEqual(
            [op.amount for op in converted],
            [Decimal(x) for x in ("3728.10", "413.50", "339.89", "82.53", "50")] + [None],
        )
        self.assertTrue(all(op.currency == "THB" for op in converted))
        self.assertEqual([op.action for op in converted], [op.action for op in operations])
        self.assertEqual(converted[0].conversion.original_amount, Decimal(100))
        self.assertEqual(converted[0].conversion.original_currency, "EUR")
        self.assertIsNone(converted[4].conversion)
        self.assertIsNone(converted[5].conversion)
        self.assertEqual(self.rates.get.await_count, 4)
        self.assertEqual(operations[0].currency, "EUR")

    async def test_thb_and_read_only_batches_work_without_network(self):
        self.rates.get.side_effect = AssertionError("THB must not fetch a rate")
        operations = self.operations(item(), item(action="report", amount=None, category_id=None))
        self.assertEqual(await self.converter.convert(operations), operations)
        self.rates.get.assert_not_awaited()

    async def test_one_quote_per_currency_and_date_and_half_up_rounding(self):
        yesterday = (self.today - timedelta(days=1)).isoformat()
        self.rates.get.side_effect = lambda currency, day: ExchangeRate(Decimal("1.005"), day)
        converted = await self.converter.convert(
            self.operations(
                item(amount=1, currency="USD"),
                item(amount=1, currency="USD", category_id="fuel"),
                item(amount=1, currency="USD", occurred_at=yesterday),
            )
        )
        self.assertEqual([op.amount for op in converted], [Decimal("1.01")] * 3)
        self.assertEqual(self.rates.get.await_count, 2)
        self.rates.get.assert_any_await("USD", yesterday)

    async def test_limits_apply_to_thb_after_conversion(self):
        self.converter.settings = replace(self.settings, max_amount=Decimal("100"))
        self.rates.get.return_value = ExchangeRate(Decimal("0.4"), self.today.isoformat())
        result = await self.converter.convert(self.operations(item(amount=200, currency="RUB")))
        self.assertEqual(result[0].amount, Decimal("80.00"))
        for amount in (0.01, 251):
            with self.subTest(amount=amount), self.assertRaises(ValidationError):
                await self.converter.convert(self.operations(item(amount=amount, currency="RUB")))

    async def test_foreign_input_can_exceed_thb_limit_before_conversion(self):
        self.rates.get.return_value = ExchangeRate(Decimal("0.4"), self.today.isoformat())
        result = await self.converter.convert(
            self.operations(item(amount=20_000_000, currency="RUB"))
        )
        self.assertEqual(result[0].amount, Decimal("8000000.00"))

    async def test_saved_snapshot_round_trip_and_no_second_conversion(self):
        self.rates.get.return_value = ExchangeRate(Decimal("33.989"), self.today.isoformat())
        converted = await self.converter.convert(self.operations(item(amount=10, currency="USD")))
        stored = json.loads(json.dumps([op.to_dict() for op in converted]))
        self.assertEqual(validate_operations(stored, self.settings, stored=True), converted)
        self.rates.get.reset_mock(side_effect=True)
        self.rates.get.side_effect = AssertionError("Saved amounts must not be reconverted")
        self.assertEqual(await self.converter.convert(converted), converted)
        self.rates.get.assert_not_awaited()
        self.assertIn("339.89 THB", converted[0].describe())
        self.assertIn("10.00 USD", converted[0].describe())
        self.assertIn("33.989 THB", converted[0].describe())

    async def test_tampered_audit_data_is_rejected(self):
        self.rates.get.return_value = ExchangeRate(Decimal("33.989"), self.today.isoformat())
        converted = await self.converter.convert(self.operations(item(amount=10, currency="USD")))
        stored = converted[0].to_dict()
        for changes in (
            {"original_amount": "11"},
            {"original_amount": "NaN"},
            {"original_currency": "THB"},
            {"original_currency": []},
            {"rate": "0"},
            {"rate": "NaN"},
            {"rate": "34"},
            {"rate": True},
            {"rate_date": (self.today + timedelta(days=1)).isoformat()},
            {"rate_source": "model"},
            {"extra": 1},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                validate_operations(
                    [stored | {"conversion": stored["conversion"] | changes}],
                    self.settings,
                    stored=True,
                )
        for changes in ({"amount": "340"}, {"currency": "USD"}, {"conversion": None}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                validate_operations([stored | changes], self.settings, stored=True)

    async def test_parser_cannot_supply_rates_or_converted_metadata(self):
        conversion = Conversion(Decimal(10), "USD", Decimal(34), self.today.isoformat()).to_dict()
        with self.assertRaises(ValidationError):
            self.operations(item(amount=340, conversion=conversion))
        # Old five-field THB packages remain valid without a database migration.
        original = self.operations(item())[0]
        self.assertEqual(
            validate_operations([original.to_dict()], self.settings, stored=True), [original]
        )
        with self.assertRaises(ValidationError):
            validate_operations([item(currency="USD")], self.settings, stored=True)
