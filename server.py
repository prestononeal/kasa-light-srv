import argparse
import asyncio
import contextlib
import json
import logging
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from aiohttp import web
from astral import Observer
from astral.sun import sunrise, sunset
from kasa import AuthenticationError, Discover
from kasa.iot import IotPlug, IotStrip

LIGHT_TIMER_SECONDS = 300
MAX_DISTRIBUTION_POINTS = 120
OUTLETS = tuple(str(port) for port in range(1, 7))
LOCAL_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_TAILSCALE_PORT = 8443
MACOS_TAILSCALE_CLI = Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}
LOG = logging.getLogger(__name__)


class Schedule:
    def __init__(self, config):
        try:
            latitude = float(config.get("latitude"))
            longitude = float(config.get("longitude"))
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "Set latitude and longitude to numeric coordinates for the strip's location"
            ) from exc
        if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            raise ValueError("Set valid latitude and longitude in config.json")
        self.observer = Observer(latitude, longitude)
        self.zone = ZoneInfo(config["timezone"])
        self.hours = 8

    def current(self, now):
        day = now.astimezone(self.zone).date()
        events = []
        for offset in range(-2, 3):
            date = day + timedelta(days=offset)
            for name, calculate in (("sunrise", sunrise), ("sunset", sunset)):
                if name == "sunrise" and self.hours != "sunrise":
                    continue
                try:
                    time = calculate(self.observer, date, self.zone)
                except ValueError:
                    continue
                time = time.astimezone(timezone.utc)
                events.append((time, name))
                if name == "sunset" and self.hours != "sunrise":
                    events.append((time + timedelta(hours=self.hours), "shutoff"))
        previous = max((event for event in events if event[0] <= now), default=None)
        upcoming = min((event for event in events if event[0] > now), default=None)
        night = previous and previous[1] == "sunset" and upcoming and upcoming[1] in ("sunrise", "shutoff")
        return (
            previous[0].isoformat() if night else None,
            upcoming[1] if upcoming else None,
            upcoming[0].astimezone(self.zone).isoformat() if upcoming else None,
        )


def discovery_options():
    return {
        "timeout": 3,
        "discovery_timeout": 3,
        "username": os.environ.get("KASA_USERNAME"),
        "password": os.environ.get("KASA_PASSWORD"),
    }


async def close_device(device):
    try:
        await device.disconnect()
    except Exception as exc:
        LOG.debug("Error closing device connection: %s", exc)


def strip_device(device):
    # KLAP discovery can identify an HS300 as a plain plug.
    if isinstance(device, IotPlug) and device.model.startswith("HS300"):
        return IotStrip(device.host, protocol=device.protocol)
    return device


class PowerStrip:
    def __init__(self, address):
        self.host = address if isinstance(address, str) else None
        self.alias = address.get("alias") if isinstance(address, dict) else None
        if isinstance(address, str):
            if not self.host.strip() or self.host == "192.0.2.10":
                raise ValueError("Set each HS300's address")
        elif not (isinstance(address, dict) and address.keys() == {"alias"}
                  and isinstance(self.alias, str) and self.alias.strip()):
            raise ValueError('Use a host address or {"alias": "Kasa strip name"} for each strip')
        self.device = None
        self.actual = {}
        self.error = "Connecting to the HS300…"

    async def disconnect(self):
        device, self.device = self.device, None
        if device is not None:
            await close_device(device)

    async def connection_failed(self, exc):
        LOG.warning("HS300 %s update failed: %s", self.alias or self.host, exc)
        if isinstance(exc, AuthenticationError):
            self.error = "HS300 authentication failed. Check KASA_USERNAME and KASA_PASSWORD."
        else:
            self.error = "HS300 unavailable. Retrying automatically."
        self.actual = {}
        await self.disconnect()

    async def prepare(self):
        if self.alias is not None and self.device is None:
            return
        try:
            if self.device is None:
                self.device = await Discover.discover_single(self.host, **discovery_options())
            if self.device is None:
                raise RuntimeError("No device answered discovery")
            self.device = strip_device(self.device)
            await self.device.update(update_children=False)
            if not self.device.model.startswith("HS300") or len(self.device.children) != 6:
                raise RuntimeError("Expected an HS300 with six individually controllable outlets")
            if self.alias is not None and self.device.alias != self.alias:
                raise RuntimeError("The device no longer has the configured Kasa alias")
        except Exception as exc:
            await self.connection_failed(exc)

    async def apply(self, on_ports):
        try:
            outlets = dict(zip(OUTLETS, self.device.children))
            observed = {port: outlet.is_on for port, outlet in outlets.items()}
            if self.error:
                LOG.info("Connected to HS300 %r at %s", self.alias or self.host, self.device.host)
            self.log_outlet_changes("Observed", self.actual, observed)
            changed = False
            for desired in (False, True):
                for port, outlet in outlets.items():
                    if (port in on_ports) == desired and outlet.is_on != desired:
                        await (outlet.turn_on() if desired else outlet.turn_off())
                        changed = True
            if changed:
                await self.device.update(update_children=False)
            self.actual = {port: outlet.is_on for port, outlet in outlets.items()}
            self.log_outlet_changes("Changed", observed, self.actual)
            self.error = None
        except Exception as exc:
            await self.connection_failed(exc)

    def log_outlet_changes(self, action, before, after):
        for port, on in after.items():
            if port in before and before[port] != on:
                LOG.info("%s HS300 %r outlet %s: %s", action, self.alias or self.host, port,
                         "on" if on else "off")


async def discover_aliases(strips):
    pending = {strip.alias: strip for strip in strips if strip.alias is not None and strip.device is None}
    if not pending:
        return

    try:
        devices = await Discover.discover(**discovery_options())
    except Exception:
        LOG.exception("Kasa alias discovery failed")
        for strip in pending.values():
            strip.error = "Kasa discovery failed. Retrying automatically."
        return

    authentication_failures = set()

    async def identify(host, device):
        try:
            if not device.model.startswith("HS300"):
                return None
            device = devices[host] = strip_device(device)
            await device.update(update_children=False)
            return device.alias
        except AuthenticationError:
            authentication_failures.add(host)
            LOG.warning("Could not authenticate to the HS300 at %s to read its Kasa alias", host)
            return None
        except Exception as exc:
            LOG.debug("Could not identify a discovered Kasa device: %s", exc)
            return None

    retained = set()
    try:
        aliases = await asyncio.gather(*(identify(host, device) for host, device in devices.items()))
        matches = {alias: [] for alias in pending}
        for host, alias in zip(devices, aliases):
            if alias in matches:
                matches[alias].append(host)
        for alias, strip in pending.items():
            hosts = matches[alias]
            if len(hosts) == 1:
                strip.device = devices[hosts[0]]
                retained.add(hosts[0])
            elif hosts:
                strip.error = f'More than one HS300 is named "{alias}". Give each strip a unique Kasa name.'
            elif authentication_failures:
                strip.error = "An HS300 answered discovery, but authentication failed before its alias could be read."
            else:
                strip.error = f'Could not find an HS300 named "{alias}". Check its Kasa name and credentials.'
    finally:
        await asyncio.gather(*(close_device(device) for host, device in devices.items() if host not in retained))


def configured_lights(config):
    lights = config["lights"]
    if not isinstance(lights, dict):
        raise ValueError("lights must map light IDs to settings")

    # Legacy single-strip configs use outlet numbers as their light IDs.
    legacy = "strips" not in config
    addresses = {"main": config["strip_host"]} if legacy else config["strips"]
    if not isinstance(addresses, dict) or not addresses:
        raise ValueError("strips must map strip IDs to HS300 addresses or aliases")
    strips = {name: PowerStrip(address) for name, address in addresses.items()}
    if len({(strip.host, strip.alias) for strip in strips.values()}) != len(strips):
        raise ValueError("Each strip needs a unique address or Kasa alias")

    mapped = {}
    used_ports = set()
    for light_id, light in lights.items():
        if (not re.fullmatch(r"[a-zA-Z0-9_-]+", light_id) or not isinstance(light, dict)
                or not isinstance(light.get("name"), str) or not light["name"].strip()
                or type(light.get("on_start")) is not bool):
            raise ValueError("Each light needs a valid ID, a name, and a boolean on_start")
        strip = "main" if legacy else light.get("strip")
        port = light_id if legacy else str(light.get("port"))
        if not isinstance(strip, str) or strip not in strips or port not in OUTLETS:
            raise ValueError(f"Light {light_id} needs a configured strip and outlet 1 through 6")
        if (strip, port) in used_ports:
            raise ValueError(f"Strip {strip} outlet {port} has more than one light")
        used_ports.add((strip, port))
        window = light.get("window", "")
        if not isinstance(window, str):
            raise ValueError(f"Light {light_id} needs a text window label")
        mapped[light_id] = {
            "id": light_id, "name": light["name"], "window": window.strip(),
            "on_start": light["on_start"], "strip": strip, "port": port,
        }
    return strips, mapped


def utc_now():
    return datetime.now(timezone.utc)


class Controller:
    def __init__(self, config, state_path):
        self.strips, self.lights = configured_lights(config)
        self.schedule = Schedule(config)
        self.state_path = state_path
        self.overrides = json.loads(state_path.read_text()) if state_path.exists() else {}
        self.lock = asyncio.Lock()
        self.last_phase = None
        self.pick_counts = {light_id: 0 for light_id in self.lights}
        self.pick_snapshots = []

    def record_pick(self, selected):
        if not selected:
            return
        for light_id in selected:
            self.pick_counts[light_id] += 1
        self.pick_snapshots.append(tuple(self.pick_counts.values()))

    def distribution(self):
        rounds = len(self.pick_snapshots)
        if rounds <= MAX_DISTRIBUTION_POINTS:
            indices = range(rounds)
        else:
            step = (rounds - 1) / (MAX_DISTRIBUTION_POINTS - 1)
            indices = (round(i * step) for i in range(MAX_DISTRIBUTION_POINTS))
        return {
            "rounds": rounds,
            "counts": dict(self.pick_counts),
            "history": [
                {"round": index + 1, "counts": dict(zip(self.lights, self.pick_snapshots[index]))}
                for index in indices
            ],
        }

    def save(self, state):
        temporary = self.state_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(state))
        temporary.replace(self.state_path)
        self.overrides = state

    def schedule_state(self, night, now):
        rotation_enabled = self.overrides.get("rotation_enabled", True)
        if night is None:
            daytime_until = self.overrides.get("daytime_until", {})
            timestamp = now.timestamp()
            return {
                "night": None,
                "rotation_enabled": rotation_enabled,
                "daytime_until": {
                    light_id: deadline for light_id, deadline in daytime_until.items()
                    if deadline > timestamp
                },
            }
        if night and self.overrides.get("night") == night:
            state = {**self.overrides, "rotation_enabled": rotation_enabled}
            if isinstance(state.get("selected"), str):
                state["selected"] = [state["selected"]]
            return state
        return {"night": night, "rotation_enabled": rotation_enabled}

    def desired(self, night, state):
        if not night:
            return dict.fromkeys(state["daytime_until"], True)
        if state.get("rotating"):
            return dict.fromkeys(state["selected"], True)
        overrides = state.get("lights", {})
        return {
            light_id: overrides.get(light_id, light["on_start"])
            for light_id, light in self.lights.items()
        }

    def rotation_deadline(self, night, state):
        if night and state["rotation_enabled"] and self.lights:
            return state.get("rotation_at") or (
                datetime.fromisoformat(night).timestamp() + LIGHT_TIMER_SECONDS
            )
        return None

    async def disconnect(self):
        await asyncio.gather(*(strip.disconnect() for strip in self.strips.values()))

    async def reconcile(self, *, rotate_now=False):
        now = utc_now()
        night, _, _ = self.schedule.current(now)
        phase = "night" if night else "daytime"
        if phase != self.last_phase:
            LOG.info("Lighting schedule entered %s", phase)
            self.last_phase = phase
        state = self.schedule_state(night, now)
        if night is None and self.overrides.get("night") is not None:
            self.save(state)
        deadline = self.rotation_deadline(night, state)
        if rotate_now and deadline is None:
            raise web.HTTPConflict(text="Enable rotation at night to pick lights now.")
        if deadline is not None and (rotate_now or now.timestamp() >= deadline):
            previous = state.get("selected", [])
            choices = [light_id for light_id in self.lights if light_id not in previous]
            count = min(2, len(self.lights))
            selected = random.sample(choices, min(count, len(choices)))
            if len(selected) < count:
                remaining = [light_id for light_id in self.lights if light_id in previous]
                selected.extend(random.sample(remaining, count - len(selected)))
            state = {
                "night": night, "rotation_enabled": True, "rotating": True,
                "selected": selected, "rotation_at": now.timestamp() + LIGHT_TIMER_SECONDS,
            }
            self.save(state)
            self.record_pick(selected)
            for light_id in selected:
                light = self.lights[light_id]
                LOG.info("Rotation selected %r (%s, outlet %s)", light["name"], light["strip"], light["port"])

        by_strip = {name: set() for name in self.strips}
        for light_id, on in self.desired(night, state).items():
            if on and light_id in self.lights:
                light = self.lights[light_id]
                by_strip[light["strip"]].add(light["port"])
        await discover_aliases(self.strips.values())
        await asyncio.gather(*(strip.prepare() for strip in self.strips.values()))
        connected = {}
        for name, strip in self.strips.items():
            if strip.device is not None:
                connected.setdefault(strip.device.host, []).append(name)
        ready = set()
        for names in connected.values():
            if len(names) == 1:
                ready.add(names[0])
            else:
                for name in names:
                    strip = self.strips[name]
                    strip.actual = {}
                    strip.error = "Multiple config entries refer to this HS300."

        # Turn off strips without any selected lights before applying the new picks.
        active_strips = {name for name in ready if state.get("rotating") and by_strip[name]}
        await asyncio.gather(*(
            self.strips[name].apply(by_strip[name])
            for name in ready - active_strips
        ))
        await asyncio.gather(*(self.strips[name].apply(by_strip[name]) for name in active_strips))

    def status(self):
        now = utc_now()
        night, event, time = self.schedule.current(now)
        state = self.schedule_state(night, now)
        deadline = self.rotation_deadline(night, state)
        selected = [
            self.lights[light_id] for light_id in state.get("selected", [])
            if state.get("rotating") and light_id in self.lights
        ]
        errors = {name: strip.error for name, strip in self.strips.items() if strip.error}
        return {
            "night": bool(night), "timezone": self.schedule.zone.key, "next_event": event,
            "next_time": time, "schedule_hours": self.schedule.hours,
            "error": " · ".join(f"{name}: {error}" for name, error in errors.items()),
            "rotation": {
                "enabled": state["rotation_enabled"],
                "next_at": deadline,
                "server_now": now.timestamp(),
                "manual": bool(state.get("lights")),
                "active": ", ".join(light["name"] for light in selected) or None,
                "window": selected[0]["window"] if len(selected) == 1 else None,
                "active_lights": [
                    {"name": light["name"], "window": light["window"]} for light in selected
                ],
            },
            "lights": [
                {**light, "on": self.strips[light["strip"]].actual.get(light["port"])}
                for light in self.lights.values()
            ],
            "distribution": self.distribution(),
        }

    async def toggle(self, request):
        light_id = request.match_info["port"]
        light = self.lights.get(light_id)
        if light is None:
            raise web.HTTPNotFound(text="That light is not configured.")
        on = await boolean_field(request, "on")
        async with self.lock:
            now = utc_now()
            night, _, _ = self.schedule.current(now)
            strip = self.strips[light["strip"]]
            if strip.error:
                raise web.HTTPServiceUnavailable(text=strip.error)
            state = self.schedule_state(night, now)
            if night is None:
                daytime_until = state["daytime_until"]
                if on:
                    daytime_until[light_id] = now.timestamp() + LIGHT_TIMER_SECONDS
                else:
                    daytime_until.pop(light_id, None)
            else:
                lights = dict(state.get("lights", {}))
                # Keep other outlets at their current settings when manual control starts.
                if state.get("rotating"):
                    desired = self.desired(night, state)
                    lights = {key: desired.get(key, False) for key in self.lights}
                lights[light_id] = on
                state.update(lights=lights, rotating=False, rotation_at=now.timestamp() + LIGHT_TIMER_SECONDS)
            self.save(state)
            LOG.info("Manual request for %r (%s, outlet %s): %s", light["name"], light["strip"],
                     light["port"], "on" if on else "off")
            await self.reconcile()
            return web.json_response(self.status(), status=202 if strip.error else 200)

    async def set_schedule(self, request):
        body = await json_object(request)
        hours = body.get("hours")
        if hours != "sunrise" and (type(hours) is not int or hours not in (2, 4, 6, 8)):
            raise web.HTTPBadRequest(text="Choose 2, 4, 6, or 8 hours or sunrise.")
        async with self.lock:
            if hours != self.schedule.hours:
                now = utc_now()
                night, _, _ = self.schedule.current(now)
                if night is None and self.overrides.get("night") is not None:
                    self.save(self.schedule_state(night, now))
                self.schedule.hours = hours
                LOG.info("Sunset schedule set to %s", "sunrise" if hours == "sunrise" else f"{hours} hours")
                await self.reconcile()
            return web.json_response(self.status())

    async def set_rotation(self, request):
        enabled = await boolean_field(request, "enabled")
        if enabled and not self.lights:
            raise web.HTTPConflict(text="Configure at least one light to enable rotation.")
        async with self.lock:
            now = utc_now()
            night, _, _ = self.schedule.current(now)
            state = self.schedule_state(night, now)
            if enabled != state["rotation_enabled"]:
                state.update(rotation_enabled=enabled, rotating=False)
                state["rotation_at"] = now.timestamp() + LIGHT_TIMER_SECONDS if night and enabled else None
                self.save(state)
                LOG.info("Rotation %s from dashboard", "enabled" if enabled else "disabled")
                await self.reconcile()
            return web.json_response(self.status())

    async def pick_rotation(self, _request):
        async with self.lock:
            await self.reconcile(rotate_now=True)
            return web.json_response(self.status())

    async def run(self):
        while True:
            async with self.lock:
                try:
                    await self.reconcile()
                except OSError:
                    LOG.exception("Could not save lighting state")
            await asyncio.sleep(5)


async def json_object(request):
    if request.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType()
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="Expected a JSON object.")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="Expected a JSON object.")
    return body


async def boolean_field(request, field):
    body = await json_object(request)
    if type(body.get(field)) is not bool:
        raise web.HTTPBadRequest(text=f"Expected a boolean {field} field.")
    return body[field]


def valid_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Port must be an integer between 1 and 65535.") from exc
    if not (1 <= port <= 65535):
        raise argparse.ArgumentTypeError("Port must be between 1 and 65535.")
    return port


def tailscale_binary() -> str:
    found = shutil.which("tailscale")
    if found:
        return found
    if sys.platform == "darwin" and MACOS_TAILSCALE_CLI.is_file() and os.access(MACOS_TAILSCALE_CLI, os.X_OK):
        return str(MACOS_TAILSCALE_CLI)
    raise RuntimeError("Could not find the tailscale CLI. Install Tailscale or pass --no-tailscale.")


def tailscale_hostname(binary: str) -> str:
    try:
        result = subprocess.run(
            [binary, "status", "--json"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Could not query Tailscale status: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"tailscale status failed: {detail or f'exit status {result.returncode}'}")
    try:
        status = json.loads(result.stdout)
    except ValueError as exc:
        detail = result.stderr.strip()
        raise RuntimeError(f"Could not parse tailscale status output: {detail or exc}") from exc
    backend_state = status.get("BackendState")
    if backend_state != "Running":
        raise RuntimeError(
            f"Tailscale is not running (state: {backend_state or 'unknown'}). "
            "Start Tailscale or pass --no-tailscale."
        )
    dns_name = (status.get("Self") or {}).get("DNSName")
    host = dns_name.strip().rstrip(".").lower() if isinstance(dns_name, str) else ""
    if not host:
        raise RuntimeError(
            "Tailscale did not report a MagicDNS hostname. Enable MagicDNS or pass --no-tailscale."
        )
    return host


def tailscale_url(host: str, port: int) -> str:
    return f"https://{host}" if port == 443 else f"https://{host}:{port}"


def _matching_orphaned_tailscale_pids(
    ps_output: str,
    tailscale_port: int,
    target_url: str,
    *,
    current_pid: int | None = None,
) -> list[int]:
    """Return PIDs of orphaned (PPID=1) foreground `tailscale serve` processes for this port and target."""
    port_str = str(tailscale_port)
    https_flag = f"--https={port_str}"
    own_pid = os.getpid() if current_pid is None else current_pid
    pids: list[int] = []
    for line in ps_output.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        if ppid != 1 or pid == own_pid:
            continue
        try:
            tokens = shlex.split(parts[2])
        except ValueError:
            tokens = parts[2].split()
        if len(tokens) < 2 or Path(tokens[0]).name.lower() != "tailscale" or tokens[1] != "serve":
            continue
        args = tokens[2:]
        if "--bg" in args or target_url not in args:
            continue
        has_port = https_flag in args or any(
            args[i] == "--https" and args[i + 1] == port_str for i in range(len(args) - 1)
        )
        if has_port:
            pids.append(pid)
    return pids


def cleanup_orphaned_tailscale_serve(
    tailscale_port: int,
    target_url: str,
    *,
    wait_timeout: float = 3.0,
) -> list[int]:
    """Stop orphaned foreground `tailscale serve` processes holding this port and target."""
    if not hasattr(os, "getuid"):
        return []
    try:
        result = subprocess.run(
            ["ps", "-u", str(os.getuid()), "-o", "pid=,ppid=,args="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    pids = _matching_orphaned_tailscale_pids(result.stdout, tailscale_port, target_url)
    stopped: list[int] = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGINT)
        except ProcessLookupError:
            stopped.append(pid)
            continue
        except PermissionError:
            continue
        deadline = time.monotonic() + wait_timeout
        exited = False
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                exited = True
                break
            except PermissionError:
                break
            time.sleep(0.05)
        if not exited:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM)
            term_deadline = time.monotonic() + 1.0
            while time.monotonic() < term_deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    exited = True
                    break
                except PermissionError:
                    break
                time.sleep(0.05)
        if exited:
            stopped.append(pid)
    if stopped:
        # Give tailscaled a brief moment to release the foreground listener.
        time.sleep(0.2)
    return stopped


class TailscaleServe:
    def __init__(self, binary: str, local_port: int, tailscale_port: int, host: str):
        self.binary = binary
        self.local_port = local_port
        self.tailscale_port = tailscale_port
        self.host = host
        self.target_url = f"http://{LOCAL_HOST}:{local_port}"
        self.url = tailscale_url(host, tailscale_port)
        self.process: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None
        self._stopping = threading.Event()

    def command(self) -> list[str]:
        return [
            self.binary,
            "serve",
            "--yes",
            f"--https={self.tailscale_port}",
            self.target_url,
        ]

    def _start_once(self) -> None:
        ready = threading.Event()
        started = threading.Event()
        startup_lines: list[str] = []
        self._stopping.clear()
        try:
            self.process = subprocess.Popen(
                self.command(),
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
        except OSError as exc:
            raise RuntimeError(f"Could not start tailscale serve: {exc}") from exc

        def drain(process: subprocess.Popen[str]) -> None:
            assert process.stdout is not None
            try:
                for raw_line in process.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    if not ready.is_set():
                        startup_lines.append(line)
                        if (
                            "Available within your tailnet" in line
                            or "Press Ctrl+C to exit" in line
                            or line.startswith("https://")
                        ):
                            ready.set()
                    else:
                        LOG.debug("tailscale serve: %s", line)
            except ValueError:
                pass
            finally:
                # Reap exit status before waking start() so early failures are never missed.
                code = process.wait()
                ready.set()
                if started.is_set() and not self._stopping.is_set():
                    LOG.warning("tailscale serve exited unexpectedly (status %s)", code)

        self._reader = threading.Thread(target=drain, args=(self.process,), daemon=True)
        self._reader.start()
        try:
            ready.wait(timeout=3.0)
            code = self.process.poll()
            if code is not None:
                detail = " ".join(startup_lines) or f"exit status {code}"
                raise RuntimeError(f"tailscale serve exited early: {detail}")
            started.set()
        except BaseException:
            self.stop()
            raise
        LOG.info(
            "Tailscale Serve active at %s -> %s",
            self.url,
            self.target_url,
        )

    def start(self) -> None:
        try:
            self._start_once()
        except RuntimeError as exc:
            if "listener already exists" not in str(exc).lower():
                raise
            stopped = cleanup_orphaned_tailscale_serve(self.tailscale_port, self.target_url)
            if not stopped:
                raise
            LOG.warning(
                "Stopped orphaned tailscale serve process (%s) on port %d; retrying",
                ", ".join(str(pid) for pid in stopped),
                self.tailscale_port,
            )
            self._start_once()

    def stop(self) -> None:
        self._stopping.set()
        process, self.process = self.process, None
        if process is None:
            return
        if process.poll() is None:
            # Foreground `tailscale serve` tears down its proxy session cleanly on SIGINT.
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        if self._reader is not None:
            self._reader.join(timeout=1)
            self._reader = None
        if process.stdout is not None:
            process.stdout.close()

    def __enter__(self) -> "TailscaleServe":
        self.start()
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.stop()


def parse_host_port(raw_host: str, default_port: int | None = None) -> tuple[str, int | None]:
    value = raw_host.strip().lower()
    if value.startswith("["):
        host_part, _, rest = value[1:].partition("]")
        port_part = rest[1:] if rest.startswith(":") else ""
    elif ":" in value:
        host_part, port_part = value.rsplit(":", 1)
    else:
        host_part, port_part = value, ""
    port = int(port_part) if port_part.isdigit() else default_port
    return host_part.removesuffix("."), port


def make_app(controller, tailscale_host: str | None = None, tailscale_port: int | None = None):
    allowed_hosts = {"localhost", LOCAL_HOST}
    normalized_tailscale_host = tailscale_host.strip().rstrip(".").lower() if tailscale_host else None
    if normalized_tailscale_host:
        allowed_hosts.add(normalized_tailscale_host)

    @web.middleware
    async def check_request(request, handler):
        try:
            # Allow only loopback and the node's Tailscale MagicDNS hostname.
            host, _ = parse_host_port(request.host)
            if host not in allowed_hosts:
                if normalized_tailscale_host:
                    address = (
                        tailscale_url(normalized_tailscale_host, tailscale_port)
                        if tailscale_port is not None
                        else normalized_tailscale_host
                    )
                    raise web.HTTPBadRequest(text=f"Open the dashboard using {address} or localhost.")
                raise web.HTTPBadRequest(text="Open the dashboard using localhost.")

            if request.method not in ("GET", "HEAD", "OPTIONS"):
                if request.headers.get("Sec-Fetch-Site", "").strip().lower() == "cross-site":
                    raise web.HTTPForbidden(text="Cross-origin requests are not allowed.")
                origin = request.headers.get("Origin")
                if origin is not None:
                    parsed = urlsplit(origin.strip())
                    if parsed.scheme not in ("http", "https"):
                        raise web.HTTPForbidden(text="Cross-origin requests are not allowed.")
                    default_port = 443 if parsed.scheme == "https" else 80
                    req_host, req_port = parse_host_port(request.host, default_port)
                    origin_host = (parsed.hostname or "").lower().removesuffix(".")
                    origin_port = parsed.port or default_port
                    if origin_host != req_host or origin_port != req_port:
                        raise web.HTTPForbidden(text="Cross-origin requests are not allowed.")

            response = await handler(request)
        except web.HTTPException as exc:
            exc.headers.update(SECURITY_HEADERS)
            raise
        response.headers.update(SECURITY_HEADERS)
        return response

    app = web.Application(middlewares=[check_request], client_max_size=4096)

    async def worker(_app):
        task = asyncio.create_task(controller.run())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await controller.disconnect()

    async def index(_request):
        return web.FileResponse(Path(__file__).with_name("index.html"))

    async def status(_request):
        return web.json_response(controller.status(), headers={"Cache-Control": "no-store"})

    app.cleanup_ctx.append(worker)
    app.router.add_get("/", index)
    app.router.add_get("/api/status", status)
    app.router.add_post("/api/schedule", controller.set_schedule)
    app.router.add_post("/api/lights/{port}", controller.toggle)
    app.router.add_post("/api/rotation", controller.set_rotation)
    app.router.add_post("/api/rotation/pick", controller.pick_rotation)
    return app


def resolve_tailscale(args):
    if args.no_tailscale:
        return args.tailscale_host, contextlib.nullcontext()
    binary = tailscale_binary()
    host = tailscale_hostname(binary)
    return host, TailscaleServe(binary, args.port, args.tailscale_port, host)


def main():
    parser = argparse.ArgumentParser(description="Serve the HS300 Christmas lights dashboard")
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument(
        "--port", type=valid_port, default=DEFAULT_PORT, help="Local loopback port to listen on"
    )
    parser.add_argument(
        "--tailscale-port",
        type=valid_port,
        default=DEFAULT_TAILSCALE_PORT,
        help="Tailscale Serve HTTPS port",
    )
    parser.add_argument(
        "--no-tailscale",
        action="store_true",
        help="Listen on 127.0.0.1 only without starting tailscale serve",
    )
    parser.add_argument(
        "--tailscale-host",
        default=None,
        help="Tailscale MagicDNS hostname to accept when using --no-tailscale",
    )
    parser.add_argument("--watch", action="store_true", help="Restart on development file changes")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S %z")

    # Translate SIGHUP (terminal/SSH disconnect) into KeyboardInterrupt so
    # aiohttp and the TailscaleServe context manager always tear down cleanly.
    prev_sighup = None
    if hasattr(signal, "SIGHUP"):
        def _handle_sighup(_signum, _frame):
            raise KeyboardInterrupt

        prev_sighup = signal.signal(signal.SIGHUP, _handle_sighup)

    try:
        if args.watch:
            from dev_watch import run

            try:
                tailscale_host, serve_context = resolve_tailscale(args)
            except RuntimeError as exc:
                LOG.error("%s", exc)
                sys.exit(1)
            source = Path(__file__).resolve()
            # Keep Tailscale Serve alive across watcher reloads; child only serves loopback.
            command = [
                sys.executable, "-u", str(source),
                "--config", str(args.config),
                "--port", str(args.port),
                "--no-tailscale",
            ]
            if tailscale_host:
                command.extend(["--tailscale-host", tailscale_host, "--tailscale-port", str(args.tailscale_port)])
            try:
                with serve_context:
                    run(command, [source, source.with_name("index.html"), args.config])
            except KeyboardInterrupt:
                pass
            except RuntimeError as exc:
                LOG.error("%s", exc)
                sys.exit(1)
            return

        try:
            config = json.loads(args.config.read_text())
            controller = Controller(config, args.config.with_suffix(".overrides.json"))
        except (OSError, KeyError, TypeError, ValueError) as exc:
            parser.error(f"Could not load {args.config}: {exc}")

        try:
            tailscale_host, serve_context = resolve_tailscale(args)
            with serve_context:
                web.run_app(
                    make_app(controller, tailscale_host, args.tailscale_port if tailscale_host else None),
                    host=LOCAL_HOST,
                    port=args.port,
                    access_log=None,
                )
        except KeyboardInterrupt:
            pass
        except RuntimeError as exc:
            LOG.error("%s", exc)
            sys.exit(1)
    finally:
        if prev_sighup is not None:
            signal.signal(signal.SIGHUP, prev_sighup)


if __name__ == "__main__":
    main()
