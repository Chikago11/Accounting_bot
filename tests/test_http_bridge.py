import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestServer
import httpx

from scripts.hermes_voice_bridge import session_usage
from scripts.hermes_voice_server import (
    MAX_BODY,
    create_app,
    record_usage,
    run_worker,
    stop_server,
)
from voice.providers import HermesBridge, ProviderError
from voice.settings import VoiceSettings

KEY = "synthetic-test-key-" * 3
MODEL = "gpt-5.6-luna"
PAYLOAD = {"mode": "parse", "instruction": "parse", "context": {}, "timeout": 5, "model": MODEL}
RESULT = {"ok": True, "result": "synthetic result", "model": MODEL}
USAGE = {
    "input_tokens": 500,
    "output_tokens": 50,
    "cache_read_tokens": 100,
    "reasoning_tokens": 20,
    "total_tokens": 550,
    "cost_status": "included",
}
AUDIO = {"mode": "transcribe", "audio": "YQ==", "max_duration": 1, "timeout": 5}


def usage_rows(db):
    if not db.exists():
        return []
    with sqlite3.connect(db) as connection:
        connection.row_factory = sqlite3.Row
        rows = [dict(row) for row in connection.execute("SELECT * FROM daily_usage")]
    connection.close()
    return rows


class HttpSettingsTests(unittest.TestCase):
    def test_stale_pid_file_cannot_stop_an_unrelated_process(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "server.pid"
            pid_file.write_text(str(os.getpid()))
            with patch("scripts.hermes_voice_server.PID_FILE", pid_file), patch("os.kill") as kill:
                stop_server()
                kill.assert_not_called()

    def test_http_transport_and_ambiguous_configuration(self):
        env = {
            "VOICE_INPUT_ENABLED": "true",
            "VOICE_BRIDGE_URL": "http://hermes:8646/voice",
            "VOICE_BRIDGE_KEY_FILE": "/run/secrets/bridge-key",
            "VOICE_BRIDGE_COMMAND": "",
        }
        with patch.dict(os.environ, env, clear=True):
            settings = VoiceSettings.from_env()
            self.assertEqual(settings.bridge_url, env["VOICE_BRIDGE_URL"])
            self.assertFalse(settings.bridge_command)
            os.environ["VOICE_BRIDGE_COMMAND"] = '["docker"]'
            with self.assertRaises(ValueError):
                VoiceSettings.from_env()

    def test_endpoint_cannot_embed_credentials_or_use_other_protocols(self):
        env = {"VOICE_INPUT_ENABLED": "true", "VOICE_BRIDGE_KEY_FILE": "/key"}
        for url in (
            "file:///key",
            "http://user:password@host/voice",
            "http:///voice",
            "http://host/voice?key=x",
        ):
            with (
                self.subTest(url=url),
                patch.dict(os.environ, env | {"VOICE_BRIDGE_URL": url}, clear=True),
            ):
                with self.assertRaises(ValueError):
                    VoiceSettings.from_env()


class HttpBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.key_file = Path(self.temp.name) / "key"
        self.key_file.write_text(KEY)
        self.runner = AsyncMock(return_value=RESULT)
        self.usage_db = Path(self.temp.name) / "usage.db"
        self.server = TestServer(create_app(KEY, MODEL, self.runner, self.usage_db))
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.url = str(self.server.make_url("/voice"))
        self.bridge = HermesBridge(
            replace(VoiceSettings(), bridge_url=self.url, bridge_key_file=self.key_file, timeout=5)
        )

    async def post(self, payload, key=KEY):
        async with httpx.AsyncClient(trust_env=False) as client:
            return await client.post(
                self.url, headers={"Authorization": f"Bearer {key}"}, json=payload
            )

    async def test_authenticated_client_passes_json_to_fixed_worker(self):
        self.assertEqual(await self.bridge.call(PAYLOAD), RESULT)
        self.runner.assert_awaited_once_with(PAYLOAD)
        self.runner.reset_mock()
        self.assertEqual((await self.post(PAYLOAD, key="wrong")).status_code, 401)
        self.runner.assert_not_awaited()

    async def test_both_modes_and_rejection_of_arbitrary_commands(self):
        audio = AUDIO
        self.assertEqual((await self.post(audio)).status_code, 200)
        self.runner.reset_mock()
        for payload in (
            PAYLOAD | {"command": "do not execute"},
            PAYLOAD | {"model": "gpt-5.6-sol"},
            PAYLOAD | {"timeout": 301},
            PAYLOAD | {"timeout": True},
            PAYLOAD | {"mode": "shell"},
            audio | {"path": "/etc/passwd"},
            audio | {"max_duration": 121},
        ):
            with self.subTest(payload=payload):
                self.assertEqual((await self.post(payload)).status_code, 400)
        self.runner.assert_not_awaited()

    async def test_oversized_request_is_rejected_before_worker(self):
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(
                self.url,
                headers={"Authorization": f"Bearer {KEY}"},
                content=b"x" * (MAX_BODY + 1),
            )
        self.assertEqual(response.status_code, 413)
        self.runner.assert_not_awaited()

    async def test_worker_errors_are_not_exposed(self):
        self.runner.side_effect = RuntimeError("fake confidential provider detail")
        response = await self.post(PAYLOAD)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json(), {"ok": False, "error": "bridge_failed"})

    async def test_client_rejects_large_and_invalid_responses(self):
        for result in ({"ok": False}, [], RESULT | {"result": "x" * 30001}):
            self.runner.return_value = result
            with self.subTest(result_type=type(result).__name__), self.assertRaises(ProviderError):
                await self.bridge.call(PAYLOAD)

    async def test_second_request_is_rejected_while_worker_is_busy(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow(_):
            entered.set()
            await release.wait()
            return RESULT

        self.runner.side_effect = slow
        first = asyncio.create_task(self.bridge.call(PAYLOAD))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            self.assertEqual((await self.post(PAYLOAD)).status_code, 429)
        finally:
            release.set()
            await first

    async def test_client_cancellation_stops_server_work(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def slow(_):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.runner.side_effect = slow
        task = asyncio.create_task(self.bridge.call(PAYLOAD))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(cancelled.wait(), 2)

    async def test_parse_usage_is_summed_per_day_and_hidden_from_bot(self):
        self.runner.return_value = RESULT | {"usage": USAGE}
        self.assertEqual(await self.bridge.call(PAYLOAD), RESULT)
        response = await self.post(PAYLOAD)
        self.assertEqual(response.json(), RESULT)
        [row] = usage_rows(self.usage_db)
        self.assertEqual(
            {k: row[k] for k in ("stage", "model", "cost_kind", "calls", "unknown_calls")},
            {
                "stage": "parse",
                "model": MODEL,
                "cost_kind": "subscription",
                "calls": 2,
                "unknown_calls": 0,
            },
        )
        for field in ("input_tokens", "output_tokens", "cache_read_tokens", "total_tokens"):
            self.assertEqual(row[field], 2 * USAGE[field])
        self.assertEqual(row["reasoning_tokens"], 40)
        self.assertEqual(row["cost_usd"], 0)

    async def test_parse_without_usage_counts_unknown_call(self):
        for result in (RESULT | {"usage": None}, RESULT):
            self.runner.return_value = result
            self.assertEqual(await self.bridge.call(PAYLOAD), RESULT)
        [row] = usage_rows(self.usage_db)
        self.assertEqual((row["cost_kind"], row["calls"], row["unknown_calls"]), ("unknown", 2, 2))
        self.assertEqual(row["total_tokens"], 0)

    async def test_transcribe_and_rejected_requests_record_nothing(self):
        self.runner.return_value = {"ok": True, "transcript": "text", "usage": USAGE}
        response = await self.post(AUDIO)
        self.assertEqual(response.json(), {"ok": True, "transcript": "text"})
        self.runner.side_effect = RuntimeError("stt failed")
        self.assertEqual((await self.post(AUDIO)).status_code, 502)
        self.assertEqual((await self.post(PAYLOAD | {"mode": "shell"})).status_code, 400)
        self.assertEqual(usage_rows(self.usage_db), [])

    async def test_failed_parse_counts_unknown_call(self):
        self.runner.side_effect = RuntimeError("provider failed")
        response = await self.post(PAYLOAD)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json(), {"ok": False, "error": "bridge_failed"})
        [row] = usage_rows(self.usage_db)
        self.assertEqual(
            (row["model"], row["cost_kind"], row["calls"], row["unknown_calls"]),
            (MODEL, "unknown", 1, 1),
        )

    async def test_broken_usage_database_keeps_failed_parse_response(self):
        self.usage_db.mkdir()
        self.runner.side_effect = RuntimeError("provider failed")
        response = await self.post(PAYLOAD)
        self.assertEqual(response.json(), {"ok": False, "error": "bridge_failed"})

    async def test_broken_usage_database_does_not_break_voice_command(self):
        self.usage_db.mkdir()
        self.runner.return_value = RESULT | {"usage": USAGE}
        self.assertEqual(await self.bridge.call(PAYLOAD), RESULT)


class UsageAccountingTests(unittest.TestCase):
    def test_day_boundary_follows_bangkok_time(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "usage.db"
            # 16:59 UTC is still Dec 10 in Bangkok, 17:00 UTC is already Dec 11.
            record_usage(db, MODEL, USAGE, datetime(2026, 12, 10, 16, 59, tzinfo=timezone.utc))
            record_usage(db, MODEL, USAGE, datetime(2026, 12, 10, 17, 0, tzinfo=timezone.utc))
            rows = sorted(usage_rows(db), key=lambda row: row["date"])
            self.assertEqual([row["date"] for row in rows], ["2026-12-10", "2026-12-11"])
            self.assertEqual(rows[1]["updated_at"], "2026-12-11T00:00:00+07:00")

    def test_worker_reads_hermes_session_counters(self):
        class Agent:
            session_input_tokens = 500
            session_output_tokens = 50
            session_cache_read_tokens = 100
            session_reasoning_tokens = 20
            session_total_tokens = 550
            session_cost_status = "included"

        self.assertEqual(session_usage(Agent()), USAGE)
        Agent.session_total_tokens = 0
        self.assertIsNone(session_usage(Agent()))
        del Agent.session_cost_status
        self.assertIsNone(session_usage(Agent()))


class LegacyBridgeContractTests(unittest.TestCase):
    def test_legacy_supervisor_strips_usage(self):
        bridge = Path(__file__).parents[1] / "scripts" / "hermes_voice_bridge.py"
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "bridge.py"
            fake.write_text(
                bridge.read_text().replace(
                    "def worker(request, temp):",
                    "def worker(request, temp):\n"
                    f"    print(json.dumps({{**{RESULT!r}, 'usage': {USAGE!r}}}))\n"
                    "    return\n"
                    "\n\ndef unused(request, temp):",
                )
            )
            output = subprocess.run(
                [sys.executable, str(fake)],
                input=json.dumps(PAYLOAD).encode(),
                capture_output=True,
                check=True,
                timeout=20,
            ).stdout
        self.assertEqual(json.loads(output), RESULT)


class WorkerCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_kills_worker_and_child_and_removes_audio_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            info = Path(directory) / "processes.json"
            worker = Path(directory) / "worker.py"
            worker.write_text(
                "import json,os,pathlib,subprocess,sys,time\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                f"pathlib.Path({str(info)!r}).write_text(json.dumps({{'pid':os.getpid(), 'child':child.pid, 'temp':sys.argv[2]}}))\n"
                "time.sleep(30)\n"
            )
            task = asyncio.create_task(run_worker(PAYLOAD, worker))
            try:
                for _ in range(200):
                    if info.exists():
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(info.exists())
                processes = json.loads(info.read_text())
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertFalse(Path(processes["temp"]).exists())
            for pid in (processes["pid"], processes["child"]):
                path = Path(f"/proc/{pid}/status")
                if path.exists():
                    self.assertIn("State:\tZ", path.read_text())
