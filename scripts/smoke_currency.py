"""Opt-in real Hermes + FX check; synthetic inputs, no Sheets or Telegram writes."""

import argparse
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from voice.exchange import CurrencyConverter
from voice.models import converted_amount, parse_result
from voice.providers import HermesBridge
from voice.service import VoiceService
from voice.settings import VoiceSettings
from voice.store import PendingStore


CASES = [
    (
        "mixed",
        "Добавь расходы: на магазин сто евро, на бензин двести малайзийских ринггитов, "
        "на медицину тысячу рублей и на магазин десять долларов.",
        {},
        [("100", "EUR"), ("200", "MYR"), ("1000", "RUB"), ("10", "USD")],
    ),
    ("default_thb", "Добавь расход на магазин сто", {}, [("100", "THB")]),
    (
        "dialog",
        "Пятьдесят евро",
        {"mode": "add", "category": "Супермаркет", "menu": "main"},
        [("50", "EUR")],
    ),
    ("historical", "Вчера потратил на бензин десять долларов", {}, [("10", "USD")]),
    ("unsupported", "Добавь расход на магазин сто сингапурских долларов", {}, None),
]


async def smoke(args):
    settings = replace(
        VoiceSettings(),
        bridge_command=tuple(json.loads(args.command)) if args.command else (),
        bridge_url=args.url or "",
        bridge_key_file=args.key_file,
        hermes_model=args.model,
    )
    bridge = HermesBridge(settings)
    converter = CurrencyConverter(settings)
    selected = [case for case in CASES if not args.case or case[0] == args.case]
    with tempfile.TemporaryDirectory(prefix="accounting-fx-smoke-") as temp:
        store = PendingStore(Path(temp) / "voice.sqlite3")
        for name, text, dialog, expected in selected:
            if args.audio:
                text = await bridge.transcribe(args.audio.read_bytes())
            operations, clarification = parse_result(
                await bridge.parse(text, dialog=dialog), settings
            )
            if expected is None:
                assert clarification and not operations, f"{name}: unsupported currency accepted"
                print(f"{name}: clarification OK", flush=True)
                continue
            assert clarification is None, f"{name}: unexpected clarification"
            assert [(op.amount, op.currency) for op in operations] == [
                (Decimal(amount), currency) for amount, currency in expected
            ], f"{name}: wrong original amount/currency"
            if name == "historical":
                yesterday = (
                    datetime.now(ZoneInfo(settings.timezone)).date() - timedelta(days=1)
                ).isoformat()
                assert operations[0].occurred_at == yesterday, "Wrong expense date"
            normalized = await converter.convert(operations)
            assert all(op.currency == "THB" for op in normalized)
            for original, result in zip(operations, normalized):
                if original.currency == "THB":
                    assert original == result
                else:
                    assert result.conversion.original_amount == original.amount
                    assert result.amount == converted_amount(
                        original.amount, result.conversion.rate
                    )
            batch, _ = store.reserve(name, 42, 10)
            store.pending(batch["id"], text, normalized)
            writes = []
            restarted = PendingStore(store.path)
            restarted.recover()
            service = VoiceService(restarted, settings, writes.append)
            assert service.confirm(batch["id"], 42, 10)["status"] == "completed"
            service.confirm(batch["id"], 42, 10)
            assert writes == normalized, "Confirmation changed/repeated the amounts"
            print(f"{name}: parse + FX + persisted THB + confirmation OK", flush=True)
    print("Production financial writes: 0; Telegram messages: 0", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--command", default=os.getenv("VOICE_BRIDGE_COMMAND"))
    parser.add_argument("--url", default=os.getenv("VOICE_BRIDGE_URL"))
    parser.add_argument("--key-file", type=Path, default=os.getenv("VOICE_BRIDGE_KEY_FILE"))
    parser.add_argument("--model", default=os.getenv("HERMES_MODEL", ""))
    parser.add_argument("--case", choices=[case[0] for case in CASES])
    parser.add_argument("--audio", type=Path, help="Synthetic audio for one selected case")
    args = parser.parse_args()
    if bool(args.command) == bool(args.url) or (args.url and not args.key_file):
        parser.error("Choose --command or --url with --key-file")
    if args.audio and not args.case:
        parser.error("Choose one --case when using --audio")
    asyncio.run(smoke(args))
