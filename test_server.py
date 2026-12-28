import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from astral.sun import sunrise, sunset

import dev_watch
import server as server_module
from server import (
    MAX_DISTRIBUTION_POINTS,
    Controller,
    Schedule,
    TailscaleServe,
    _matching_orphaned_tailscale_pids,
    make_app,
    tailscale_binary,
    tailscale_hostname,
    tailscale_url,
    valid_port,
)

CONFIG = {
    "strip_host": "127.0.0.1",
    "latitude": 41.8781,
    "longitude": -87.6298,
    "timezone": "America/Chicago",
    "lights": {
        "1": {"name": "Roofline", "on_start": True},
        "2": {"name": "Porch", "on_start": False},
    },
}


class Outlet:
    def __init__(self, on):
        self.is_on = on

    async def turn_on(self):
        self.is_on = True

    async def turn_off(self):
        self.is_on = False


class Strip:
    model = "HS300"

    def __init__(self, host="127.0.0.1", alias=None):
        self.host = host
        self.alias = alias
        self.children = [Outlet(True) for _ in range(6)]
        self.offline = False
        self.closed = False

    async def update(self, *, update_children):
        if self.offline:
            raise OSError("Strip went offline")

    async def disconnect(self):
        self.closed = True


class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_hosts(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = Controller(CONFIG, Path(directory) / "state.json")
            app = make_app(controller, "lights-host.tail1234.ts.net", 8443)
            async with TestClient(TestServer(app)) as client:
                for host, expected in (
                    ("lights-host.tail1234.ts.net:8443", 200),
                    ("Lights-Host.Tail1234.TS.NET.:8443", 200),
                    ("localhost:8080", 200),
                    ("127.0.0.1:8080", 200),
                    ("192.168.1.10:8080", 400),
                    ("lights-host.local:8080", 400),
                    ("other-node.tail1234.ts.net:8443", 400),
                    ("example.com:8080", 400),
                ):
                    with self.subTest(host=host):
                        async with client.get("/", headers={"Host": host}) as response:
                            self.assertEqual(response.status, expected)
                            if expected == 400:
                                body = await response.text()
                                self.assertIn("https://lights-host.tail1234.ts.net:8443", body)

            local_only = make_app(controller)
            async with TestClient(TestServer(local_only)) as client:
                for host, expected in (
                    ("localhost:8080", 200),
                    ("127.0.0.1:8080", 200),
                    ("lights-host.tail1234.ts.net:8443", 400),
                ):
                    with self.subTest(local_only_host=host):
                        async with client.get("/", headers={"Host": host}) as response:
                            self.assertEqual(response.status, expected)
                            self.assertEqual(response.headers.get("X-Content-Type-Options"), "nosniff")
                            self.assertEqual(response.headers.get("Referrer-Policy"), "no-referrer")
                            self.assertEqual(response.headers.get("X-Frame-Options"), "DENY")

    async def test_post_origin_and_fetch_site_protection(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = Controller(CONFIG, Path(directory) / "state.json")
            strip = Strip()
            controller.strips["main"].device = strip
            app = make_app(controller, "lights-host.tail1234.ts.net", 8443)
            async with TestClient(TestServer(app)) as client:
                for label, headers, expected in (
                    ("allowed tailscale origin", {
                        "Host": "lights-host.tail1234.ts.net:8443",
                        "Origin": "https://lights-host.tail1234.ts.net:8443",
                        "Sec-Fetch-Site": "same-origin",
                    }, 200),
                    ("allowed localhost origin", {
                        "Host": "localhost:8080",
                        "Origin": "http://localhost:8080",
                    }, 200),
                    ("cross-origin rejected", {
                        "Host": "lights-host.tail1234.ts.net:8443",
                        "Origin": "https://evil.example",
                    }, 403),
                    ("same tailscale host different port rejected", {
                        "Host": "lights-host.tail1234.ts.net:8443",
                        "Origin": "https://lights-host.tail1234.ts.net",
                    }, 403),
                    ("same localhost different port rejected", {
                        "Host": "localhost:8080",
                        "Origin": "http://localhost:8787",
                    }, 403),
                    ("null origin rejected", {
                        "Host": "localhost:8080",
                        "Origin": "null",
                    }, 403),
                    ("cross-site Sec-Fetch-Site rejected", {
                        "Host": "localhost:8080",
                        "Sec-Fetch-Site": "cross-site",
                    }, 403),
                ):
                    with self.subTest(case=label):
                        async with client.post(
                            "/api/schedule", json={"hours": 8}, headers=headers
                        ) as response:
                            self.assertEqual(response.status, expected)
                            self.assertEqual(response.headers.get("X-Frame-Options"), "DENY")

    def test_tailscale_helpers(self):
        self.assertEqual(tailscale_url("node.tail123.ts.net", 443), "https://node.tail123.ts.net")
        self.assertEqual(tailscale_url("node.tail123.ts.net", 8443), "https://node.tail123.ts.net:8443")
        self.assertEqual(valid_port("8443"), 8443)
        for bad_port in ("0", "65536", "abc"):
            with self.assertRaises(argparse.ArgumentTypeError):
                valid_port(bad_port)

        with patch("server.shutil.which", return_value="/usr/local/bin/tailscale"):
            self.assertEqual(tailscale_binary(), "/usr/local/bin/tailscale")

        with (
            patch("server.shutil.which", return_value=None),
            patch("server.sys.platform", "darwin"),
            patch("server.MACOS_TAILSCALE_CLI", Path(sys.executable)),
        ):
            self.assertEqual(tailscale_binary(), sys.executable)

        with (
            patch("server.shutil.which", return_value=None),
            patch("server.sys.platform", "linux"),
        ):
            with self.assertRaises(RuntimeError):
                tailscale_binary()

        ok = subprocess.CompletedProcess(
            ["tailscale", "status", "--json"],
            0,
            stdout=json.dumps({
                "BackendState": "Running",
                "Self": {"DNSName": "Lights-Host.Tail1234.ts.net."},
            }),
            stderr="",
        )
        with patch("server.subprocess.run", return_value=ok):
            self.assertEqual(
                tailscale_hostname("tailscale"),
                "lights-host.tail1234.ts.net",
            )

        for payload in (
            {"BackendState": "Stopped", "Self": {"DNSName": "node.ts.net."}},
            {"BackendState": "Running", "Self": {"DNSName": ""}},
        ):
            completed = subprocess.CompletedProcess(
                ["tailscale", "status", "--json"], 0, stdout=json.dumps(payload), stderr=""
            )
            with patch("server.subprocess.run", return_value=completed):
                with self.assertRaises(RuntimeError):
                    tailscale_hostname("tailscale")

        failed = subprocess.CompletedProcess(
            ["tailscale", "status", "--json"], 1, stdout="", stderr="not logged in"
        )
        with patch("server.subprocess.run", return_value=failed):
            with self.assertRaisesRegex(RuntimeError, "not logged in"):
                tailscale_hostname("tailscale")

    def test_tailscale_serve_lifecycle(self):
        serve = TailscaleServe("/bin/tailscale", 8080, 8443, "node.tail123.ts.net")
        self.assertEqual(
            serve.command(),
            ["/bin/tailscale", "serve", "--yes", "--https=8443", "http://127.0.0.1:8080"],
        )

        # Simulate a foreground `tailscale serve` process that exits cleanly on SIGINT.
        fake_serve_script = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGINT, lambda *_: sys.exit(0))\n"
            "print('Available within your tailnet:', flush=True)\n"
            "print('https://node.tail123.ts.net:8443', flush=True)\n"
            "print('Press Ctrl+C to exit.', flush=True)\n"
            "while True:\n"
            "    time.sleep(0.1)\n"
        )
        with patch.object(TailscaleServe, "command", return_value=[sys.executable, "-c", fake_serve_script]):
            with TailscaleServe("tailscale", 8080, 8443, "node.tail123.ts.net") as active:
                self.assertIsNotNone(active.process)
                self.assertIsNone(active.process.poll())
                proc = active.process
            self.assertEqual(proc.poll(), 0)
            self.assertIsNone(active.process)

        # Simulate an immediate startup error from `tailscale serve`.
        failing_script = "import sys; print('HTTPS not enabled on tailnet', flush=True); sys.exit(1)"
        with patch.object(TailscaleServe, "command", return_value=[sys.executable, "-c", failing_script]):
            with self.assertRaisesRegex(RuntimeError, "HTTPS not enabled on tailnet"):
                with TailscaleServe("tailscale", 8080, 8443, "node.tail123.ts.net"):
                    pass

    def test_matching_orphaned_tailscale_pids_filters_safely(self):
        ps_output = "\n".join([
            "1548 1 /Applications/Tailscale.app/Contents/MacOS/tailscale serve --yes --https=8443 http://127.0.0.1:8080",
            "1549 1 /Applications/Tailscale.app/Contents/MacOS/Tailscale serve --https 8443 --yes http://127.0.0.1:8080",
            "2001 999 /Applications/Tailscale.app/Contents/MacOS/tailscale serve --yes --https=8443 http://127.0.0.1:8080",
            "2002 1 /Applications/Tailscale.app/Contents/MacOS/tailscale serve --yes --https=443 http://127.0.0.1:8080",
            "2003 1 /Applications/Tailscale.app/Contents/MacOS/tailscale serve --yes --https=8443 http://127.0.0.1:9999",
            "2004 1 /Applications/Tailscale.app/Contents/MacOS/tailscale serve --bg --https=8443 http://127.0.0.1:8080",
            "2005 1 /usr/bin/python3 serve --yes --https=8443 http://127.0.0.1:8080",
        ])
        self.assertEqual(
            _matching_orphaned_tailscale_pids(ps_output, 8443, "http://127.0.0.1:8080", current_pid=9999),
            [1548, 1549],
        )
        self.assertEqual(
            _matching_orphaned_tailscale_pids(ps_output, 8443, "http://127.0.0.1:8080", current_pid=1548),
            [1549],
        )

    def test_tailscale_serve_recovers_from_orphaned_listener(self):
        conflict_script = (
            "import sys\n"
            "print('sending serve config: updating config: listener already exists for port 8443', flush=True)\n"
            "sys.exit(1)\n"
        )
        ok_script = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGINT, lambda *_: sys.exit(0))\n"
            "print('Available within your tailnet:', flush=True)\n"
            "print('https://node.tail123.ts.net:8443', flush=True)\n"
            "while True:\n"
            "    time.sleep(0.1)\n"
        )
        commands = iter([
            [sys.executable, "-c", conflict_script],
            [sys.executable, "-c", ok_script],
        ])
        with (
            patch.object(TailscaleServe, "command", side_effect=lambda: next(commands)),
            patch("server.cleanup_orphaned_tailscale_serve", return_value=[1548]) as cleanup_mock,
        ):
            with TailscaleServe("tailscale", 8080, 8443, "node.tail123.ts.net") as active:
                self.assertIsNotNone(active.process)
                self.assertIsNone(active.process.poll())
                proc = active.process
            self.assertEqual(proc.poll(), 0)
            cleanup_mock.assert_called_once_with(8443, "http://127.0.0.1:8080")

        # Do not retry when no orphaned process owns the listener.
        with (
            patch.object(TailscaleServe, "command", return_value=[sys.executable, "-c", conflict_script]),
            patch("server.cleanup_orphaned_tailscale_serve", return_value=[]) as cleanup_mock,
        ):
            with self.assertRaisesRegex(RuntimeError, "listener already exists for port 8443"):
                with TailscaleServe("tailscale", 8080, 8443, "node.tail123.ts.net"):
                    pass
            cleanup_mock.assert_called_once_with(8443, "http://127.0.0.1:8080")

    def test_sighup_stops_tailscale_serve_and_dev_watch_cleanly(self):
        if not hasattr(signal, "SIGHUP"):
            self.skipTest("SIGHUP not available on this platform")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_path = tmp_path / "config.json"
            config_path.write_text(json.dumps(CONFIG))
            sig_file = tmp_path / "tailscale_sig.txt"
            fake_serve_script = (
                "import signal, sys, time\n"
                "def on_int(*_):\n"
                f"    open({str(sig_file)!r}, 'w').write('CLEAN_SIGINT')\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGINT, on_int)\n"
                "print('Available within your tailnet:', flush=True)\n"
                "print('https://node.tail123.ts.net:8443', flush=True)\n"
                "while True:\n"
                "    time.sleep(0.1)\n"
            )
            serve = TailscaleServe("tailscale", 8080, 8443, "node.tail123.ts.net")

            def fake_run_app(_app, **_kwargs):
                os.kill(os.getpid(), signal.SIGHUP)

            prev_sighup = signal.getsignal(signal.SIGHUP)
            with (
                patch.object(sys, "argv", ["server.py", "--config", str(config_path)]),
                patch.object(TailscaleServe, "command", return_value=[sys.executable, "-c", fake_serve_script]),
                patch("server.resolve_tailscale", return_value=("node.tail123.ts.net", serve)),
                patch("server.web.run_app", side_effect=fake_run_app),
            ):
                server_module.main()
            self.assertEqual(sig_file.read_text(), "CLEAN_SIGINT")
            self.assertIsNone(serve.process)
            self.assertEqual(signal.getsignal(signal.SIGHUP), prev_sighup)

            # Verify dev_watch.run also exits cleanly on SIGHUP and terminates its child.
            child_script = (
                "import os, signal, time\n"
                "time.sleep(0.05)\n"
                "os.kill(os.getppid(), signal.SIGHUP)\n"
                "time.sleep(10)\n"
            )
            dev_watch.run([sys.executable, "-c", child_script], [config_path])
            self.assertEqual(signal.getsignal(signal.SIGHUP), prev_sighup)

    def test_solar_boundaries_and_midnight(self):
        schedule = Schedule(CONFIG)
        date = datetime(2026, 11, 25).date()
        dusk = sunset(schedule.observer, date, schedule.zone)
        dawn = sunrise(schedule.observer, date + timedelta(days=1), schedule.zone)
        self.assertIsNone(schedule.current(dusk - timedelta(seconds=1))[0])
        self.assertEqual(schedule.hours, 8)
        for hours in (8, 2, 4, 6):
            with self.subTest(hours=hours):
                schedule.hours = hours
                cutoff = dusk.astimezone(timezone.utc) + timedelta(hours=hours)
                night = dusk.astimezone(timezone.utc).isoformat()
                self.assertEqual(schedule.current(dusk), (
                    night, "shutoff", cutoff.astimezone(schedule.zone).isoformat(),
                ))
                self.assertEqual(schedule.current(cutoff - timedelta(seconds=1))[0], night)
                self.assertEqual(schedule.current(cutoff)[:2], (None, "sunset"))
        schedule.hours = "sunrise"
        night, event, time = schedule.current(dusk)
        self.assertEqual(night, dusk.astimezone(timezone.utc).isoformat())
        self.assertEqual((event, time), ("sunrise", dawn.isoformat()))
        self.assertEqual(schedule.current(dawn - timedelta(seconds=1))[0], night)
        self.assertIsNone(schedule.current(dawn)[0])

    async def test_schedule_change_applies_immediately_and_resets_on_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(json.dumps({"rotation_enabled": False}))
            controller = Controller(CONFIG, path)
            strip = Strip()
            date = datetime(2026, 11, 25).date()
            dusk = sunset(controller.schedule.observer, date, controller.schedule.zone)
            with (
                patch("server.utc_now", return_value=dusk + timedelta(hours=3)),
                patch("server.Discover.discover_single", return_value=strip),
            ):
                async with TestClient(TestServer(make_app(controller))) as client:
                    response = await client.get("/api/status")
                    self.assertEqual((await response.json())["schedule_hours"], 8)
                    self.assertTrue(strip.children[0].is_on)

                    response = await client.post("/api/schedule", json={"hours": 2})
                    self.assertEqual(response.status, 200)
                    state = await response.json()
                    self.assertEqual(state["schedule_hours"], 2)
                    self.assertFalse(state["night"])
                    self.assertFalse(state["rotation"]["enabled"])
                    self.assertFalse(strip.children[0].is_on)

                    response = await client.post("/api/schedule", json={"hours": 2.0})
                    self.assertEqual(response.status, 400)
                    self.assertEqual(controller.schedule.hours, 2)

                    response = await client.post("/api/schedule", json={"hours": "sunrise"})
                    self.assertEqual(response.status, 200)
                    self.assertEqual((await response.json())["next_event"], "sunrise")
                    self.assertTrue(strip.children[0].is_on)
                    self.assertEqual(Controller(CONFIG, path).schedule.hours, 8)

    async def test_manual_controls_restart_and_sunrise(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(json.dumps({"rotation_enabled": False}))
            controller = Controller(CONFIG, path)
            strip = Strip()
            controller.strips["main"].device = strip
            with patch.object(controller.schedule, "current", return_value=("tonight", "sunrise", None)) as current:
                await controller.reconcile()
                self.assertEqual([outlet.is_on for outlet in strip.children], [True] + [False] * 5)

                async with TestClient(TestServer(make_app(controller))) as client:
                    self.assertEqual((await client.get("/")).status, 200)
                    with self.assertLogs("server", level="INFO") as logs:
                        response = await client.post("/api/lights/2", json={"on": True})
                    self.assertEqual(response.status, 200)
                    self.assertIn("Manual request for 'Porch' (main, outlet 2): on", "\n".join(logs.output))
                    self.assertIn("Changed HS300 '127.0.0.1' outlet 2: on", "\n".join(logs.output))
                    self.assertTrue((await response.json())["lights"][1]["on"])
                    self.assertTrue(strip.children[0].is_on)
                    self.assertFalse(strip.children[2].is_on)
                    self.assertEqual(json.loads(path.read_text())["lights"], {"2": True})

                    async with controller.lock:
                        with self.assertNoLogs("server", level="INFO"):
                            await controller.reconcile()
                        await strip.children[1].turn_off()
                        with self.assertLogs("server", level="INFO") as logs:
                            await controller.reconcile()
                    self.assertIn("Observed HS300 '127.0.0.1' outlet 2: off", "\n".join(logs.output))

                    restarted = Controller(CONFIG, path)
                    restarted.strips["main"].device = strip
                    with patch.object(restarted.schedule, "current", return_value=current.return_value):
                        await strip.children[1].turn_off()
                        await restarted.reconcile()
                        self.assertTrue(strip.children[1].is_on)

                    current.return_value = (None, "sunset", None)
                    async with controller.lock:
                        await controller.reconcile()
                    self.assertFalse(any(outlet.is_on for outlet in strip.children))
                    response = await client.post("/api/lights/2", json={"on": True})
                    self.assertEqual(response.status, 200)
                    self.assertTrue(strip.children[1].is_on)

                    current.return_value = ("next night", "sunrise", None)
                    async with controller.lock:
                        await controller.reconcile()
                    self.assertEqual([outlet.is_on for outlet in strip.children], [True] + [False] * 5)

    async def test_daytime_manual_lights_expire_independently(self):
        noon = datetime(2026, 11, 26, 18, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            controller = Controller(CONFIG, path)
            strip = Strip()
            controller.strips["main"].device = strip
            with patch("server.utc_now", return_value=noon) as clock:
                async with TestClient(TestServer(make_app(controller))) as client:
                    response = await client.post("/api/lights/1", json={"on": True})
                    self.assertEqual(response.status, 200)
                    status = await response.json()
                    self.assertFalse(status["night"])
                    self.assertTrue(status["lights"][0]["on"])
                    self.assertIsNone(status["rotation"]["next_at"])

                    clock.return_value = noon + timedelta(seconds=15)
                    response = await client.post("/api/lights/2", json={"on": True})
                    self.assertEqual(response.status, 200)

                    restarted = Controller(CONFIG, path)
                    restarted.strips["main"].device = strip
                    clock.return_value = noon + timedelta(seconds=299)
                    await restarted.reconcile()
                    self.assertEqual([outlet.is_on for outlet in strip.children[:2]], [True, True])

                    clock.return_value = noon + timedelta(minutes=5)
                    async with controller.lock:
                        await controller.reconcile()
                    self.assertEqual([outlet.is_on for outlet in strip.children[:2]], [False, True])

                    response = await client.post("/api/lights/2", json={"on": False})
                    self.assertEqual(response.status, 200)
                    self.assertFalse(strip.children[1].is_on)
                    self.assertNotIn("2", json.loads(path.read_text())["daytime_until"])

    async def test_random_rotation_across_strips_and_manual_countdown(self):
        config = {
            **{key: CONFIG[key] for key in ("latitude", "longitude", "timezone")},
            "strips": {"front": "127.0.0.1", "upstairs": "127.0.0.2"},
            "lights": {
                "peppermints": {"name": "Peppermints", "window": "Front bay",
                                "strip": "front", "port": 1, "on_start": True},
                "star": {"name": "Star", "window": "Landing",
                         "strip": "upstairs", "port": 1, "on_start": True},
                "snowflakes": {"name": "Snowflakes", "strip": "upstairs", "port": 2,
                               "on_start": False},
            },
        }
        sunset_at = datetime(2026, 11, 26, 0, 0, tzinfo=timezone.utc)
        night = (sunset_at.isoformat(), "sunrise", None)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            controller = Controller(config, path)
            front, upstairs = Strip(), Strip("127.0.0.2")
            controller.strips["front"].device = front
            controller.strips["upstairs"].device = upstairs
            with (
                patch.object(controller.schedule, "current", return_value=night) as phase,
                patch("server.utc_now", return_value=sunset_at) as clock,
                patch("server.random.sample", side_effect=lambda choices, count: choices[:count]) as pick,
            ):
                await controller.reconcile()
                self.assertTrue(front.children[0].is_on)
                self.assertTrue(upstairs.children[0].is_on)
                self.assertTrue(controller.status()["rotation"]["enabled"])
                self.assertEqual(controller.status()["rotation"]["next_at"], sunset_at.timestamp() + 300)

                async with TestClient(TestServer(make_app(controller))) as client:
                    response = await client.post("/api/rotation", json={"enabled": False})
                    self.assertEqual(response.status, 200)
                    self.assertFalse((await response.json())["rotation"]["enabled"])
                    self.assertFalse(Controller(config, path).status()["rotation"]["enabled"])
                    response = await client.post("/api/rotation/pick")
                    self.assertEqual(response.status, 409)

                    response = await client.post("/api/rotation", json={"enabled": True})
                    self.assertEqual(response.status, 200)
                    self.assertEqual(
                        (await response.json())["rotation"]["next_at"], sunset_at.timestamp() + 300
                    )
                    clock.return_value = sunset_at + timedelta(seconds=299)
                    await controller.reconcile()
                    pick.assert_not_called()

                    clock.return_value = sunset_at + timedelta(minutes=5)
                    await controller.reconcile()
                    self.assertTrue(front.children[0].is_on)
                    self.assertTrue(upstairs.children[0].is_on)
                    self.assertFalse(upstairs.children[1].is_on)
                    self.assertEqual(controller.status()["rotation"]["active_lights"], [
                        {"name": "Peppermints", "window": "Front bay"},
                        {"name": "Star", "window": "Landing"},
                    ])

                    clock.return_value = sunset_at + timedelta(seconds=310)
                    response = await client.post("/api/lights/star", json={"on": True})
                    self.assertEqual(response.status, 200)
                    self.assertTrue(front.children[0].is_on)
                    self.assertTrue(upstairs.children[0].is_on)
                    state = (await response.json())["rotation"]
                    self.assertTrue(state["manual"])
                    self.assertEqual(state["next_at"], clock.return_value.timestamp() + 300)

                    clock.return_value = sunset_at + timedelta(seconds=330)
                    response = await client.post("/api/lights/star", json={"on": False})
                    self.assertEqual(response.status, 200)
                    self.assertFalse(upstairs.children[0].is_on)
                    self.assertEqual(
                        (await response.json())["rotation"]["next_at"],
                        clock.return_value.timestamp() + 300,
                    )

                    restarted = Controller(config, path)
                    restarted.strips["front"].device = front
                    restarted.strips["upstairs"].device = upstairs
                    with patch.object(restarted.schedule, "current", return_value=night):
                        clock.return_value = sunset_at + timedelta(seconds=629)
                        await restarted.reconcile()
                        self.assertTrue(front.children[0].is_on)
                        self.assertFalse(upstairs.children[0].is_on)

                        clock.return_value = sunset_at + timedelta(seconds=630)
                        await restarted.reconcile()
                        pick.assert_called_with(["peppermints", "star"], 1)
                        self.assertTrue(front.children[0].is_on)
                        self.assertFalse(upstairs.children[0].is_on)
                        self.assertTrue(upstairs.children[1].is_on)
                        self.assertEqual(restarted.status()["rotation"]["active"], "Snowflakes, Peppermints")

                    clock.return_value = sunset_at + timedelta(seconds=631)
                    response = await client.post("/api/rotation/pick")
                    self.assertEqual(response.status, 200)
                    rotation = (await response.json())["rotation"]
                    self.assertEqual(rotation["active"], "Snowflakes, Peppermints")
                    self.assertEqual(rotation["next_at"], clock.return_value.timestamp() + 300)
                    self.assertFalse(upstairs.children[0].is_on)
                    self.assertTrue(upstairs.children[1].is_on)

                    phase.return_value = (None, "sunset", None)
                    response = await client.post("/api/rotation/pick")
                    self.assertEqual(response.status, 409)
                    await controller.reconcile()
                    self.assertFalse(any(outlet.is_on for outlet in front.children + upstairs.children))
                    self.assertIsNone(controller.status()["rotation"]["next_at"])
                    phase.return_value = (
                        (sunset_at + timedelta(days=1)).isoformat(), "sunrise", None
                    )
                    clock.return_value = sunset_at + timedelta(days=1)
                    await controller.reconcile()
                    self.assertTrue(front.children[0].is_on)
                    self.assertTrue(upstairs.children[0].is_on)
                    self.assertEqual(
                        controller.status()["rotation"]["next_at"],
                        clock.return_value.timestamp() + 300,
                    )


    async def test_two_aliases_share_discovery_and_reconnect_at_new_ip(self):
        config = {
            **CONFIG,
            "strips": {"front": {"alias": "Front Windows"}, "upstairs": {"alias": "Upstairs"}},
            "lights": {
                "peppermints": {"name": "Peppermints", "strip": "front", "port": 1, "on_start": True},
                "star": {"name": "Star", "strip": "upstairs", "port": 1, "on_start": False},
            },
        }
        dusk = datetime(2026, 11, 26, 0, 0, tzinfo=timezone.utc)
        front = Strip("127.0.0.1", "Front Windows")
        upstairs = Strip("127.0.0.2", "Upstairs")
        unrelated = Strip("127.0.0.3", "Other")
        moved = Strip("127.0.0.4", "Upstairs")
        duplicate = Strip("127.0.0.5", "Upstairs")

        with tempfile.TemporaryDirectory() as directory:
            controller = Controller(config, Path(directory) / "state.json")
            with (
                patch.object(controller.schedule, "current", return_value=(dusk.isoformat(), "sunrise", None)),
                patch("server.utc_now", return_value=dusk),
                patch("server.Discover.discover", return_value={
                    strip.host: strip for strip in (front, upstairs, unrelated)
                }) as discover,
            ):
                await controller.reconcile()
                discover.assert_awaited_once()
                self.assertTrue(unrelated.closed)
                self.assertTrue(front.children[0].is_on)
                self.assertFalse(upstairs.children[0].is_on)

                async with TestClient(TestServer(make_app(controller))) as client:
                    response = await client.post("/api/lights/star", json={"on": True})
                    self.assertEqual(response.status, 200)
                    self.assertTrue(upstairs.children[0].is_on)
                    self.assertTrue(front.children[0].is_on)
                    discover.assert_awaited_once()

                    async with controller.lock:
                        upstairs.offline = True
                        await controller.reconcile()
                        self.assertTrue(upstairs.closed)
                        discover.return_value = {strip.host: strip for strip in (moved, duplicate)}
                        await controller.reconcile()
                        self.assertIn("More than one HS300", controller.status()["error"])
                        self.assertTrue(moved.closed)
                        self.assertTrue(duplicate.closed)

                        discover.return_value = {moved.host: moved}
                        await controller.reconcile()
                        self.assertEqual(controller.status()["error"], "")
                        self.assertIs(controller.strips["upstairs"].device, moved)
                        self.assertTrue(moved.children[0].is_on)
                        self.assertFalse(moved.children[1].is_on)

    async def test_pick_distribution_tracks_in_memory_and_downsamples(self):
        config = {
            **{key: CONFIG[key] for key in ("latitude", "longitude", "timezone")},
            "strips": {"front": "127.0.0.1"},
            "lights": {
                "star": {"name": "Star", "strip": "front", "port": 1, "on_start": True},
                "snowflakes": {"name": "Snowflakes", "strip": "front", "port": 2, "on_start": False},
                "trees": {"name": "Trees", "strip": "front", "port": 3, "on_start": False},
            },
        }
        sunset_at = datetime(2026, 11, 26, 0, 0, tzinfo=timezone.utc)
        night = (sunset_at.isoformat(), "sunrise", None)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            controller = Controller(config, path)
            front = Strip()
            controller.strips["front"].device = front
            with (
                patch.object(controller.schedule, "current", return_value=night),
                patch("server.utc_now", return_value=sunset_at) as clock,
                patch("server.random.sample", side_effect=lambda choices, count: choices[:count]),
            ):
                await controller.reconcile()
                self.assertEqual(controller.status()["distribution"], {
                    "rounds": 0,
                    "counts": {"star": 0, "snowflakes": 0, "trees": 0},
                    "history": [],
                })

                async with TestClient(TestServer(make_app(controller))) as client:
                    # Manual toggles should not affect rotation pick distribution.
                    response = await client.post("/api/lights/trees", json={"on": True})
                    self.assertEqual(response.status, 200)
                    self.assertEqual((await response.json())["distribution"]["rounds"], 0)

                    # Automatic rotation pick after countdown expires.
                    clock.return_value = sunset_at + timedelta(minutes=5)
                    async with controller.lock:
                        await controller.reconcile()
                    dist = controller.status()["distribution"]
                    self.assertEqual(dist["rounds"], 1)
                    self.assertEqual(dist["counts"], {"star": 1, "snowflakes": 1, "trees": 0})
                    self.assertEqual(dist["history"], [
                        {"round": 1, "counts": {"star": 1, "snowflakes": 1, "trees": 0}},
                    ])

                    # Manual "Pick now" records the next pick in the timeline.
                    clock.return_value = sunset_at + timedelta(seconds=310)
                    response = await client.post("/api/rotation/pick")
                    self.assertEqual(response.status, 200)
                    dist = (await response.json())["distribution"]
                    self.assertEqual(dist["rounds"], 2)
                    self.assertEqual(dist["counts"], {"star": 2, "snowflakes": 1, "trees": 1})
                    self.assertEqual(dist["history"], [
                        {"round": 1, "counts": {"star": 1, "snowflakes": 1, "trees": 0}},
                        {"round": 2, "counts": {"star": 2, "snowflakes": 1, "trees": 1}},
                    ])

                    # Distribution is not persisted across server restarts.
                    saved = json.loads(path.read_text())
                    self.assertNotIn("distribution", saved)
                    self.assertNotIn("pick_counts", saved)
                    restarted = Controller(config, path)
                    self.assertEqual(restarted.status()["distribution"], {
                        "rounds": 0,
                        "counts": {"star": 0, "snowflakes": 0, "trees": 0},
                        "history": [],
                    })

            # History downsampling keeps exact counts and bounds payload size.
            for index in range(MAX_DISTRIBUTION_POINTS + 30):
                picked = ("star", "snowflakes") if index % 2 == 0 else ("trees", "star")
                controller.record_pick(picked)
            dist = controller.distribution()
            total_rounds = 2 + MAX_DISTRIBUTION_POINTS + 30
            self.assertEqual(dist["rounds"], total_rounds)
            self.assertEqual(len(dist["history"]), MAX_DISTRIBUTION_POINTS)
            self.assertEqual(dist["history"][0]["round"], 1)
            self.assertEqual(dist["history"][-1]["round"], total_rounds)
            self.assertEqual(dist["history"][-1]["counts"], dist["counts"])
            rounds_list = [entry["round"] for entry in dist["history"]]
            self.assertEqual(rounds_list, sorted(set(rounds_list)))

            empty = Controller({**config, "lights": {}}, Path(directory) / "empty.json")
            self.assertEqual(empty.distribution(), {"rounds": 0, "counts": {}, "history": []})


if __name__ == "__main__":
    unittest.main()
