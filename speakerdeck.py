"""
SpeakerDeck - Windows control app for SOUNDBOKS speakers (SOUNDBOKS 4, Mix, ...)
Unofficial. Talks to the speakers over Bluetooth LE.

New in this version
  * Several speakers connected at the same time, each with its own card
  * TeamUp: make a team (host + joiners) from Windows, edit it, end it
  * Team volume bar that moves the volume of every speaker in the team
    (only shown while a team exists)
  * Left/right channel, battery, sound profile per speaker
  * Look and feel of the official app (Devices screen, cards, + button)
  * Speakers you connected before are reconnected automatically

Setup:  python -m pip install bleak customtkinter
Run:    python speakerdeck.py
"""

import asyncio
import warnings
import json
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import queue
import struct
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import zlib
from pathlib import Path

import customtkinter as ctk
from bleak import BleakClient, BleakScanner

warnings.filterwarnings("ignore", category=DeprecationWarning)

# ================================================================ protocol
VOLUME_SERVICE = "402d8fb3-a207-498f-abb9-ddf7417d92d0"  # advertised by the speaker
CH = {
    "volume":        "402d8fb3-a207-498f-abb9-ddf7417d92d1",  # 1 byte, rw+notify
    "input":         "402d8fb3-a207-498f-abb9-ddf7417d92d2",  # 1 byte flags, notify
    "stereo_role":   "402d8fb3-a207-498f-abb9-ddf7417d92d3",  # 0 mono, 1 left, 2 right
    "teamup_mode":   "9883cbb6-0777-4db6-bfc5-970e9ff397b1",  # 0 solo, 1 host, 2 join
    "intended_host": "9883cbb6-0777-4db6-bfc5-970e9ff397b2",  # who a joiner should join
    "current_host":  "9883cbb6-0777-4db6-bfc5-970e9ff397b3",  # who a joiner has joined
    "battery":       "05eb204e-b11d-422b-bce8-f6d5a85a2041",  # name used by the official app
    "battery_old":   "5eb2044e-b11d-422b-b8e8-f6d5a85a2041",  # what the first version used
    "maker":         "65b8124e-6f9a-4661-aaf3-9edc40427cb1",
    "model":         "65b8124e-6f9a-4661-aaf3-9edc40427cb2",
    "serial":        "65b8124e-6f9a-4661-aaf3-9edc40427cb3",
    "firmware":      "65b8124e-6f9a-4661-aaf3-9edc40427cb5",
}
NOTIFY_KEYS = ("volume", "input", "stereo_role", "teamup_mode", "current_host")
MODELS = {1: "Soundboks (Gen. 3)", 2: "Soundboks Go", 3: "Soundboks 4", 4: "Soundboks Mix",
          5: "Soundboks Rider", 124: "Lightboks"}
# What each model can do in SpeakerDeck. Every model has volume, EQ and sound profiles.
FEATURES = {
    1: {"teamup", "propanel"},   # Gen. 3
    2: {"teamup"},               # Go
    3: {"teamup", "propanel"},   # SOUNDBOKS 4
    4: {"teamup"},               # Mix
    5: set(),                    # Rider: no TeamUp
}


def has(model, feature):
    """Unknown models get everything, so nothing is hidden by mistake."""
    return feature in FEATURES.get(model, {"teamup", "propanel"})
VOLUME_MAX = 255           # speaker reported up to ~201 so far; 255 assumed max
SOLO, HOST, JOIN = 0, 1, 2
TEAMUP = {SOLO: "Solo", HOST: "Host", JOIN: "Join"}
CHANNEL = {0: "", 1: "L", 2: "R"}

PROFILES = [  # type, name, description, battery estimate at max volume, icon
    (1, "Bass+",   "Maximum bass, minimum distortion.", "~5 h", "bass"),  # internal: LOUD
    (0, "Outdoor", "Sculpted for outdoor parties.",     "~8 h", "sun"),   # internal: DEFAULT
    (2, "Indoor",  "Made for indoor listening.",        "~8 h", "home"),  # internal: QUIET
]
EQ_BANDS = 6
EQ_MIN, EQ_MID, EQ_MAX = 1, 51, 101   # 51 = 0 dB, 1 step = 0.2 dB, range -10..+10 dB

# ================================================================ colours
BG, CARD, PANEL, PANEL2 = "#000000", "#1b1b1d", "#262628", "#303033"
RED, RED_HOVER, RED_DARK = "#f0003c", "#c40031", "#bd0029"
TEXT, MUTED, LINE = "#f2f2f2", "#9a9aa0", "#38383b"

DATA_DIR = Path(os.environ.get("APPDATA", Path.home())) / "SpeakerDeck"
PRESET_FILE = DATA_DIR / "presets.json"
KNOWN_FILE = DATA_DIR / "speakers.json"
SETTINGS_FILE = DATA_DIR / "settings.json"
TOKEN_FILE = DATA_DIR / "claude_token.txt"
CONTROL_PORT = 47811                 # local only (127.0.0.1)
BRIDGE_FILE = Path(__file__).resolve().with_name("speakerdeck_mcp.py")
# File "mailbox" next to the app: an alternative way for Claude to send commands
# (request-*.json in, response-*.json out), used when the MCP bridge is not available.
MAILBOX = Path(__file__).resolve().parent / "SpeakerDeck-Claude"
APP_FILE = Path(__file__).resolve()
RESTART_FILE = DATA_DIR / "restart.json"   # speakers to reconnect after an automatic restart
APP_VERSION = "2026.12.14"


# ================================================================ bifrost RPC
RPC_TX = "70d23b8a-b248-11eb-8529-0242ac132001"   # write
RPC_RX = "70d23b8a-b248-11eb-8529-0242ac132002"   # notify

FLAG, ESCAPE = 0x7E, 0x7D
HDLC_ADDRESS = 0
UI_FRAME_CONTROL = 0x03

STATUS = {0: "OK", 1: "CANCELLED", 2: "UNKNOWN", 3: "INVALID_ARGUMENT", 4: "DEADLINE_EXCEEDED",
          5: "NOT_FOUND", 7: "PERMISSION_DENIED", 9: "FAILED_PRECONDITION", 12: "UNIMPLEMENTED",
          13: "INTERNAL", 14: "UNAVAILABLE", 16: "UNAUTHENTICATED"}

AUDIO = "AudioControlService"
DEVICE_INFO = "DeviceInformationService"
BT_MAC_LE_ISO = 2          # BTMacAddressType: 0 default, 1 LE GATT, 2 LE ISO, 3 BR/EDR


def rpc_id(name: str) -> int:
    return zlib.crc32(name.encode()) & 0xFFFFFFFF


def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def read_varint(buf: bytes, i: int):
    shift = result = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7


def parse_fields(buf: bytes) -> dict:
    """Minimal protobuf decoder: {field_number: value} (last value wins)."""
    fields, i = {}, 0
    while i < len(buf):
        key, i = read_varint(buf, i)
        num, wire = key >> 3, key & 7
        if wire == 0:
            fields[num], i = read_varint(buf, i)
        elif wire == 5:
            fields[num] = struct.unpack_from("<I", buf, i)[0]
            i += 4
        elif wire == 1:
            fields[num] = struct.unpack_from("<Q", buf, i)[0]
            i += 8
        elif wire == 2:
            ln, i = read_varint(buf, i)
            fields[num] = bytes(buf[i:i + ln])
            i += ln
        else:
            raise ValueError(f"unsupported wire type {wire}")
    return fields


def parse_repeated(buf: bytes, field: int) -> list:
    """All values of one (repeated, length-delimited) protobuf field."""
    out, i = [], 0
    while i < len(buf):
        key, i = read_varint(buf, i)
        num, wire = key >> 3, key & 7
        if wire == 0:
            val, i = read_varint(buf, i)
        elif wire == 5:
            val, i = buf[i:i + 4], i + 4
        elif wire == 1:
            val, i = buf[i:i + 8], i + 8
        elif wire == 2:
            ln, i = read_varint(buf, i)
            val, i = bytes(buf[i:i + ln]), i + ln
        else:
            break
        if num == field:
            out.append(val)
    return out


def split_fields(buf: bytes):
    """Raw protobuf -> [(field, wire, raw_bytes_of_whole_entry)] keeping the exact bytes."""
    out, i = [], 0
    while i < len(buf):
        start = i
        key, i = read_varint(buf, i)
        num, wire = key >> 3, key & 7
        if wire == 0:
            _, i = read_varint(buf, i)
        elif wire == 5:
            i += 4
        elif wire == 1:
            i += 8
        elif wire == 2:
            ln, i = read_varint(buf, i)
            i += ln
        else:
            raise ValueError(f"unsupported wire type {wire}")
        out.append((num, wire, bytes(buf[start:i])))
    return out


def with_bool_field(buf: bytes, field: int, value: bool) -> bytes:
    """Return buf with only `field` changed (proto3: false = field left out)."""
    entries = [e for e in split_fields(buf) if e[0] != field]
    if value:
        entries.append((field, 0, varint(field << 3) + b"\x01"))
    entries.sort(key=lambda e: e[0])
    return b"".join(e[2] for e in entries)


def encode_request(service: str, method: str, payload: bytes, call_id: int) -> bytes:
    return (b"\x1d" + struct.pack("<I", rpc_id(service))      # 3: service_id (fixed32)
            + b"\x25" + struct.pack("<I", rpc_id(method))     # 4: method_id  (fixed32)
            + b"\x2a" + varint(len(payload)) + payload        # 5: payload    (bytes)
            + b"\x38" + varint(call_id))                      # 7: call_id    (uint32)


def hdlc_frame(data: bytes, address: int = HDLC_ADDRESS) -> bytes:
    addr = bytearray()
    while True:                         # one-terminated LSB varint
        addr.append((address & 0x7F) << 1)
        address >>= 7
        if not address:
            addr[-1] |= 1
            break
    body = bytes(addr) + bytes([UI_FRAME_CONTROL]) + data
    body += struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)
    esc = bytearray()
    for b in body:
        if b in (FLAG, ESCAPE):
            esc += bytes([ESCAPE, b ^ 0x20])
        else:
            esc.append(b)
    return bytes([FLAG]) + bytes(esc) + bytes([FLAG])


class HdlcDecoder:
    """Feed notification bytes; returns complete, CRC-checked frame payloads."""

    def __init__(self):
        self.buf = bytearray()
        self.in_frame = False
        self.escape = False

    def feed(self, data: bytes):
        frames = []
        for b in data:
            if b == FLAG:
                if self.in_frame and len(self.buf) >= 6:
                    f = self._finish(bytes(self.buf))
                    if f is not None:
                        frames.append(f)
                self.buf.clear()
                self.in_frame = True
                self.escape = False
            elif not self.in_frame:
                continue
            elif b == ESCAPE:
                self.escape = True
            else:
                self.buf.append(b ^ 0x20 if self.escape else b)
                self.escape = False
        return frames

    @staticmethod
    def _finish(raw: bytes):
        body, fcs = raw[:-4], struct.unpack("<I", raw[-4:])[0]
        if zlib.crc32(body) & 0xFFFFFFFF != fcs:
            return None
        i = 0
        while not body[i] & 1:          # skip address
            i += 1
        return body[i + 2:]             # skip last address byte + control


def eq_mode_payload(mode: int) -> bytes:
    return b"" if mode == 0 else b"\x08" + varint(mode)       # EqModeMessage.eq_mode


def eq_bands_payload(values) -> bytes:
    bands = bytes(int(max(1, min(101, v))) for v in values)   # EqCustomBandsMessage
    return b"\x08" + varint(len(bands)) + b"\x12" + varint(len(bands)) + bands


# ---------------------------------------------------------------- TeamUp helpers
def norm_mac(value):
    """'aabbccddeeff', 'AA:BB:..', 'AA-BB-..' or 6 raw bytes -> 'AA:BB:CC:DD:EE:FF'."""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError:
            text = None
        if text is None or not all(c in "0123456789abcdefABCDEF:-" for c in text):
            return ":".join(f"{b:02X}" for b in raw) if len(raw) == 6 else None
        value = text
    hexes = "".join(c for c in str(value) if c not in ":- ").upper()
    if len(hexes) != 12:
        return None
    return ":".join(hexes[i:i + 2] for i in range(0, 12, 2))


def norm_skaa(value):
    """SKAA id as 'AA:BB:..' text, plain hex text or 8 raw bytes -> 'SKAA:AABB...' (16 hex)."""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        try:
            text = raw.decode("ascii")
            if not all(c in "0123456789abcdefABCDEF:- " for c in text):
                text = None
        except UnicodeDecodeError:
            text = None
        if text is None:
            return ("SKAA:" + raw.hex().upper()) if len(raw) == 8 and any(raw) else None
        value = text
    hexes = "".join(c for c in str(value) if c not in ":- ").upper()
    return "SKAA:" + hexes if len(hexes) == 16 and hexes.strip("0") else None


def intended_host_bytes(mac: str) -> bytes:
    """Same layout the official app writes: [type BLE=0, address type RANDOM=1, 6 address bytes]."""
    return bytes([0, 1]) + bytes.fromhex(mac.replace(":", ""))


def parse_team_host(data: bytes):
    """TEAMUP_CURRENT_HOST / INTENDED_HOST value -> 'AA:BB:..' (BLE) / 'SKAA:..' / None."""
    if not data or not any(data[1:]):
        return None
    if data[0] == 0 and len(data) >= 8:
        return ":".join(f"{b:02X}" for b in data[2:8])
    if data[0] == 1 and len(data) >= 9:
        return "SKAA:" + data[1:9].hex().upper()
    return None


# ================================================================ BLE
class Speaker:
    """One connected speaker. All methods run on the BLE thread's event loop."""

    def __init__(self, mgr, address, name):
        self.mgr = mgr
        self.loop = mgr.loop
        self.events = mgr.events
        self.address = address
        self.name = name
        self.client = None
        self.task = None
        self.vals = {}
        self.eq_mode = None
        self.iso_mac = None
        self.skaa_id = None
        self.current_host = None
        self.battery_key = None
        self.legacy = False
        self._pending_volume = None
        self._pending_eq = None
        self._decoder = HdlcDecoder()
        self._calls = {}
        self._call_id = 0
        self._rpc_lock = None

    @property
    def connected(self):
        return bool(self.client and self.client.is_connected)

    def emit(self, kind, *data):
        self.events.put((kind, (self.address, *data)))

    def status(self, text):
        self.events.put(("status", (text,)))

    # -- connection
    async def connect(self):
        self.status(f"Connecting to {self.name}…")
        client = None
        async with self.mgr.connect_lock:      # Windows does not like parallel connects
            # Ways to connect, tried in this order. The one that worked last time goes first.
            ways = [("device", {}),
                    ("device", {"winrt": {"use_cached_services": False}}),
                    ("address", {"winrt": {"address_type": "public"}}),
                    ("address", {"winrt": {"address_type": "random"}})]
            good = self.mgr.ways.get(self.address)
            if good in ways:
                ways.remove(good)
                ways.insert(0, good)
            for attempt, (kind, extra) in enumerate(ways):
                try:
                    if kind == "device":
                        # The device object from the scan: a bare address makes Windows
                        # reuse stale data and fail with 0x80070016.
                        target = self.mgr.devices.get(self.address)
                        if target is None:
                            target = await BleakScanner.find_device_by_address(self.address,
                                                                              timeout=8)
                        if target is None:
                            raise ConnectionError("speaker not found nearby")
                    else:
                        target = self.address
                    client = BleakClient(target, timeout=20,
                                         disconnected_callback=self._lost_cb, **extra)
                    await client.connect()
                    self.mgr.ways[self.address] = (kind, extra)
                    break
                except Exception as e:
                    client = None
                    self.mgr.devices.pop(self.address, None)    # rescan for a fresh one next time
                    if attempt < len(ways) - 1:
                        self.status(f"{self.name}: connecting failed ({type(e).__name__}), "
                                    f"trying another way ({attempt + 2}/{len(ways)})…")
                        await asyncio.sleep(2)
                        continue
                    self.emit("disconnected")
                    self.status(f"Could not connect to {self.name}: {self.explain(e)}")
                    return False
        self.client = client
        self.eq_mode = None
        self.emit("connected", self.name)
        self.status(f"{self.name}: connected. Reading speaker info…")

        info = {}
        for key in ("maker", "model", "serial", "firmware"):
            info[key] = bytes(await self.safe(client.read_gatt_char(CH[key]), key) or b"")
        self.emit("info", info)

        for key in NOTIFY_KEYS:
            value = await self.safe(client.read_gatt_char(CH[key]), key, quiet=True)
            if value is not None:
                self._on_value(key, bytes(value))
            await self.safe(client.start_notify(
                CH[key], lambda _c, data, k=key: self._on_value(k, bytes(data))), key, quiet=True)

        for key in ():            # battery reading disabled: the Mix always reports 100
            value = await self.safe(client.read_gatt_char(CH[key]), key, quiet=True)
            if value is not None:
                self.battery_key = key
                self._on_value("battery", bytes(value))
                await self.safe(client.start_notify(
                    CH[key], lambda _c, data: self._on_value("battery", bytes(data))),
                    key, quiet=True)
                break

        await self.safe(self._setup_rpc(), "RPC channel")
        try:
            st, data = await self.rpc("GetEqMode")
            mode = parse_fields(data).get(1, 0) if st == 0 else None
            st2, data2 = await self.rpc("GetEqBands")
            bands = list(parse_fields(data2).get(2, b"")) if st2 == 0 else []
            if mode is not None:
                self.eq_mode = mode
                self.emit("eq", mode, bands)
        except Exception as e:
            self.status(f"{self.name}: could not read EQ ({type(e).__name__})")
        await self.safe(self.read_iso_mac(), "team address", quiet=True)
        await self.safe(self.read_skaa_id(), "SKAA id", quiet=True)
        await self.read_extras()

        self.task = self.loop.create_task(self._sender())
        self.status(f"{self.name}: connected.")
        return True

    @staticmethod
    def explain(e):
        code = getattr(e, "winerror", None)
        if code is None and e.args and isinstance(e.args[0], int):
            code = e.args[0]
        if code in (-2147024874, 0x80070016) or "-2147024874" in str(e):
            return ("Windows says the speaker refused the connection (0x80070016). Usually it is "
                    "still connected to your phone or another PC, or busy with TeamUp. Turn "
                    "Bluetooth off on your phone, switch the speaker off and on, and press + again.")
        if isinstance(e, ConnectionError) and "not found" in str(e):
            return "it was not found nearby. Is it switched on?"
        return f"{type(e).__name__}: {e}. Is Bluetooth on your phone off?"

    async def safe(self, coro, what, quiet=False):
        try:
            return await asyncio.wait_for(coro, timeout=5)
        except Exception as e:
            if not quiet:
                self.status(f"{self.name}: {what} unavailable ({type(e).__name__})")
            return None

    def _lost_cb(self, client):
        self.loop.call_soon_threadsafe(self._lost, client)

    def _lost(self, client):
        if self.client is not client:
            return
        if self.task:
            self.task.cancel()
            self.task = None
        self.client = None
        self.emit("disconnected")

    async def disconnect(self):
        client = self.client
        if self.task:
            self.task.cancel()
            self.task = None
        if client and client.is_connected:
            try:
                await client.disconnect()
            except Exception:
                pass
        self.client = None
        self.emit("disconnected")

    # -- values
    def _on_value(self, key, data):
        if key == "current_host":
            self.current_host = parse_team_host(data)
            self.emit("current_host", self.current_host)
            return
        if data:
            self.vals[key] = data[0]
        self.emit("value", key, data)

    async def write(self, key, data: bytes):
        await self.client.write_gatt_char(CH[key], bytes(data), response=True)

    async def read_current_host(self):
        data = bytes(await self.client.read_gatt_char(CH["current_host"]))
        self._on_value("current_host", data)
        return self.current_host

    async def read_iso_mac(self):
        """The address joiners have to be pointed at (DeviceInformationService.GetBTMacAddress)."""
        for service in (DEVICE_INFO, "soundboks.bifrost." + DEVICE_INFO):
            try:
                st, data = await self.rpc("GetBTMacAddress", b"\x08" + varint(BT_MAC_LE_ISO),
                                          service=service)
            except asyncio.TimeoutError:
                continue
            if st == 0:
                mac = norm_mac(parse_fields(data).get(1))
                if mac:
                    self.iso_mac = mac
                    self.emit("iso_mac", mac)
                    return mac
        return None

    async def rpc_any(self, method, payload=b"", service=AUDIO):
        """Try the short service name first, then the full one."""
        st, data = None, b""
        for name in (service, "soundboks.bifrost." + service):
            try:
                st, data = await self.rpc(method, payload, service=name)
            except asyncio.TimeoutError:
                continue
            if st == 0:
                break
        return st, data

    async def read_extras(self):
        """Settings shown in the device sheet. Failures are reported, not hidden."""
        for what, fn in (("bt_autoconnect", self.read_bt_autoconnect),
                         ("skaa_pro", self.read_skaa_pro)):
            try:
                await asyncio.wait_for(fn(), 15)
            except asyncio.TimeoutError:
                self.emit(what + "_error", "the speaker did not answer")
            except Exception as e:
                self.emit(what + "_error", f"{type(e).__name__}: {e}")

    @staticmethod
    def _why(st):
        return "the speaker did not answer" if st is None else f"speaker said {STATUS.get(st, st)}"

    # -- speaker's own Bluetooth autoconnect (reconnects to the last audio device)
    async def read_bt_autoconnect(self):
        st, data = await self.rpc_any("GetBluetoothAutoconnectStatus", service="BluetoothConfigService")
        if st == 0:
            on = bool(parse_fields(data).get(1, 0))
            self.emit("bt_autoconnect", on)
            return on
        self.emit("bt_autoconnect_error", self._why(st))
        return None

    async def set_bt_autoconnect(self, on):
        st, _ = await self.rpc_any("ConfigureBluetoothAutoconnect", b"\x08" + varint(int(on)),
                                   service="BluetoothConfigService")
        if st != 0:
            raise IOError(f"speaker refused ({STATUS.get(st, st)})")
        await self.read_bt_autoconnect()

    # -- SKAA Pro mode (setting of the SKAA TeamUp interface)
    async def skaa_interface(self):
        if getattr(self, "_skaa_if", None) is not None:
            return self._skaa_if
        st, data = await self.rpc_any("ListTeamUpInterfaces", service="TeamUpService")
        if st != 0:
            self._if_error = "list of TeamUp interfaces: " + self._why(st)
            return None
        types = []
        for raw in parse_repeated(data, 1):
            f = parse_fields(raw)
            types.append(f.get(2, 0))
            if f.get(2, 0) == 1:                    # TEAMUP_INTERFACE_TYPE_SKAA
                self._skaa_if = f.get(1, 0)
                return self._skaa_if
        self._if_error = f"no SKAA interface (speaker reports types {types}, raw {data.hex()})"
        return None

    async def read_skaa_pro(self):
        # Like the official app: no interface number (the Mix doesn't know ListTeamUpInterfaces).
        st, data = await self.rpc_any("GetTeamUpParams", b"", service="TeamUpService")
        if st != 0:
            iface = await self.skaa_interface()          # other firmware: ask per interface
            if iface is None:
                self.emit("skaa_pro_error", "reading the setting: " + self._why(st))
                return None
            st, data = await self.rpc_any("GetTeamUpParams", b"\x08" + varint(iface),
                                          service="TeamUpService")
            if st != 0:
                self.emit("skaa_pro_error", "reading the setting: " + self._why(st))
                return None
        skaa = parse_fields(data).get(1, b"")
        on = bool(parse_fields(skaa).get(1, 0)) if isinstance(skaa, bytes) else False
        self.emit("skaa_pro", on)
        return on

    async def set_skaa_pro(self, on):
        sub = b"\x08\x01" if on else b""
        payload = b"\x0a" + varint(len(sub)) + sub              # {skaa: {skaa_pro}}, like the app
        st, _ = await self.rpc_any("ConfigureTeamUpParams", payload, service="TeamUpService")
        if st != 0:
            iface = await self.skaa_interface()
            if iface is None:
                raise IOError(f"speaker refused ({STATUS.get(st, st)})")
            st, _ = await self.rpc_any("ConfigureTeamUpParams", payload + b"\x18" + varint(iface),
                                       service="TeamUpService")
            if st != 0:
                raise IOError(f"speaker refused ({STATUS.get(st, st)})")
        await self.read_skaa_pro()

    async def read_skaa_id(self):
        """SKAA id: what older speakers (SKAA TeamUp) must be pointed at to join this one."""
        for service in (DEVICE_INFO, "soundboks.bifrost." + DEVICE_INFO):
            try:
                st, data = await self.rpc("GetSkaaId", b"", service=service)
            except asyncio.TimeoutError:
                continue
            if st == 0:
                sid = norm_skaa(parse_fields(data).get(1))
                if sid:
                    self.skaa_id = sid
                    self.emit("skaa_id", sid)
                    return sid
        return None

    # -- RPC
    async def _setup_rpc(self):
        self._decoder = HdlcDecoder()
        self._calls = {}
        self._rpc_lock = asyncio.Lock()
        await self.client.start_notify(RPC_RX, self._on_rpc_data)

    def _on_rpc_data(self, _char, data):
        self.loop.call_soon_threadsafe(self._handle_rpc_data, bytes(data))

    def _handle_rpc_data(self, data):
        for packet in self._decoder.feed(bytes(data)):
            try:
                f = parse_fields(packet)
            except Exception:
                continue
            fut = self._calls.pop(f.get(7, 0), None)
            if fut and not fut.done():
                fut.set_result((f.get(6, 0), f.get(5, b"")))

    async def rpc(self, method, payload=b"", service=AUDIO, timeout=4.0):
        """Send one bifrost RPC call; returns (status_code, response_payload)."""
        client = self.client
        if not (client and client.is_connected) or self._rpc_lock is None:
            raise ConnectionError("not connected")
        async with self._rpc_lock:
            self._call_id = self._call_id % 0xFFFF + 1
            cid = self._call_id
            fut = self.loop.create_future()
            self._calls[cid] = fut
            frame = hdlc_frame(encode_request(service, method, payload, cid))
            chunk = max(20, (getattr(client, "mtu_size", 23) or 23) - 3)
            for i in range(0, len(frame), chunk):
                await client.write_gatt_char(RPC_TX, frame[i:i + chunk], response=True)
            try:
                return await asyncio.wait_for(fut, timeout)
            finally:
                self._calls.pop(cid, None)

    # -- rate-limited writers (volume / EQ) + polling of the team state
    def set_volume(self, value):
        self._pending_volume = int(max(0, min(VOLUME_MAX, value)))

    def set_eq(self, eq_type, values):
        self._pending_eq = (eq_type, list(values))

    async def _sender(self):
        tick = 0
        while True:
            await asyncio.sleep(0.12)          # same pace as the official app
            tick += 1
            if not self.connected:
                continue
            v, self._pending_volume = self._pending_volume, None
            if v is not None:
                try:
                    await self.write("volume", bytes([v]))
                    self.vals["volume"] = v
                except Exception as e:
                    self.status(f"{self.name}: volume write failed: {e}")
            eq, self._pending_eq = self._pending_eq, None
            if eq is not None:
                await self._send_eq(*eq)
            if tick % 25 == 0 and self.vals.get("teamup_mode") == JOIN:
                try:
                    await self.read_current_host()
                except Exception:
                    pass

    async def _send_eq(self, eq_type, values):
        try:
            if eq_type != self.eq_mode:
                st, _ = await self.rpc("SetEqMode", eq_mode_payload(eq_type))
                if st != 0:
                    self.status(f"{self.name}: speaker refused EQ mode: {STATUS.get(st, st)}")
                    return
                self.eq_mode = eq_type
            if eq_type == 3:
                st, _ = await self.rpc("SetEqBands", eq_bands_payload(values))
                if st != 0:
                    self.status(f"{self.name}: speaker refused EQ bands: {STATUS.get(st, st)}")
        except asyncio.TimeoutError:
            self.status(f"{self.name}: EQ, speaker did not answer (timeout).")
        except Exception as e:
            self.status(f"{self.name}: EQ failed: {type(e).__name__}: {e}")


# ================================================================ older speakers (legacy protocol)
LEGACY_ID_SERVICE = "f5c26570-64ec-4906-b998-6a7302879a2b"   # advertised by older speakers
_DEV_SVC = "445b9ffb-348f-4e1b-a417-3559b8138390"
_SND_SVC = "3bbed7cf-287c-4333-9abf-2f0fbf161c79"
_SKAA_SVC = "46c69d1b-7194-46f0-837c-ab7a6b94566f"
LEGACY = {   # key: (service, characteristic)
    "name":        (_DEV_SVC, "73ce9663-6cea-4fa8-87c2-967053f25a90"),
    "power":       (_DEV_SVC, "11ad501d-fa86-43cc-8d92-5a27ee672f1a"),   # 1 on, 0 off
    "firmware":    (_DEV_SVC, "8980ccc7-e6d4-4f9d-9540-3c62fa0a5a74"),
    "volume":      (_DEV_SVC, "7649b19f-c605-46e2-98f8-6c1808e0cfb4"),   # 1 byte
    "eq":          (_SND_SVC, "57a394fb-6d89-4105-8f07-bf730338a9b2"),   # [mode] or [3, 6 bands]
    "stereo_role": (_SND_SVC, "7d0d651e-62ae-4ef2-a727-0e8f3e9b4dfb"),   # 0 mono, 1 L, 2 R
    "status":      (_SND_SVC, "8d36814f-3741-4cb5-a018-ef4a2d8e24f1"),
    "skaa_mode":   (_SKAA_SVC, "37bffa18-7f5a-4c8d-8a2d-362866cedfad"),  # text: solo/host/join
    "skaa_ccd":    (_SKAA_SVC, "64215c77-5e08-4d7e-a082-b99d8e6fe809"),  # 8 bytes: SKAA id of host
    # serial-style text commands ("gu2" = get user settings) over the identifying service
    "uart_tx":     (LEGACY_ID_SERVICE, "49535343-8841-43f4-a8d4-ecbe34729bb3"),
    "uart_rx":     (LEGACY_ID_SERVICE, "49535343-1e4d-4bd9-ba61-23c647249616"),
}
LEGACY_READ_COMMANDS = {"gu2", "gus"}     # only questions; nothing that changes the speaker
LEGACY_NOTIFY = ("volume", "eq", "stereo_role", "skaa_mode", "skaa_ccd")
SKAA_TEXT = {b"solo": SOLO, b"host": HOST, b"join": JOIN}
SKAA_WORD = {SOLO: b"solo", HOST: b"host", JOIN: b"join"}


def winrt_call(obj, name, *args):
    """pywinrt versions name overloads differently (x_async(arg) / x_with_cache_mode_async(arg))."""
    for n in (name + "_async", name + "_with_cache_mode_async"):
        fn = getattr(obj, n, None)
        if fn is None:
            continue
        try:
            return fn(*args)
        except TypeError:
            continue
    raise AttributeError(f"{type(obj).__name__}.{name}")


def winrt_bytes(buf):
    return bytes(bytearray(buf))


def winrt_buffer(data):
    from winrt.windows.storage.streams import DataWriter
    w = DataWriter()
    try:
        w.write_bytes(bytes(data))
    except TypeError:
        w.write_bytes(list(data))
    return w.detach_buffer()


class LegacySpeaker(Speaker):
    """Older SOUNDBOKS firmware (Microchip module). Windows refuses to list its characteristics
    again ('Het apparaat herkent de opdracht niet'), which makes bleak give up. So this class talks
    to WinRT directly and takes the characteristics from Windows' own cache."""

    def __init__(self, mgr, address, name):
        super().__init__(mgr, address, name)
        self.legacy = True
        self.dev = None
        self.session = None
        self.chars = {}
        self.alive = False
        self.poll = set()           # keys whose notifications could not be switched on
        self._tokens = []
        self.services = []

    @property
    def connected(self):
        return self.alive

    async def connect(self):
        from winrt.windows.devices.bluetooth import BluetoothDeviceId, BluetoothLEDevice
        from winrt.windows.devices.bluetooth.genericattributeprofile import GattSession
        self.status(f"Connecting to {self.name} (older speaker)…")
        try:
            async with self.mgr.connect_lock:
                self.dev = await BluetoothLEDevice.from_bluetooth_address_async(
                    int(self.address.replace(":", ""), 16))
                if self.dev is None:
                    raise ConnectionError("speaker not found nearby")
                self.session = await GattSession.from_device_id_async(
                    BluetoothDeviceId.from_id(self.dev.device_id))
                self.session.maintain_connection = True
                await self._load_characteristics()
                if LEGACY["volume"][1] not in self.chars:
                    # The module refuses some of Windows' discovery requests. Once Windows has
                    # bonded with it (app link only, not audio) it remembers everything.
                    self.status(f"{self.name}: letting Windows remember the speaker's controls "
                                "(one time only, does not touch the audio connection)…")
                    await self._bond()
                    await asyncio.sleep(1.5)
                    await self._load_characteristics()
                if LEGACY["volume"][1] not in self.chars:
                    raise ConnectionError("Windows could not read the speaker's controls. Switch the "
                                          "speaker off and on and try again")
        except Exception as e:
            self._close()
            self.emit("disconnected")
            self.status(f"Could not connect to {self.name}: {self.explain(e)}")
            return False

        self.alive = True
        try:
            self._tokens.append(("conn", self.dev.add_connection_status_changed(self._conn_changed)))
        except Exception:
            pass
        self.emit("connected", self.name)

        fw = await self._safe_read("firmware") or b""
        serial = self.name.lstrip("#") if self.name.startswith("#") else ""
        name = await self._safe_read("name") or b""
        if not serial and b"#" in name:
            serial = name.split(b"#")[-1].decode(errors="ignore").strip()
        parts = [p for p in fw.split(b".") if p]
        firmware = bytes(p[0] for p in parts) if parts and all(len(p) == 1 for p in parts) else fw
        self.emit("info", {"model": bytes([3]), "serial": serial.encode(), "firmware": firmware,
                           "legacy": True})

        for key in ("volume", "eq", "stereo_role", "skaa_mode", "skaa_ccd"):
            data = await self._safe_read(key)
            if data is not None:
                self._on_raw(key, data)
        for key in LEGACY_NOTIFY:
            await self._subscribe(key)
        await self.read_extras()
        self.task = self.loop.create_task(self._sender())
        self.status(f"{self.name}: connected.")
        return True

    async def _load_characteristics(self):
        from winrt.windows.devices.bluetooth import BluetoothCacheMode
        services = {}
        for mode in (BluetoothCacheMode.UNCACHED, BluetoothCacheMode.CACHED):
            try:
                res = await winrt_call(self.dev, "get_gatt_services", mode)
            except Exception:
                continue
            if res.status == 0 and len(res.services):
                services = {str(sv.uuid).lower(): sv for sv in res.services}
                break
        # Remember every service object: Windows keeps the Bluetooth link open until all of them
        # are closed, so the phone can't see the speaker while one is still alive.
        self._close_services()
        self.services = list(services.values())
        for su in {svc for svc, _c in LEGACY.values()}:
            sv = services.get(su)
            if sv is None:
                continue
            for mode in (BluetoothCacheMode.CACHED, BluetoothCacheMode.UNCACHED):
                try:
                    cr = await winrt_call(sv, "get_characteristics", mode)
                except Exception:
                    continue
                if cr.status == 0 and len(cr.characteristics):
                    for ch in cr.characteristics:
                        self.chars[str(ch.uuid).lower()] = ch
                    break

    async def _bond(self):
        """'Just works' bond with the speaker's control module, like the phone does."""
        try:
            pairing = self.dev.device_information.pairing
            if pairing.is_paired:
                return
            from winrt.windows.devices.enumeration import DevicePairingKinds
            custom = pairing.custom

            def on_request(_sender, args):
                try:
                    args.accept()
                except Exception:
                    pass
            token = custom.add_pairing_requested(on_request)
            try:
                kinds = DevicePairingKinds.CONFIRM_ONLY
                try:
                    res = await custom.pair_async(kinds)
                except TypeError:
                    res = await pairing.pair_async()
            finally:
                try:
                    custom.remove_pairing_requested(token)
                except Exception:
                    pass
            self.status(f"{self.name}: Windows pairing result {int(res.status)}.")
        except Exception as e:
            self.status(f"{self.name}: could not bond ({type(e).__name__}: {e}).")

    # -- low level
    def _char(self, key):
        ch = self.chars.get(LEGACY[key][1])
        if ch is None:
            raise KeyError(f"{key} not available on this speaker")
        return ch

    async def read(self, key):
        from winrt.windows.devices.bluetooth import BluetoothCacheMode
        rr = await winrt_call(self._char(key), "read_value", BluetoothCacheMode.UNCACHED)
        if rr.status != 0:
            raise IOError(f"read {key}: status {rr.status}")
        return winrt_bytes(rr.value)

    async def _safe_read(self, key):
        try:
            return await asyncio.wait_for(self.read(key), 5)
        except Exception:
            return None

    async def write(self, key, data: bytes):
        from winrt.windows.devices.bluetooth.genericattributeprofile import GattWriteOption
        ch = self._char(key)
        buf = winrt_buffer(data)
        for name in ("write_value_with_result_async", "write_value_with_result_and_option_async",
                     "write_value_async", "write_value_with_option_async"):
            fn = getattr(ch, name, None)
            if fn is None:
                continue
            try:
                op = fn(buf, GattWriteOption.WRITE_WITH_RESPONSE)
            except TypeError:
                continue
            res = await op
            status = getattr(res, "status", res)
            if int(status) != 0:
                raise IOError(f"write {key}: status {status}")
            return
        raise AttributeError("no write method")

    async def _subscribe(self, key):
        from winrt.windows.devices.bluetooth.genericattributeprofile import (
            GattClientCharacteristicConfigurationDescriptorValue as CCCD)
        try:
            ch = self._char(key)
        except KeyError:
            return

        def changed(_sender, args, k=key):
            data = winrt_bytes(args.characteristic_value)
            self.loop.call_soon_threadsafe(self._on_raw, k, data)
        try:
            self._tokens.append((key, ch.add_value_changed(changed)))
            st = await asyncio.wait_for(
                ch.write_client_characteristic_configuration_descriptor_async(CCCD.NOTIFY), 5)
            if int(st) != 0:
                self.poll.add(key)
        except Exception:
            self.poll.add(key)             # fall back to reading it every few seconds

    def _conn_changed(self, dev, _args):
        try:
            gone = int(dev.connection_status) == 0
        except Exception:
            gone = False
        if gone:
            self.loop.call_soon_threadsafe(self._lost_legacy)

    def _lost_legacy(self):
        if not self.alive:
            return
        # Windows keeps trying to reconnect (maintain_connection); give it a moment first.
        async def later():
            await asyncio.sleep(6)
            try:
                if self.dev is not None and int(self.dev.connection_status) == 1:
                    return
            except Exception:
                pass
            await self.disconnect()
        self.loop.create_task(later())

    def _close_services(self):
        for sv in getattr(self, "services", []):
            try:
                sv.close()
            except Exception:
                pass
        self.services = []

    async def _release(self):
        """Hand the speaker back properly: notifications off, no auto-reconnect."""
        try:
            from winrt.windows.devices.bluetooth.genericattributeprofile import (
                GattClientCharacteristicConfigurationDescriptorValue as CCCD)
        except ImportError:
            return
        try:
            if self.session is not None:
                self.session.maintain_connection = False
        except Exception:
            pass
        for key in LEGACY_NOTIFY:
            if key in self.poll:
                continue
            try:
                await asyncio.wait_for(self._char(key)
                    .write_client_characteristic_configuration_descriptor_async(CCCD.NONE), 2)
            except Exception:
                pass

    def _close(self):
        try:
            if self.session is not None:
                self.session.maintain_connection = False
        except Exception:
            pass
        for key, token in self._tokens:
            try:
                if key == "conn":
                    self.dev.remove_connection_status_changed(token)
                else:
                    self._char(key).remove_value_changed(token)
            except Exception:
                pass
        self._tokens = []
        self.chars = {}
        self._close_services()
        for obj in (self.session, self.dev):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        self.session = self.dev = None
        import gc
        gc.collect()          # drop the last Python references to WinRT objects right away

    async def disconnect(self):
        was = self.alive
        self.alive = False
        if self.task:
            self.task.cancel()
            self.task = None
        if was:
            await self._release()
        self._close()
        self.emit("disconnected")

    # -- values
    def _on_raw(self, key, data):
        if key == "volume" and data:
            self._on_value("volume", data[:1])
        elif key == "stereo_role" and data:
            self._on_value("stereo_role", data[:1])
        elif key == "eq" and data:
            mode = data[0]
            self.eq_mode = mode
            self.emit("eq", mode, list(data[1:1 + EQ_BANDS]) if mode == 3 else [])
        elif key == "skaa_mode":
            mode = SKAA_TEXT.get(bytes(data).strip(b"\0 ").lower(), SOLO)
            self._on_value("teamup_mode", bytes([mode]))
        elif key == "skaa_ccd":
            self.current_host = norm_skaa(bytes(data))
            self.emit("current_host", self.current_host)

    async def serial_get(self, command, quiet_time=1.2, timeout=6.0):
        """Send a read-only serial command and collect what the speaker sends back."""
        from winrt.windows.devices.bluetooth.genericattributeprofile import (
            GattClientCharacteristicConfigurationDescriptorValue as CCCD)
        if command not in LEGACY_READ_COMMANDS:
            raise PermissionError(f"only {sorted(LEGACY_READ_COMMANDS)} are allowed")
        rx = self._char("uart_rx")
        packets = []
        last = [self.loop.time()]

        def got(_sender, args):
            data = winrt_bytes(args.characteristic_value)
            self.loop.call_soon_threadsafe(lambda: (packets.append(data),
                                                    last.__setitem__(0, self.loop.time())))
        token = rx.add_value_changed(got)
        try:
            st = await rx.write_client_characteristic_configuration_descriptor_async(CCCD.NOTIFY)
            await self.write("uart_tx", command.encode())
            start = self.loop.time()
            while self.loop.time() - start < timeout:
                await asyncio.sleep(0.1)
                if packets and self.loop.time() - last[0] > quiet_time:
                    break
        finally:
            try:
                rx.remove_value_changed(token)
            except Exception:
                pass
        raw = b"".join(packets)
        return {"cccd_status": int(st), "packets": [p.hex(" ") for p in packets],
                "joined_hex": raw.hex(" "), "length": len(raw)}

    async def _serial_exchange(self, chunks, quiet_time=1.0, timeout=8.0):
        """Write chunks to the serial channel one by one, waiting for an answer after each
        chunk that is marked with wait=True. Returns the answers."""
        from winrt.windows.devices.bluetooth.genericattributeprofile import (
            GattClientCharacteristicConfigurationDescriptorValue as CCCD)
        rx = self._char("uart_rx")
        packets = []
        last = [self.loop.time()]

        def got(_sender, args):
            data = winrt_bytes(args.characteristic_value)
            self.loop.call_soon_threadsafe(lambda: (packets.append(data),
                                                    last.__setitem__(0, self.loop.time())))
        token = rx.add_value_changed(got)
        answers = []
        try:
            await rx.write_client_characteristic_configuration_descriptor_async(CCCD.NOTIFY)
            for data, wait in chunks:
                packets.clear()                     # clear BEFORE writing: answers come back fast
                await self.write("uart_tx", data)
                if not wait:
                    continue
                start = self.loop.time()
                while self.loop.time() - start < timeout:
                    await asyncio.sleep(0.05)
                    if packets and self.loop.time() - last[0] > quiet_time:
                        break
                answers.append(b"".join(packets))
        finally:
            try:
                rx.remove_value_changed(token)
            except Exception:
                pass
        return answers

    async def read_settings(self):
        """LegacySpeakerSettings via 'gu2' (firmware 2.x): 01 + 4-byte length + protobuf."""
        (answer,) = await self._serial_exchange([(b"gu2", True)], quiet_time=0.8)
        if len(answer) < 5 or answer[0] != 1:
            raise IOError(f"unexpected answer {answer[:8].hex(' ')}")
        size = int.from_bytes(answer[1:5], "big")
        body = answer[5:5 + size]
        if len(body) != size:
            raise IOError(f"settings cut off ({len(body)}/{size} bytes)")
        self.settings_raw = body
        f = parse_fields(body)
        self.emit("bt_autoconnect", bool(f.get(1, 0)))
        self.emit("skaa_pro", bool(f.get(14, 0)))
        return body

    async def _write_settings(self, body: bytes):
        """'uus': command + 4-byte big-endian length, wait for OK, then the block in 20-byte parts."""
        head = b"uus" + len(body).to_bytes(4, "big")
        parts = [body[i:i + 20] for i in range(0, len(body), 20)]
        chunks = [(head, True)] + [(p, i == len(parts) - 1) for i, p in enumerate(parts)]
        answers = await self._serial_exchange(chunks, quiet_time=0.8)
        first = answers[0] if answers else b""
        if not first or first[0] != 1:
            raise IOError(f"speaker did not accept the update (answer {first[:8].hex(' ') or 'none'})")
        return answers

    async def _change_setting(self, field, value):
        body = await self.read_settings()                 # always start from the speaker's own bytes
        new = with_bool_field(body, field, value)
        if new == body:
            return
        await self._write_settings(new)
        await asyncio.sleep(0.5)
        check = await self.read_settings()                # read back to confirm
        if bool(parse_fields(check).get(field, 0)) != bool(value):
            raise IOError("speaker kept the old value")

    async def read_extras(self):
        try:
            await asyncio.wait_for(self.read_settings(), 15)
        except Exception as e:
            why = f"{type(e).__name__}: {e}"
            self.emit("bt_autoconnect_error", why)
            self.emit("skaa_pro_error", why)

    async def set_bt_autoconnect(self, on):
        await self._change_setting(1, on)                 # LegacySpeakerSettings.bluetoothAutoconnect

    async def set_skaa_pro(self, on):
        await self._change_setting(14, on)                # LegacySpeakerSettings.skaaProMode

    async def read_current_host(self):
        data = await self.read("skaa_ccd")
        self._on_raw("skaa_ccd", data)
        return self.current_host

    async def read_iso_mac(self):
        return None

    async def read_skaa_id(self):
        return None

    async def set_team_mode(self, mode):
        await self.write("skaa_mode", SKAA_WORD[mode])
        self._on_value("teamup_mode", bytes([mode]))

    async def join_skaa(self, skaa_id):
        await self.write("skaa_ccd", bytes.fromhex(skaa_id.split(":", 1)[1]))
        await self.set_team_mode(JOIN)
        self.current_host = skaa_id
        self.emit("current_host", skaa_id)

    async def _send_eq(self, eq_type, values):
        try:
            data = bytes([eq_type]) + (bytes(int(max(1, min(101, v))) for v in values)
                                       if eq_type == 3 else b"")
            await self.write("eq", data)
            self.eq_mode = eq_type
        except Exception as e:
            self.status(f"{self.name}: EQ failed: {type(e).__name__}: {e}")

    async def _sender(self):
        tick = 0
        while True:
            await asyncio.sleep(0.12)
            tick += 1
            if not self.alive:
                continue
            v, self._pending_volume = self._pending_volume, None
            if v is not None:
                try:
                    await self.write("volume", bytes([v]))
                    self.vals["volume"] = v
                except Exception as e:
                    self.status(f"{self.name}: volume write failed: {e}")
            eq, self._pending_eq = self._pending_eq, None
            if eq is not None:
                await self._send_eq(*eq)
            if self.poll and tick % 20 == 0:          # ~every 2.5 s
                for key in list(self.poll):
                    data = await self._safe_read(key)
                    if data is not None:
                        self._on_raw(key, data)


BleWorker = Speaker   # eq_probe.py still imports this name


class BleManager:
    """Owns the asyncio thread and every connected speaker.
    The UI calls the plain methods; results come back through self.events."""

    def __init__(self):
        self.events = queue.Queue()
        self.loop = asyncio.new_event_loop()
        self.speakers = {}
        self.devices = {}        # address -> BLEDevice from the last scan
        self.ways = {}           # address -> way of connecting that worked
        self.legacy = set()      # addresses of older (legacy protocol) speakers
        self.connect_lock = None
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.connect_lock = asyncio.Lock()
        self.loop.run_forever()

    def submit(self, coro):
        asyncio.run_coroutine_threadsafe(coro, self.loop)

    def emit(self, kind, *data):
        self.events.put((kind, data))

    # -- scanning
    async def _scan(self, show_all=False):
        self.emit("status", "Scanning for speakers…")
        try:
            found = await BleakScanner.discover(timeout=6, return_adv=True)
        except Exception as e:
            self.emit("status", f"Scan failed: {e}")
            self.emit("scan_result", [])
            return
        speakers = []
        for dev, adv in found.values():
            self.devices[dev.address] = dev
            name = dev.name or adv.local_name or ""
            uuids = [u.lower() for u in adv.service_uuids]
            if LEGACY_ID_SERVICE in uuids:
                self.legacy.add(dev.address)
            is_boks = VOLUME_SERVICE in uuids or LEGACY_ID_SERVICE in uuids or name.startswith("#")
            if is_boks or (show_all and name):
                speakers.append((name or dev.address, dev.address, adv.rssi, is_boks))
        speakers.sort(key=lambda s: (not s[3], -(s[2] or -999)))
        self.emit("scan_result", speakers)
        n = sum(s[3] for s in speakers)
        self.emit("status", f"Found {n} speaker(s)." if n else
                  "No speakers found. Are they on, and not connected to your phone?")

    def scan(self, show_all=False):
        self.submit(self._scan(show_all))

    # -- connections
    def connect(self, address, name):
        async def go():
            sp = self.speakers.get(address)
            if sp and sp.connected:
                return
            cls = LegacySpeaker if address in self.legacy else Speaker
            sp = cls(self, address, name)
            self.speakers[address] = sp
            ok = await sp.connect()
            if not ok and cls is Speaker and address not in self.legacy:
                # not seen in a scan yet, but maybe an older speaker: try that way too
                sp = LegacySpeaker(self, address, name)
                self.speakers[address] = sp
                if await sp.connect():
                    self.legacy.add(address)
        self.submit(go())

    def disconnect(self, address):
        sp = self.speakers.get(address)
        if sp:
            self.submit(sp.disconnect())

    def disconnect_all(self):
        for sp in list(self.speakers.values()):
            self.submit(sp.disconnect())

    def _sp(self, address):
        sp = self.speakers.get(address)
        return sp if sp and sp.connected else None

    # -- simple controls
    def set_volume(self, address, value):
        sp = self._sp(address)
        if sp:
            self.loop.call_soon_threadsafe(sp.set_volume, value)

    def set_eq(self, address, eq_type, values):
        sp = self._sp(address)
        if sp:
            self.loop.call_soon_threadsafe(sp.set_eq, eq_type, values)

    def power_off(self, address):
        async def go():
            sp = self._sp(address)
            if not sp:
                return
            try:
                if sp.legacy:
                    await sp.write("power", bytes([0]))
                else:
                    st = None
                    for service in ("SystemService", "soundboks.bifrost.SystemService"):
                        try:
                            st, _ = await sp.rpc("PowerOff", b"", service=service)
                        except asyncio.TimeoutError:
                            st = None          # often no answer: it is already switching off
                            break
                        if st == 0:
                            break
                    if st not in (0, None):
                        sp.status(f"{sp.name}: speaker refused to turn off ({STATUS.get(st, st)}).")
                        return
                sp.status(f"{sp.name}: turning off…")
            except Exception as e:
                sp.status(f"{sp.name}: could not turn off ({type(e).__name__}: {e}).")
        self.submit(go())

    def run(self, coro, timeout=30):
        """Run a coroutine on the BLE thread and wait for its result (used by Claude control)."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def list_characteristics(self, address):
        sp = self._sp(address)
        if not sp:
            raise ValueError("speaker not connected")
        if sp.legacy:
            return [{"uuid": u, "props": int(ch.characteristic_properties)}
                    for u, ch in sp.chars.items()]
        out = []
        for svc in sp.client.services:
            for ch in svc.characteristics:
                out.append({"service": svc.uuid, "uuid": ch.uuid, "props": ch.properties})
        return out

    async def read_characteristic(self, address, uuid):
        sp = self._sp(address)
        if not sp:
            raise ValueError("speaker not connected")
        uuid = uuid.lower()
        if sp.legacy:
            from winrt.windows.devices.bluetooth import BluetoothCacheMode
            ch = sp.chars.get(uuid)
            if ch is None:
                raise ValueError("characteristic not known for this speaker")
            rr = await winrt_call(ch, "read_value", BluetoothCacheMode.UNCACHED)
            if rr.status != 0:
                raise IOError(f"read status {rr.status}")
            data = winrt_bytes(rr.value)
        else:
            data = bytes(await sp.client.read_gatt_char(uuid))
        return {"hex": data.hex(" "), "dec": list(data),
                "text": "".join(chr(b) if 32 <= b < 127 else "." for b in data)}

    async def rpc_get(self, address, service, method, payload_hex=""):
        """Bifrost RPC, but only questions (Get…/List…): nothing that changes the speaker."""
        if not (method.startswith("Get") or method.startswith("List")):
            raise PermissionError("only Get… and List… methods are allowed")
        sp = self._sp(address)
        if not sp or sp.legacy:
            raise ValueError("needs a connected speaker with newer firmware")
        st, data = await sp.rpc_any(method, bytes.fromhex(payload_hex or ""), service=service)
        fields = {}
        try:
            for k, v in parse_fields(data).items():
                fields[str(k)] = v.hex(" ") if isinstance(v, bytes) else v
        except Exception:
            pass
        return {"status": st, "status_name": STATUS.get(st, st) if st is not None else "no answer",
                "payload_hex": data.hex(" "), "fields": fields}

    def refresh_extras(self, address):
        async def go():
            sp = self._sp(address)
            if sp:
                await sp.read_extras()
        self.submit(go())

    def set_bt_autoconnect(self, address, on):
        self._call(address, "set_bt_autoconnect", on,
                   "Bluetooth autoconnect " + ("on" if on else "off"))

    def set_skaa_pro(self, address, on):
        self._call(address, "set_skaa_pro", on, "SKAA Pro mode " + ("on" if on else "off"))

    def _call(self, address, method, arg, done_text):
        async def go():
            sp = self._sp(address)
            if not sp:
                return
            try:
                await getattr(sp, method)(arg)
                sp.status(f"{sp.name}: {done_text}.")
            except Exception as e:
                sp.status(f"{sp.name}: could not change it ({type(e).__name__}: {e}).")
        self.submit(go())

    def set_channel(self, address, role):
        async def go():
            sp = self._sp(address)
            if not sp:
                return
            try:
                await sp.write("stereo_role", bytes([role]))
                sp.status(f"{sp.name}: channel set to {CHANNEL.get(role) or 'stereo'}.")
            except Exception as e:
                sp.status(f"{sp.name}: speaker did not accept the channel ({type(e).__name__}).")
        self.submit(go())

    # -- TeamUp (same steps as the official app)
    def start_team(self, host, joins, previous=()):
        self.submit(self._start_team(host, list(joins), list(previous)))

    def end_team(self, members):
        self.submit(self._end_team(list(members)))

    async def _set_mode(self, sp, mode):
        if sp.legacy:
            await sp.set_team_mode(mode)
            return
        await sp.write("teamup_mode", bytes([mode]))
        sp._on_value("teamup_mode", bytes([mode]))

    async def _end_team(self, members, quiet=False):
        speakers = [self._sp(a) for a in members]
        speakers = [s for s in speakers if s]
        speakers.sort(key=lambda s: s.vals.get("teamup_mode") == HOST)   # joiners first
        for sp in speakers:
            try:
                await self._set_mode(sp, SOLO)
            except Exception as e:
                self.emit("status", f"{sp.name}: could not leave the team ({type(e).__name__}).")
        if not quiet:
            self.emit("status", "Team ended.")

    async def _start_team(self, host_addr, join_addrs, previous):
        host = self._sp(host_addr)
        if not host:
            self.emit("status", "The host speaker is not connected.")
            return
        self.emit("busy", True)
        try:
            # speakers that were in the old team but not in the new one go back to solo
            dropped = [a for a in previous if a != host_addr and a not in join_addrs]
            if dropped:
                await self._end_team(dropped, quiet=True)

            joiners = [self._sp(a) for a in join_addrs]
            joiners = [sp for sp in joiners if sp and sp is not host]
            if host.legacy:
                self.emit("status", f"{host.name} is an older speaker and can't be the host from "
                                    "SpeakerDeck yet. Pick another speaker as host.")
                return
            new_joiners = [sp for sp in joiners if not sp.legacy]
            old_joiners = [sp for sp in joiners if sp.legacy]
            mac = skaa = None
            if new_joiners:
                mac = host.iso_mac or await host.read_iso_mac()
                if not mac:
                    self.emit("status", f"{host.name}: could not read its team address. "
                                        "Update the firmware with the phone app and try again.")
                    return
            if old_joiners:
                skaa = host.skaa_id or await host.read_skaa_id()
                if not skaa:
                    self.emit("status", f"{host.name}: could not read its SKAA id, so older "
                                        "speakers can't join it.")
                    return
            self.emit("status", f"Starting team with {host.name} as host…")
            await self._set_mode(host, HOST)

            waiting = []          # (speaker, address it should report as its host)
            for sp in joiners:
                target = skaa if sp.legacy else mac
                if sp.vals.get("teamup_mode") == JOIN and sp.current_host == target:
                    continue                                  # already in this team
                if sp.legacy:
                    await sp.join_skaa(skaa)
                else:
                    await sp.write("intended_host", intended_host_bytes(mac))
                    await self._set_mode(sp, JOIN)
                waiting.append((sp, target))

            deadline = self.loop.time() + 30
            while waiting and self.loop.time() < deadline:
                await asyncio.sleep(1)
                for item in list(waiting):
                    sp, target = item
                    try:
                        if await sp.read_current_host() == target:
                            waiting.remove(item)
                    except Exception:
                        pass
            waiting = [sp for sp, _t in waiting]
            for sp in waiting:                                 # did not make it: back to solo
                try:
                    await self._set_mode(sp, SOLO)
                except Exception:
                    pass
            if waiting:
                names = ", ".join(s.name for s in waiting)
                self.emit("status", f"{names} could not join the team. Is it close to the host?")
            else:
                self.emit("status", "Team is ready.")
        except Exception as e:
            self.emit("status", f"Failed to start the team ({type(e).__name__}: {e}). "
                                "Rolling back to solo.")
            await self._end_team([host_addr] + join_addrs, quiet=True)
        finally:
            self.emit("busy", False)


# ================================================================ storage
def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def load_presets():
    return load_json(PRESET_FILE, [{"name": "Bass", "values": [101, 76, 61, 51, 51, 51]}])


# ================================================================ drawing helpers
FONTS = {}


def setup_fonts(root):
    fams = set(tkfont.families(root))

    def pick(*names):
        return next((n for n in names if n in fams), "Segoe UI")
    FONTS["display"] = pick("Bahnschrift", "Segoe UI")
    FONTS["number"] = pick("Bahnschrift SemiBold Condensed", "Bahnschrift Condensed",
                           "Bahnschrift", "Segoe UI")
    FONTS["text"] = pick("Bahnschrift", "Segoe UI")
    FONTS["icons"] = next((n for n in ("Segoe Fluent Icons", "Segoe MDL2 Assets") if n in fams), None)


def F(kind, size, style=""):
    return (FONTS.get(kind, "Segoe UI"), size, *style.split())


GLYPH = {"more": ("", "•••"), "up": ("", "˄"), "down": ("", "˅"),
         "back": ("", "‹"), "bt": ("", "ᛒ"), "add": ("", "+"),
         "user": ("", "☺"), "trash": ("", "🗑")}


def glyph(name):
    icon, fallback = GLYPH[name]
    return (icon, (FONTS["icons"], 18)) if FONTS.get("icons") else (fallback, F("text", 18, "bold"))


def round_rect(cv, x0, y0, x1, y1, r, **kw):
    r = max(0, min(r, (x1 - x0) / 2, (y1 - y0) / 2))
    pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
           x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
    return cv.create_polygon(pts, smooth=True, **kw)


def capsule(cv, x0, y0, x1, y1, fill, outline=None):
    """Exact pill shape (half circles at both ends), optional 1px outline."""
    r = (y1 - y0) / 2
    cv.create_oval(x0, y0, x0 + 2 * r, y1, fill=fill, outline="")
    cv.create_oval(x1 - 2 * r, y0, x1, y1, fill=fill, outline="")
    cv.create_rectangle(x0 + r, y0, x1 - r, y1, fill=fill, outline="")
    if outline:
        cv.create_arc(x0, y0, x0 + 2 * r, y1, start=90, extent=180, style="arc", outline=outline)
        cv.create_arc(x1 - 2 * r, y0, x1, y1, start=-90, extent=180, style="arc", outline=outline)
        cv.create_line(x0 + r, y0, x1 - r, y0, fill=outline)
        cv.create_line(x0 + r, y1, x1 - r, y1, fill=outline)


def draw_icon(cv, name, cx, cy, s=1.0, color=TEXT):
    """Small line icons in the style of the phone app."""
    w = max(2, round(2.4 * s))
    if name == "teamup":                       # circle made of four arcs
        r = 13 * s
        for start in (20, 110, 200, 290):
            cv.create_arc(cx - r, cy - r, cx + r, cy + r, start=start, extent=62,
                          style="arc", outline=color, width=w)
    elif name == "home":
        r = 12 * s
        cv.create_line(cx - r, cy - 1 * s, cx, cy - r, cx + r, cy - 1 * s, fill=color, width=w,
                       capstyle="round", joinstyle="round")
        cv.create_line(cx - r * .75, cy - 3 * s, cx - r * .75, cy + r, cx + r * .75, cy + r,
                       cx + r * .75, cy - 3 * s, fill=color, width=w, joinstyle="round")
        cv.create_line(cx - 3 * s, cy + r, cx - 3 * s, cy + 3 * s, cx + 3 * s, cy + 3 * s,
                       cx + 3 * s, cy + r, fill=color, width=w)
    elif name == "eq":                         # three sliders
        for i, k in enumerate((-1, 0, 1)):
            x = cx + k * 9 * s
            cv.create_line(x, cy - 12 * s, x, cy + 12 * s, fill=color, width=w, capstyle="round")
            ky = cy + (-5, 6, -2)[i] * s
            cv.create_rectangle(x - 4 * s, ky - 2.5 * s, x + 4 * s, ky + 2.5 * s, fill=color, outline="")
    elif name == "sun":
        r = 6 * s
        cv.create_oval(cx - r, cy - r, cx + r, cy + r, outline=color, width=w)
        for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0), (.7, .7), (-.7, -.7), (.7, -.7), (-.7, .7)):
            cv.create_line(cx + dx * 10 * s, cy + dy * 10 * s, cx + dx * 14 * s, cy + dy * 14 * s,
                           fill=color, width=w, capstyle="round")
    elif name == "bass":                       # speaker cone with waves
        cv.create_polygon(cx - 12 * s, cy - 4 * s, cx - 7 * s, cy - 4 * s, cx - 1 * s, cy - 10 * s,
                          cx - 1 * s, cy + 10 * s, cx - 7 * s, cy + 4 * s, cx - 12 * s, cy + 4 * s,
                          outline=color, fill="", width=w)
        for r in (6, 11):
            cv.create_arc(cx - r * s, cy - r * s, cx + r * s, cy + r * s, start=-45, extent=90,
                          style="arc", outline=color, width=w)
    elif name == "power":
        r = 12 * s
        cv.create_arc(cx - r, cy - r, cx + r, cy + r, start=120, extent=300, style="arc",
                      outline=color, width=w)
        cv.create_line(cx, cy - r - 2 * s, cx, cy - 2 * s, fill=color, width=w, capstyle="round")
    elif name == "unlink":
        for r in (6, 12):
            cv.create_arc(cx - r * s, cy - r * s, cx + r * s, cy + r * s, start=200, extent=140,
                          style="arc", outline=color, width=w)
        cv.create_line(cx - 13 * s, cy - 13 * s, cx + 13 * s, cy + 13 * s, fill=color, width=w)
    elif name == "autoconnect":
        r = 12 * s
        cv.create_arc(cx - r, cy - r, cx + r, cy + r, start=60, extent=280, style="arc",
                      outline=color, width=w)
        cv.create_oval(cx - 4 * s, cy - 4 * s, cx + 4 * s, cy + 4 * s, fill=color, outline="")
    elif name == "stereo":
        for r in (5, 9, 13):
            cv.create_arc(cx - r * s, cy - r * s, cx + r * s, cy + r * s, start=0, extent=90,
                          style="arc", outline=color, width=w)
    elif name == "skaa":                      # four bars, like the phone app
        for k in range(4):
            x = cx - 15 * s + k * 9 * s
            cv.create_rectangle(x, cy - 7 * s, x + 7 * s, cy + 7 * s, fill=color, outline="")
    elif name == "pc":                        # laptop
        cv.create_rectangle(cx - 11 * s, cy - 9 * s, cx + 11 * s, cy + 5 * s, outline=color, width=w)
        cv.create_line(cx - 15 * s, cy + 9 * s, cx + 15 * s, cy + 9 * s, fill=color, width=w,
                       capstyle="round")
    elif name == "add":
        cv.create_line(cx - 11 * s, cy, cx + 11 * s, cy, fill=color, width=w, capstyle="round")
        cv.create_line(cx, cy - 11 * s, cx, cy + 11 * s, fill=color, width=w, capstyle="round")
    elif name == "propanel":                   # plug
        cv.create_line(cx - 6 * s, cy - 13 * s, cx - 6 * s, cy - 6 * s, fill=color, width=w)
        cv.create_line(cx + 6 * s, cy - 13 * s, cx + 6 * s, cy - 6 * s, fill=color, width=w)
        cv.create_line(cx - 10 * s, cy - 6 * s, cx + 10 * s, cy - 6 * s, cx + 10 * s, cy,
                       cx, cy + 8 * s, cx - 10 * s, cy, cx - 10 * s, cy - 6 * s,
                       fill=color, width=w, joinstyle="round")
        cv.create_line(cx, cy + 8 * s, cx, cy + 14 * s, fill=color, width=w, capstyle="round")


def draw_grille(cv, cx, cy, h, color=TEXT, tall=False):
    """Speaker front with corner bolts and a dotted grille."""
    w = h * (0.62 if tall else 0.78)
    x0, y0, x1, y1 = cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2
    cv.create_rectangle(x0, y0, x1, y1, outline=color, width=1.6)
    for x, y in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
        cv.create_oval(x - 3, y - 3, x + 3, y + 3, outline=color, fill=RED_DARK, width=1.3)
    step = 5.2
    y = y0 + 5
    row = 0
    while y < y1 - 4:
        x = x0 + 5 + (step / 2 if row % 2 else 0)
        while x < x1 - 4:
            cv.create_oval(x - 1.5, y - 1.5, x + 1.5, y + 1.5, outline=color, width=0.8)
            x += step
        y += step * 0.86
        row += 1


# ================================================================ widgets
class VolumeBar(tk.Canvas):
    """The big card from the phone app: red fill = volume, number on the right.
    Drag left/right on it to change the volume; the mouse wheel works too."""
    H = 92

    def __init__(self, master, title, subtitle, on_change, team=False, model=None, bg=CARD):
        super().__init__(master, height=self.H, bg=bg, highlightthickness=0, cursor="hand2")
        self.title, self.subtitle = title, subtitle
        self.on_change = on_change            # on_change(volume_0_255)
        self.team, self.model = team, model
        self.frac = 0.0
        self.known = False
        self.dragging = False
        self.last_drag = 0.0
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<MouseWheel>", self._wheel)

    @property
    def minw(self):
        return self.H * (1.0 if self.team else 1.05)

    def set_volume(self, v, force=False):
        if not force and (self.dragging or time.time() - self.last_drag < 0.8):
            return
        self.known = True
        self.frac = max(0.0, min(1.0, v / VOLUME_MAX))
        self.redraw()

    def _span(self):
        return max(1.0, self.winfo_width() - self.minw)

    def _apply(self, frac):
        self.frac, self.known = frac, True
        self.last_drag = time.time()
        self.redraw()
        self.on_change(round(frac * VOLUME_MAX))

    def _press(self, e):
        # Dragging changes the volume relative to where it was; a plain click does nothing,
        # so tapping a card can never make the speaker jump to full volume.
        self._start = (e.x, self.frac)
        self.dragging = False

    def _motion(self, e):
        x0, f0 = getattr(self, "_start", (e.x, self.frac))
        if not self.dragging and abs(e.x - x0) < 4:
            return
        self.dragging = True
        self._apply(max(0.0, min(1.0, f0 + (e.x - x0) / self._span())))

    def _release(self, e):
        if self.dragging:
            self.dragging = False
            self.last_drag = time.time()
            self.redraw()

    def _wheel(self, e):
        self._apply(max(0.0, min(1.0, self.frac + (1 if e.delta > 0 else -1) / 32)))

    def redraw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.H
        if w < 60:
            return
        round_rect(self, 0, 0, w, h, 20, fill=PANEL, outline="")
        fill = self.minw + self.frac * (w - self.minw)
        if self.known and self.frac <= 0.001:
            fill = self.minw
        red = RED if self.team else RED_DARK
        round_rect(self, 0, 0, fill, h, 20, fill=red, outline="")
        if self.team:
            tx = h * 0.95
        else:
            draw_grille(self, self.minw / 2, h / 2, h * 0.62, tall=self.model == 4)
            tx = self.minw + 14
        self.create_text(tx, h * 0.36, text=self.title, anchor="w", fill=TEXT,
                         font=F("display", 22 if self.team else 19, "bold"))
        self.create_text(tx, h * 0.68, text=self.subtitle, anchor="w", fill=TEXT,
                         font=F("display", 17 if self.team else 16, "bold"))
        if not self.known:
            num = "–"
        elif self.dragging:
            num = f"{round(self.frac * 100)}%"
        else:
            num = str(min(10, int(self.frac * 10 + 0.001)))
        self.create_text(w - 26, h / 2 + 2, text=num, anchor="e", fill=TEXT,
                         font=F("number", 30 if self.dragging else 50, "bold italic"))


class Tile(tk.Canvas):
    """Square-ish quick action button with an icon, label underneath."""

    def __init__(self, master, icon, label, command, bg=CARD, selected=False):
        super().__init__(master, height=112, bg=bg, highlightthickness=0, cursor="hand2")
        self.icon, self.label, self.command = icon, label, command
        self.selected = selected
        self.hover = False
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<ButtonRelease-1>", lambda e: self.command())

    def _set_hover(self, on):
        self.hover = on
        self.redraw()

    def redraw(self):
        self.delete("all")
        w = self.winfo_width()
        if w < 30:
            return
        fill = (RED_HOVER if self.hover else RED) if self.selected else (PANEL2 if self.hover else PANEL)
        round_rect(self, 0, 0, w, 72, 16, fill=fill, outline="")
        draw_icon(self, self.icon, w / 2, 36, 1.0)
        self.create_text(w / 2, 96, text=self.label, fill=TEXT if self.selected else MUTED,
                         font=F("text", 15, "bold"))


class StatusRow(tk.Canvas):
    """'◌ Host | ▮▮▮ ᛒ | L        •••' line above a speaker."""

    def __init__(self, master, parts, on_more=None, bg=CARD):
        super().__init__(master, height=34, bg=bg, highlightthickness=0)
        self.parts, self.on_more = parts, on_more
        self.bind("<Configure>", lambda e: self.redraw())

    def redraw(self):
        self.delete("all")
        w = self.winfo_width()
        y = 17
        x = 4
        font = tkfont.Font(family=FONTS["text"], size=14, weight="bold")
        for i, part in enumerate(self.parts):
            if i:
                self.create_line(x + 2, 3, x + 2, 31, fill=LINE, width=1.2)
                x += 18
            kind = part[0]
            if kind == "teamup":
                draw_icon(self, "teamup", x + 10, y, 0.78, MUTED)
                x += 26
                if part[1]:
                    self.create_text(x, y, text=part[1], anchor="w", fill=MUTED, font=font)
                    x += font.measure(part[1]) + 14
            elif kind == "signal":
                bars = part[1]
                for k in range(3):
                    hgt = 6 + k * 3
                    self.create_rectangle(x + k * 7, y + 7 - hgt, x + k * 7 + 4, y + 7,
                                          fill=RED if k < bars else LINE, outline="")
                x += 26
                label = part[2]
                if label == "bt":
                    text, gfont = glyph("bt")
                    self.create_text(x, y, text=text, anchor="w", fill=MUTED, font=gfont)
                    x += 24
                elif label:
                    self.create_text(x, y, text=label, anchor="w", fill=MUTED, font=font)
                    x += font.measure(label) + 14
            elif kind == "text":
                self.create_text(x, y, text=part[1], anchor="w", fill=MUTED, font=font)
                x += font.measure(part[1]) + 14
        if self.on_more:
            text, gfont = glyph("more")
            tag = self.create_text(w - 8, y, text=text, anchor="e", fill=TEXT, font=gfont)
            self.tag_bind(tag, "<ButtonRelease-1>", self.on_more)
            self.tag_bind(tag, "<Enter>", lambda e: self.configure(cursor="hand2"))
            self.tag_bind(tag, "<Leave>", lambda e: self.configure(cursor=""))


class NavBar(tk.Canvas):
    """Bottom bar: rounded pill with Devices / Settings, and the round + button."""
    H = 76

    def __init__(self, master, items, on_select, on_add, bg=BG):
        super().__init__(master, height=self.H + 2, bg=bg, highlightthickness=0)
        self.items, self.on_select, self.on_add = items, on_select, on_add
        self.selected = items[0][0]
        self.hover = None
        self.regions = []
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<Motion>", self._move)
        self.bind("<Leave>", lambda e: self._set_hover(None))
        self.bind("<ButtonRelease-1>", self._click)

    def select(self, key):
        self.selected = key
        self.redraw()

    def _at(self, x, y):
        return next((k for k, (x0, y0, x1, y1) in self.regions if x0 <= x <= x1 and y0 <= y <= y1), None)

    def _move(self, e):
        self._set_hover(self._at(e.x, e.y))

    def _set_hover(self, key):
        if key != self.hover:
            self.hover = key
            self.configure(cursor="hand2" if key else "")
            self.redraw()

    def _click(self, e):
        key = self._at(e.x, e.y)
        if key == "+":
            self.on_add()
        elif key:
            self.on_select(key)

    def redraw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.H
        if w < 100:
            return
        self.regions = []
        seg_w, pad = 136, 6
        pill_w = pad * 2 + seg_w * len(self.items)
        capsule(self, 1, 1, pill_w, h, CARD, LINE)
        for i, (key, label) in enumerate(self.items):
            x0 = 1 + pad + i * seg_w
            box = (x0, 1 + pad, x0 + seg_w, h - pad)
            on = key == self.selected
            if on or self.hover == key:
                capsule(self, *box, PANEL if on else "#232325")
            self.create_text((box[0] + box[2]) / 2, h / 2 + 1, text=label,
                             fill=RED if on else MUTED, font=F("text", 15, "bold"))
            self.regions.append((key, box))
        cx = w - h / 2 - 1
        self.create_oval(cx - h / 2, 1, cx + h / 2, h, fill=PANEL if self.hover == "+" else CARD,
                         outline=LINE, width=1)
        draw_icon(self, "add", cx, h / 2 + 1, 1.0)
        self.regions.append(("+", (cx - h / 2, 1, cx + h / 2, h)))


# ================================================================ EQ graph
def to_db(v):
    return (v - EQ_MID) / 5.0            # 1..101 -> -10..+10 dB


def from_db(db):
    return int(round(max(EQ_MIN, min(EQ_MAX, EQ_MID + db * 5))))


def monotone_curve(xs, ys, steps=16):
    """Smooth curve through all points without overshoot (Fritsch-Carlson)."""
    n = len(xs)
    d = [(ys[i + 1] - ys[i]) / (xs[i + 1] - xs[i]) for i in range(n - 1)]
    m = [d[0]] + [0.0 if d[i - 1] * d[i] <= 0 else (d[i - 1] + d[i]) / 2 for i in range(1, n - 1)] + [d[-1]]
    for i in range(n - 1):
        if d[i] == 0:
            m[i] = m[i + 1] = 0.0
        else:
            a, b = m[i] / d[i], m[i + 1] / d[i]
            h = a * a + b * b
            if h > 9:
                t = 3 / h ** 0.5
                m[i], m[i + 1] = t * a * d[i], t * b * d[i]
    pts = []
    for i in range(n - 1):
        x0, x1, y0, y1, w = xs[i], xs[i + 1], ys[i], ys[i + 1], xs[i + 1] - xs[i]
        for k in range(steps):
            t = k / steps
            h00, h10 = 2 * t**3 - 3 * t**2 + 1, t**3 - 2 * t**2 + t
            h01, h11 = -2 * t**3 + 3 * t**2, t**3 - t**2
            pts.append((x0 + t * w, h00 * y0 + h10 * w * m[i] + h01 * y1 + h11 * w * m[i + 1]))
    pts.append((xs[-1], ys[-1]))
    return pts


class EqGraph(tk.Canvas):
    """6 draggable points from -10 to +10 dB, like the phone app."""
    L, R, T, B = 96, 26, 24, 44

    def __init__(self, master, on_change, **kw):
        super().__init__(master, bg=CARD, highlightthickness=0, height=360, **kw)
        self.on_change = on_change          # on_change(values, final: bool)
        self.values = [EQ_MID] * EQ_BANDS
        self.drag = None
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", self._release)

    def set_values(self, values):
        self.values = list(values)
        self.redraw()

    def _xs(self):
        w = self.winfo_width()
        span = w - self.L - self.R
        return [self.L + span * i / (EQ_BANDS - 1) for i in range(EQ_BANDS)]

    def _y(self, db):
        top, bottom = self.T, self.winfo_height() - self.B
        return top + (10 - db) / 20 * (bottom - top)

    def _db_at(self, y):
        top, bottom = self.T, self.winfo_height() - self.B
        return 10 - (y - top) / (bottom - top) * 20

    def redraw(self):
        self.delete("all")
        if self.winfo_width() < 50:
            return
        xs = self._xs()
        y0 = self._y(0)
        for db in range(-10, 11):
            y = self._y(db)
            self.create_line(self.L - 30, y, self.L - 18, y,
                             fill="#6a6a70" if db % 5 == 0 else "#3a3a3e", width=2)
        for db, txt in ((10, "+10 dB"), (0, "0"), (-10, "-10 dB")):
            self.create_text(self.L - 36, self._y(db), text=txt, fill=MUTED,
                             font=F("text", 10), anchor="e")
        for x in xs:
            self.create_line(x, self._y(10), x, self._y(-10), fill="#2e2e32")
        self.create_line(xs[0], y0, xs[-1], y0, fill="#3a3a3e")
        ys = [self._y(to_db(v)) for v in self.values]
        curve = monotone_curve(xs, ys)
        poly = [(xs[0], y0)] + curve + [(xs[-1], y0)]
        self.create_polygon(*[c for p in poly for c in p], fill="#3d1220", outline="")
        self.create_line(*[c for p in curve for c in p], fill=RED, width=3)
        for i, (x, y) in enumerate(zip(xs, ys)):
            r = 11 if self.drag == i else 9
            self.create_oval(x - r, y - r, x + r, y + r, fill="#ececec", outline="")
            if self.drag == i:
                self.create_text(x, y - 22, text=f"{to_db(self.values[i]):+.1f} dB",
                                 fill=TEXT, font=F("text", 10, "bold"))
        yl = self.winfo_height() - self.B / 2
        self.create_text(xs[0], yl, text="Bass", fill=MUTED, font=F("text", 11), anchor="w")
        self.create_text((xs[2] + xs[3]) / 2, yl, text="Mid", fill=MUTED, font=F("text", 11))
        self.create_text(xs[-1], yl, text="Treble", fill=MUTED, font=F("text", 11), anchor="e")

    def _press(self, e):
        xs = self._xs()
        i = min(range(EQ_BANDS), key=lambda k: abs(xs[k] - e.x))
        if abs(xs[i] - e.x) < 30:
            self.drag = i
            self._motion(e)

    def _motion(self, e):
        if self.drag is None:
            return
        v = from_db(self._db_at(e.y))
        if v != self.values[self.drag]:
            self.values[self.drag] = v
            self.on_change(list(self.values), False)
        self.redraw()

    def _release(self, e):
        if self.drag is not None:
            self.drag = None
            self.redraw()
            self.on_change(list(self.values), True)


# ================================================================ dialogs
class Sheet(ctk.CTkToplevel):
    """Dark modal window in the app's style."""

    def __init__(self, app, title, width=440, height=560):
        super().__init__(app)
        self.app = app
        self.title(title)
        self.configure(fg_color=BG)
        self.geometry(f"{width}x{height}+{app.winfo_rootx() + 20}+{app.winfo_rooty() + 120}")
        self.transient(app)
        self.after(80, self.grab_set)
        ctk.CTkLabel(self, text=title, font=F("display", 30, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=24, pady=(22, 10))


class SettingTile(tk.Canvas):
    """Tile from the phone app's device sheet: title, value and a big faded icon on the right."""

    def __init__(self, master, title, value, icon, command=None, active=False, bg=CARD, height=104):
        super().__init__(master, height=height, bg=bg, highlightthickness=0,
                         cursor="hand2" if command else "")
        self.title, self.value, self.icon = title, value, icon
        self.command, self.active, self.hover = command, active, False
        self.bind("<Configure>", lambda e: self.redraw())
        if command:
            self.bind("<Enter>", lambda e: self._hov(True))
            self.bind("<Leave>", lambda e: self._hov(False))
            self.bind("<ButtonRelease-1>", lambda e: self.command())

    def _hov(self, on):
        self.hover = on
        self.redraw()

    def redraw(self):
        self.delete("all")
        w, h = self.winfo_width(), int(self["height"])
        if w < 40:
            return
        base = RED if self.active else PANEL
        if self.hover:
            base = RED_HOVER if self.active else PANEL2
        round_rect(self, 0, 0, w, h, 16, fill=base, outline="")
        faded = "#c8002e" if self.active else "#38383b"
        draw_icon(self, self.icon, w - 44, h / 2, 2.6, faded)
        if self.value:
            self.create_text(20, h * 0.36, text=self.title, anchor="w", fill=TEXT,
                             font=F("display", 17, "bold"))
            self.create_text(20, h * 0.66, text=self.value, anchor="w", fill=TEXT,
                             font=F("text", 15))
        else:
            self.create_text(20, h / 2, text=self.title, anchor="w", fill=TEXT,
                             font=F("display", 17, "bold"))


class DeviceSheet(Sheet):
    """'•••' on a speaker: the device menu from the phone app."""

    def __init__(self, app, addr):
        s = app.spk.get(addr, {})
        super().__init__(app, f"Device {s.get('serial_tag') or s.get('title') or ''}".strip(),
                         width=540, height=780)
        self.addr = addr
        body = ctk.CTkScrollableFrame(self, fg_color=BG)
        body.pack(fill="both", expand=True, padx=8, pady=(0, 12))
        self.body = body
        self.build()

    def section(self, title):
        ctk.CTkLabel(self.body, text=title, font=F("display", 16, "bold"),
                     text_color=MUTED).pack(anchor="w", padx=14, pady=(14, 8))
        row = ctk.CTkFrame(self.body, fg_color="transparent")
        row.pack(fill="x", padx=8)
        row.grid_columnconfigure((0, 1), weight=1, uniform="set")
        return row

    @staticmethod
    def place(row, col, tile):
        tile.grid(row=0, column=col, sticky="ew", padx=(0 if col == 0 else 8, 8 if col == 0 else 0))

    def build(self):
        app, addr = self.app, self.addr
        for w in self.body.winfo_children():
            w.destroy()
        s = app.spk.get(addr, {})
        vals = s.get("vals", {})
        model = s.get("model")

        row = self.section("Power")
        self.place(row, 0, SettingTile(row, "Turn off", "", "power", self.turn_off, bg=BG))
        self.place(row, 1, SettingTile(row, "Disconnect app", "", "unlink", self.disconnect, bg=BG))

        if has(model, "teamup"):
            row = self.section("TeamUp")
            mode = TEAMUP.get(vals.get("teamup_mode", SOLO), "Solo")
            self.place(row, 0, SettingTile(row, "TeamUp mode", mode, "teamup", self.teamup, bg=BG))
            if True:
                pro = s.get("skaa_pro")
                value = ("On" if pro else "Off") if pro is not None else \
                    ("Can't read · tap" if s.get("skaa_pro_error") else "Reading…")
                self.place(row, 1, SettingTile(row, "SKAA Pro mode", value, "skaa",
                                               self.toggle_skaa_pro, active=bool(pro), bg=BG))

        row = self.section("Sound")
        name, icon = app.profile_of(addr)
        self.place(row, 0, SettingTile(row, "Sound & EQ", name, icon, self.open_eq, bg=BG))
        role = {0: "Mono", 1: "Left", 2: "Right"}.get(vals.get("stereo_role", 0), "Mono")
        self.role_tile = SettingTile(row, "Stereo role", role, "stereo", self.pick_role, bg=BG)
        self.place(row, 1, self.role_tile)

        row = self.section("Connecting")
        col = 0
        if True:
            on = s.get("bt_autoconnect")
            value = ("On" if on else "Off") if on is not None else \
                ("Can't read · tap" if s.get("bt_autoconnect_error") else "Reading…")
            self.place(row, 0, SettingTile(row, "Autoconnect", value, "autoconnect",
                                           self.toggle_bt_auto, active=bool(on), bg=BG))
            col = 1
        auto = addr in app.settings.get("auto", [])
        self.place(row, col, SettingTile(row, "App auto-connect", "On" if auto else "Off", "pc",
                                         self.toggle_auto, active=auto, bg=BG))
        errors = [f"{name}: {s[key]}" for key, name in (("skaa_pro_error", "SKAA Pro mode"),
                                                         ("bt_autoconnect_error", "Autoconnect"))
                  if s.get(key)]
        if errors:
            ctk.CTkLabel(self.body, text="\n".join(errors), wraplength=470, justify="left",
                         text_color="#ff6b81", font=F("text", 12)).pack(anchor="w", padx=14, pady=(8, 0))
        if True:
            ctk.CTkLabel(self.body, text="Autoconnect: the speaker reconnects to the last phone or "
                                         "laptop for music. App auto-connect: SpeakerDeck connects "
                                         "to the speaker when it starts.", wraplength=470, justify="left",
                         text_color=MUTED, font=F("text", 12)).pack(anchor="w", padx=14, pady=(8, 0))

        ctk.CTkLabel(self.body, text="General", font=F("display", 16, "bold"),
                     text_color=MUTED).pack(anchor="w", padx=14, pady=(14, 8))
        card = ctk.CTkFrame(self.body, fg_color=PANEL, corner_radius=16)
        card.pack(fill="x", padx=8, pady=(0, 8))
        info = s.get("info_text") or addr
        ctk.CTkLabel(card, text="About device", font=F("display", 17, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=20, pady=(16, 4))
        ctk.CTkLabel(card, text=info.replace("   ·   ", "\n"), justify="left",
                     text_color=MUTED, font=F("text", 13)).pack(anchor="w", padx=20, pady=(0, 16))

    # actions
    def turn_off(self):
        s = self.app.spk.get(self.addr, {})
        sheet = Sheet(self.app, "Turn off speaker?", height=250)
        ctk.CTkLabel(sheet, text=f"{s.get('title', 'The speaker')} {s.get('serial_tag', '')} switches "
                                 "off. Turn it on again with its power button.",
                     wraplength=380, justify="left", text_color=MUTED, font=F("text", 14)
                     ).pack(anchor="w", padx=24)
        row = ctk.CTkFrame(sheet, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=24, side="bottom")
        ctk.CTkButton(row, text="Cancel", height=46, corner_radius=14, fg_color=PANEL,
                      hover_color=PANEL2, font=F("text", 16, "bold"), command=sheet.destroy
                      ).pack(side="left", expand=True, fill="x", padx=(0, 6))

        def go():
            self.app.ble.power_off(self.addr)
            sheet.destroy()
            self.destroy()
        ctk.CTkButton(row, text="Turn off", height=46, corner_radius=14, fg_color=RED,
                      hover_color=RED_HOVER, font=F("text", 16, "bold"), command=go
                      ).pack(side="left", expand=True, fill="x", padx=(6, 0))

    def disconnect(self):
        self.app.disconnect(self.addr)
        self.destroy()

    def teamup(self):
        self.destroy()
        self.app.open_team(self.addr)

    def open_eq(self):
        self.destroy()
        self.app.open_eq(self.addr)

    def toggle_bt_auto(self):
        s = self.app.spk.get(self.addr, {})
        if s.get("bt_autoconnect") is None:          # unknown: read again instead of guessing
            self.app.ble.refresh_extras(self.addr)
            self.app.toast("Reading the speaker's settings again…")
            return
        self.app.ble.set_bt_autoconnect(self.addr, not s["bt_autoconnect"])

    def toggle_skaa_pro(self):
        s = self.app.spk.get(self.addr, {})
        if s.get("skaa_pro") is None:
            self.app.ble.refresh_extras(self.addr)
            self.app.toast("Reading the speaker's settings again…")
            return
        self.app.ble.set_skaa_pro(self.addr, not s["skaa_pro"])

    def toggle_auto(self):
        self.app.set_autoconnect(self.addr, self.addr not in self.app.settings.get("auto", []))
        self.app._refresh_settings()
        self.build()

    def pick_role(self):
        m = tk.Menu(self, tearoff=0, bg=PANEL, fg=TEXT, activebackground=RED,
                    activeforeground=TEXT, bd=0, font=F("text", 12))
        for role, label in ((0, "Mono"), (1, "Left"), (2, "Right")):
            m.add_command(label=label, command=lambda r=role: self.set_role(r))
        x = self.role_tile.winfo_rootx() + 20
        y = self.role_tile.winfo_rooty() + self.role_tile.winfo_height()
        m.tk_popup(x, y)

    def set_role(self, role):
        self.app.ble.set_channel(self.addr, role)
        self.app.st(self.addr)["vals"]["stereo_role"] = role
        self.app.render_soon()
        self.build()


class AddSheet(Sheet):
    """'+' button: find speakers and connect to them."""

    def __init__(self, app):
        super().__init__(app, "Add speaker", height=600)
        self.card = ctk.CTkScrollableFrame(self, fg_color=CARD, corner_radius=22)
        self.card.pack(fill="both", expand=True, padx=16, pady=(0, 10))
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(fill="x", padx=20, pady=(0, 18))
        ctk.CTkButton(row, text="Scan again", height=44, corner_radius=14, fg_color=PANEL,
                      hover_color=PANEL2, font=F("text", 15, "bold"),
                      command=self.scan).pack(side="left")
        self.show_all = ctk.CTkCheckBox(row, text="Show all devices", text_color=MUTED,
                                        fg_color=RED, hover_color=RED_HOVER, command=self.scan)
        self.show_all.pack(side="right")
        self.refresh()
        self.scan()

    def scan(self):
        self.app.scanning = True
        self.refresh()
        self.app.ble.scan(show_all=bool(self.show_all.get()))

    def refresh(self):
        for w in self.card.winfo_children():
            w.destroy()
        found = self.app.found
        if self.app.scanning and not found:
            ctk.CTkLabel(self.card, text="Looking for speakers…", text_color=MUTED,
                         font=F("text", 15)).pack(pady=30)
            return
        if not found:
            ctk.CTkLabel(self.card, text="Nothing found.\nIs the speaker on, and is Bluetooth\n"
                                         "on your phone off?", text_color=MUTED,
                         font=F("text", 15)).pack(pady=30)
            return
        for name, addr, rssi, is_boks in found:
            row = ctk.CTkFrame(self.card, fg_color=PANEL, corner_radius=16)
            row.pack(fill="x", padx=8, pady=6)
            st = self.app.spk.get(addr, {})
            label = st.get("title") or name
            ctk.CTkLabel(row, text=label, font=F("display", 17, "bold"),
                         text_color=TEXT).pack(anchor="w", padx=16, pady=(12, 0))
            ctk.CTkLabel(row, text=f"{addr}   ·   {rssi} dBm" + ("" if is_boks else "   ·   not a SOUNDBOKS?"),
                         font=F("text", 12), text_color=MUTED).pack(anchor="w", padx=16, pady=(0, 12))
            if st.get("connected"):
                b = ctk.CTkButton(row, text="Connected", width=110, height=36, corner_radius=12,
                                  fg_color=PANEL2, hover_color=PANEL2, state="disabled",
                                  text_color_disabled=MUTED)
            elif st.get("connecting"):
                b = ctk.CTkButton(row, text="Connecting…", width=110, height=36, corner_radius=12,
                                  fg_color=PANEL2, state="disabled", text_color_disabled=MUTED)
            else:
                b = ctk.CTkButton(row, text="Connect", width=110, height=36, corner_radius=12,
                                  fg_color=RED, hover_color=RED_HOVER, font=F("text", 14, "bold"),
                                  command=lambda a=addr, n=name, r=rssi: self.app.connect(a, n, r))
            b.place(relx=1.0, rely=0.5, x=-14, anchor="e")


class TeamSheet(Sheet):
    """Pick a host and the speakers that join it (TeamUp tile / Edit)."""

    def __init__(self, app, host=None, members=()):
        super().__init__(app, "Edit team" if members else "TeamUp", height=620)
        self.previous = list(members)
        conn = [a for a, s in app.spk.items()
                if s.get("connected") and has(s.get("model"), "teamup")]
        ctk.CTkLabel(self, text="Pick the host. The other speakers you tick join it and play\n"
                                "the same music. The host keeps its own input.",
                     justify="left", text_color=MUTED, font=F("text", 13)
                     ).pack(anchor="w", padx=24, pady=(0, 10))
        card = ctk.CTkFrame(self, fg_color=CARD, corner_radius=22)
        card.pack(fill="both", expand=True, padx=16, pady=(0, 10))
        self.host = tk.StringVar(value=host or (conn[0] if conn else ""))
        self.join = {}
        for addr in conn:
            st = app.spk[addr]
            row = ctk.CTkFrame(card, fg_color=PANEL, corner_radius=16)
            row.pack(fill="x", padx=12, pady=(12, 0))
            ctk.CTkLabel(row, text=st.get("title", addr), font=F("display", 17, "bold"),
                         text_color=TEXT).pack(anchor="w", padx=16, pady=(12, 0))
            ctk.CTkLabel(row, text=st.get("subtitle", ""), font=F("text", 13),
                         text_color=MUTED).pack(anchor="w", padx=16, pady=(0, 6))
            opts = ctk.CTkFrame(row, fg_color="transparent")
            opts.pack(fill="x", padx=14, pady=(0, 12))
            ctk.CTkRadioButton(opts, text="Host", variable=self.host, value=addr,
                               fg_color=RED, hover_color=RED_HOVER, text_color=TEXT,
                               command=self._sync).pack(side="left")
            var = tk.BooleanVar(value=addr in members and addr != host)
            cb = ctk.CTkCheckBox(opts, text="Join", variable=var, fg_color=RED,
                                 hover_color=RED_HOVER, text_color=TEXT)
            cb.pack(side="left", padx=(24, 0))
            self.join[addr] = (var, cb)
        if len(conn) < 2:
            ctk.CTkLabel(card, text="Connect at least two speakers that support TeamUp\n(the Rider does not) with the + button.",
                         text_color=MUTED, font=F("text", 14)).pack(pady=20)
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=(0, 18))
        ctk.CTkButton(row, text="Cancel", height=46, corner_radius=14, fg_color=PANEL,
                      hover_color=PANEL2, font=F("text", 16, "bold"),
                      command=self.destroy).pack(side="left", expand=True, fill="x", padx=(0, 6))
        ctk.CTkButton(row, text="Save team" if members else "Start team", height=46,
                      corner_radius=14, fg_color=RED, hover_color=RED_HOVER,
                      font=F("text", 16, "bold"), command=self.apply
                      ).pack(side="left", expand=True, fill="x", padx=(6, 0))
        self._sync()

    def _sync(self):
        for addr, (var, cb) in self.join.items():
            if addr == self.host.get():
                var.set(False)
                cb.configure(state="disabled")
            else:
                cb.configure(state="normal")

    def apply(self):
        host = self.host.get()
        joins = [a for a, (v, _cb) in self.join.items() if v.get() and a != host]
        if not host or not joins:
            self.app.toast("Pick a host and at least one speaker to join.")
            return
        self.app.ble.start_team(host, joins, previous=self.previous)
        self.destroy()


# ================================================================ Claude control
def control_token():
    try:
        tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if tok:
            return tok
    except Exception:
        pass
    tok = secrets.token_urlsafe(24)
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(tok, encoding="utf-8")
    return tok


class ControlServer:
    """Local HTTP endpoint (127.0.0.1 only, secret token) that the Claude bridge talks to.
    Every call is handed to the Tk thread through a queue, so the UI stays consistent."""

    def __init__(self, app):
        self.app = app
        self.token = control_token()
        self.calls = queue.Queue()
        self.httpd = None

    def start(self):
        if self.httpd:
            return True
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                if self.headers.get("X-SpeakerDeck-Token") != server.token:
                    return self._send(403, {"error": "wrong token"})
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                    tool, args = body.get("tool"), body.get("args") or {}
                except Exception as e:
                    return self._send(400, {"error": f"bad request: {e}"})
                done = threading.Event()
                box = {}
                server.calls.put((tool, args, box, done))
                if not done.wait(90):
                    return self._send(504, {"error": "SpeakerDeck did not answer in time"})
                self._send(200, box)

            def _send(self, code, obj):
                data = json.dumps(obj, default=str).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        try:
            self.httpd = ThreadingHTTPServer(("127.0.0.1", CONTROL_PORT), Handler)
        except OSError as e:
            self.app.toast(f"Claude control could not start: {e}")
            return False
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return True

    def stop(self):
        if self.httpd:
            threading.Thread(target=self.httpd.shutdown, daemon=True).start()
            self.httpd = None

    def poll_mailbox(self):
        """Pick up request-*.json files from the mailbox folder (only while Claude control is on)."""
        try:
            MAILBOX.mkdir(exist_ok=True)
            requests = sorted(MAILBOX.glob("request-*.json"))
        except OSError:
            return
        for req in requests:
            rid = req.stem[len("request-"):]
            try:
                body = json.loads(req.read_text(encoding="utf-8"))
                req.unlink()
            except Exception as e:
                try:
                    req.unlink()
                except OSError:
                    pass
                self._answer(rid, {"error": f"bad request file: {e}"})
                continue
            done = threading.Event()
            box = {}
            self.calls.put((body.get("tool"), body.get("args") or {}, box, done))

            def wait(rid=rid, box=box, done=done):
                if not done.wait(90):
                    box = {"error": "SpeakerDeck did not answer in time"}
                self._answer(rid, box)
            threading.Thread(target=wait, daemon=True).start()

    @staticmethod
    def _answer(rid, box):
        out = MAILBOX / f"response-{rid}.json"
        tmp = out.with_suffix(".tmp")
        tmp.write_text(json.dumps(box, default=str, indent=1), encoding="utf-8")
        tmp.replace(out)

    def pump(self):
        """Called from the Tk loop: run waiting calls (long BLE work goes to a worker thread)."""
        try:
            while True:
                tool, args, box, done = self.calls.get_nowait()
                fn = getattr(self.app, f"claude_{tool}", None)
                if fn is None:
                    box["error"] = f"unknown tool {tool!r}"
                    done.set()
                    continue
                if getattr(fn, "background", False):
                    def work(fn=fn, args=args, box=box, done=done):
                        try:
                            box["result"] = fn(**args)
                        except Exception as e:
                            box["error"] = f"{type(e).__name__}: {e}"
                        done.set()
                    threading.Thread(target=work, daemon=True).start()
                else:
                    try:
                        box["result"] = fn(**args)
                    except Exception as e:
                        box["error"] = f"{type(e).__name__}: {e}"
                    done.set()
        except queue.Empty:
            pass


def background(fn):
    fn.background = True
    return fn


# ================================================================ app
class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        setup_fonts(self)
        self.title("SpeakerDeck")
        self.geometry("500x940")
        self.minsize(460, 760)
        self.configure(fg_color=BG)

        self.ble = BleManager()
        self.spk = {}          # address -> dict with everything we know about that speaker
        self.found = []          # last scan result
        self.scanning = False
        self.known = load_json(KNOWN_FILE, {})       # address -> name
        self.settings = {"auto": [], **load_json(SETTINGS_FILE, {})}   # "auto": addresses
        self._autoconnect_done = False
        self._sig = None
        self._tile_keys = None
        self.log = []                          # last messages, for Claude diagnostics
        self._last_logged = {}
        self.control = ControlServer(self)
        self.presets = load_presets()
        self.collapsed = set()
        self.bars = {}           # address / ("team", host) -> VolumeBar
        self.busy = False
        self.add_sheet = None
        self.eq_addr = None
        self.selected = ("profile", 0)
        self.saved_values = None
        self._render_job = None
        self._toast_job = None

        self._build()
        self.show_page("devices")
        self.render()
        self.after(50, self._poll_events)
        self.after(400, self.start_scan)
        if self.settings.get("claude"):
            self.after(600, self.control.start)
        try:
            self._app_mtime = APP_FILE.stat().st_mtime
        except OSError:
            self._app_mtime = None
        self.after(2000, self._watch_self)
        self.after(1500, self._reconnect_after_restart)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------ layout
    def _build(self):
        self.pages = {}
        # status line + bottom navigation first, so the page area fills the rest
        self._build_bottom()
        self.stack = ctk.CTkFrame(self, fg_color=BG)
        self.stack.pack(side="top", fill="both", expand=True)

        # --- Devices
        page = ctk.CTkFrame(self.stack, fg_color=BG)
        ctk.CTkLabel(page, text="Devices", font=F("display", 44, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=26, pady=(22, 14))
        self.list = ctk.CTkScrollableFrame(page, fg_color=BG)
        self.list.pack(fill="both", expand=True, padx=8)
        self.pages["devices"] = page

        # --- Sound & EQ for one speaker
        page = ctk.CTkFrame(self.stack, fg_color=BG)
        head = ctk.CTkFrame(page, fg_color="transparent")
        head.pack(fill="x", padx=16, pady=(18, 6))
        text, gfont = glyph("back")
        ctk.CTkButton(head, text=text, font=gfont, width=44, height=44, corner_radius=22,
                      fg_color=CARD, hover_color=PANEL, command=lambda: self.show_page("devices")
                      ).pack(side="left")
        self.eq_head = ctk.CTkLabel(head, text="", font=F("display", 26, "bold"), text_color=TEXT)
        self.eq_head.pack(side="left", padx=12)
        body = ctk.CTkScrollableFrame(page, fg_color=BG)
        body.pack(fill="both", expand=True, padx=8)
        ctk.CTkLabel(body, text="Sound profiles & EQ", font=F("display", 20, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=12, pady=(6, 8))
        self.eq_card = ctk.CTkFrame(body, fg_color=CARD, corner_radius=24)
        self.eq_card.pack(fill="x", padx=8, pady=(0, 12))
        top = ctk.CTkFrame(self.eq_card, fg_color="transparent")
        top.pack(fill="x", padx=20, pady=(16, 4))
        self.eq_title = ctk.CTkLabel(top, text="", font=F("display", 22, "bold"),
                                     text_color=TEXT, cursor="hand2")
        self.eq_title.pack(side="left")
        self.eq_title.bind("<Button-1>", lambda e: self.rename_preset())
        text, gfont = glyph("trash")
        self.delete_btn = ctk.CTkButton(top, text=text, width=40, fg_color="transparent",
                                        hover_color=PANEL, font=gfont, command=self.delete_preset)
        self.eq_desc = ctk.CTkLabel(self.eq_card, text="", text_color=MUTED, wraplength=400,
                                    justify="left", font=F("text", 14))
        self.eq_desc.pack(anchor="w", padx=20, pady=(4, 6))
        self.graph = EqGraph(self.eq_card, on_change=self.on_graph_change)
        self.eq_bottom = ctk.CTkFrame(self.eq_card, fg_color="transparent")
        self.eq_bottom.pack(fill="x", padx=20, pady=(4, 16))
        self.save_btn = ctk.CTkButton(self.eq_bottom, text="Save", width=120, fg_color="transparent",
                                      border_width=2, border_color=LINE, hover_color=PANEL,
                                      text_color=TEXT, text_color_disabled="#55555a",
                                      command=self.save_preset)
        self.batt_hint = ctk.CTkLabel(self.eq_bottom, text="", text_color=MUTED, font=F("text", 14))
        self.tiles = ctk.CTkScrollableFrame(body, orientation="horizontal", height=120,
                                            fg_color="transparent")
        self.tiles.pack(fill="x", padx=4, pady=(0, 12))
        self.info_lbl = ctk.CTkLabel(body, text="", text_color=MUTED, font=F("text", 12),
                                     justify="left")
        self.info_lbl.pack(anchor="w", padx=14, pady=(0, 12))
        self.pages["eq"] = page

        # --- Settings
        page = ctk.CTkFrame(self.stack, fg_color=BG)
        ctk.CTkLabel(page, text="Settings", font=F("display", 44, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=26, pady=(22, 14))
        self.profile_body = ctk.CTkScrollableFrame(page, fg_color=BG)
        self.profile_body.pack(fill="both", expand=True, padx=8)
        self.pages["settings"] = page

        for p in self.pages.values():
            p.place(x=0, y=0, relwidth=1, relheight=1)

    def _build_bottom(self):
        self.bottom = ctk.CTkFrame(self, fg_color=BG)
        self.bottom.pack(side="bottom", fill="x")
        self.status = ctk.CTkLabel(self.bottom, text="", text_color=MUTED, anchor="w",
                                   font=F("text", 12), wraplength=440, justify="left")
        self.status.pack(fill="x", padx=26, pady=(4, 6))
        self.nav = NavBar(self.bottom, [("devices", "Devices"), ("settings", "Settings")],
                          on_select=self.show_page, on_add=self.open_add)
        self.nav.pack(fill="x", padx=22, pady=(0, 20))

    def show_page(self, name):
        self.pages[name].tkraise()
        self.page = name
        self.nav.select("devices" if name == "eq" else name)
        if name == "settings":
            self.render_profile()

    def toast(self, text):
        self.status.configure(text=text)
        self.log.append(f"{time.strftime('%H:%M:%S')}  {text}")
        del self.log[:-300]

    # ------------------------------------------------------------ state helpers
    def st(self, addr):
        return self.spk.setdefault(addr, {"vals": {}, "connected": False, "rssi": None})

    def teams(self):
        """{host: [joiners]} for teams with at least one joiner, built from what the speakers report."""
        conn = {a: s for a, s in self.spk.items() if s.get("connected")}
        hosts = [a for a, s in conn.items() if s["vals"].get("teamup_mode") == HOST]
        teams = {h: [] for h in hosts}
        for a, s in conn.items():
            if s["vals"].get("teamup_mode") != JOIN:
                continue
            ch = s.get("current_host")
            match = next((h for h in hosts if ch and ch in (conn[h].get("iso_mac"),
                                                            conn[h].get("skaa_id"))), None)
            if match is None and len(hosts) == 1:
                h = conn[hosts[0]]
                known = h.get("skaa_id") if (ch or "").startswith("SKAA:") else h.get("iso_mac")
                if not ch or not known:          # can't check it: assume the only host
                    match = hosts[0]
            if match:
                teams[match].append(a)
        return {h: j for h, j in teams.items() if j}

    def profile_of(self, addr):
        eq = self.spk.get(addr, {}).get("eq")
        if not eq:
            return "Sound", "eq"
        mode, bands = eq
        if mode == 3:
            p = next((p for p in self.presets if p["values"] == bands), None)
            return (p["name"] if p else "Custom"), "eq"
        prof = next((p for p in PROFILES if p[0] == mode), None)
        return (prof[1], prof[4]) if prof else ("Sound", "eq")

    @staticmethod
    def bars_for(rssi):
        if rssi is None:
            return 2
        return 3 if rssi > -65 else 2 if rssi > -80 else 1

    # ------------------------------------------------------------ rendering
    def render_soon(self):
        if self._render_job:
            self.after_cancel(self._render_job)
        self._render_job = self.after(120, self.render)

    def _signature(self):
        """Everything the device list shows, except volume (bars update that in place)."""
        rows = []
        for a, s in sorted(self.spk.items()):
            v = s["vals"]
            rows.append((a, s.get("connected"), s.get("connecting"), s.get("title"),
                         s.get("serial_tag"), s.get("model"), self.bars_for(s.get("rssi")),
                         v.get("teamup_mode"), v.get("stereo_role"), self.profile_of(a)))
        return (tuple(rows), tuple(sorted((h, tuple(j)) for h, j in self.teams().items())),
                frozenset(self.collapsed), self.busy)

    def render(self, force=False):
        self._render_job = None
        if any(b.dragging for b in self.bars.values()):
            self.render_soon()
            return
        sig = self._signature()
        if sig == self._sig and not force:
            return
        self._sig = sig
        old = list(self.list.winfo_children())
        self.holder = ctk.CTkFrame(self.list, fg_color=BG)   # build the new list off to the side
        self.bars = {}
        teams = self.teams()
        in_team = {a for h, j in teams.items() for a in [h] + j}
        conn = [a for a, s in self.spk.items() if s.get("connected") or s.get("connecting")]

        if not conn:
            card = ctk.CTkFrame(self.holder, fg_color=CARD, corner_radius=26)
            card.pack(fill="x", padx=8, pady=(0, 14))
            ctk.CTkLabel(card, text="No speakers yet", font=F("display", 22, "bold"),
                         text_color=TEXT).pack(anchor="w", padx=24, pady=(22, 4))
            ctk.CTkLabel(card, text="Turn your speaker on, switch Bluetooth off on your phone\n"
                                    "and tap + to add it.", justify="left",
                         text_color=MUTED, font=F("text", 14)).pack(anchor="w", padx=24, pady=(0, 22))
        else:
            for host, joins in teams.items():
                self._team_card(host, joins)
            for addr in conn:
                if addr not in in_team:
                    card = ctk.CTkFrame(self.holder, fg_color=CARD, corner_radius=26)
                    card.pack(fill="x", padx=8, pady=(0, 14))
                    self._speaker_section(card, addr, top_pad=18)
        self.holder.pack(fill="x")          # show the finished list, then drop the old one
        self.update_idletasks()
        for w in old:
            w.destroy()

    def _team_card(self, host, joins):
        members = [host] + joins
        hs = self.spk[host]
        card = ctk.CTkFrame(self.holder, fg_color=CARD, corner_radius=26)
        card.pack(fill="x", padx=8, pady=(0, 14))
        StatusRow(card, [("teamup", str(len(members))),
                         ("signal", self.bars_for(hs.get("rssi")), "bt")]
                  ).pack(fill="x", padx=22, pady=(18, 10))

        def team_volume(v):
            for a in members:
                self.on_volume(a, v)
                bar = self.bars.get(a)
                if bar:
                    bar.frac, bar.known, bar.last_drag = v / VOLUME_MAX, True, time.time()
                    bar.redraw()
        bar = VolumeBar(card, "Team", hs.get("serial_tag", ""), team_volume, team=True)
        bar.pack(fill="x", padx=22)
        vols = [self.spk[a]["vals"].get("volume") for a in members]
        vols = [v for v in vols if v is not None]
        if vols:
            bar.set_volume(max(vols), force=True)
        self.bars[("team", host)] = bar

        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=(16, 0))
        row.grid_columnconfigure((0, 1), weight=1)
        btn = dict(height=56, corner_radius=16, fg_color=PANEL, hover_color=PANEL2,
                   font=F("display", 19, "bold"), text_color=TEXT)
        state = "disabled" if self.busy else "normal"
        ctk.CTkButton(row, text="End", command=lambda: self.confirm_end(members), state=state,
                      **btn).grid(row=0, column=0, sticky="ew", padx=(0, 8))
        ctk.CTkButton(row, text="Edit", command=lambda: TeamSheet(self, host, members),
                      state=state, **btn).grid(row=0, column=1, sticky="ew", padx=(8, 8))
        text, gfont = glyph("down" if host in self.collapsed else "up")
        ctk.CTkButton(row, text=text, font=gfont, width=56, height=56, corner_radius=16,
                      fg_color="transparent", hover_color=PANEL, text_color=TEXT,
                      command=lambda: self.toggle_collapse(host)).grid(row=0, column=2)

        if host in self.collapsed:
            ctk.CTkFrame(card, fg_color="transparent", height=18).pack()
            return
        for a in members:
            ctk.CTkFrame(card, fg_color=LINE, height=1).pack(fill="x", padx=22, pady=(22, 0))
            self._speaker_section(card, a, top_pad=14)

    def _speaker_section(self, card, addr, top_pad):
        s = self.spk[addr]
        vals = s["vals"]
        mode = vals.get("teamup_mode", SOLO)
        channel = CHANNEL.get(vals.get("stereo_role", 0), "")
        parts = ([("teamup", TEAMUP.get(mode, "Solo") if mode != SOLO else "")]
                 if has(s.get("model"), "teamup") else [])
        source = "Team" if mode == JOIN else "bt"
        parts.append(("signal", self.bars_for(s.get("rssi")), source))
        if channel:
            parts.append(("text", channel))
        StatusRow(card, parts, on_more=lambda e, a=addr: self.speaker_menu(e, a)
                  ).pack(fill="x", padx=22, pady=(top_pad, 10))

        title = s.get("title") or s.get("name") or addr
        if s.get("connecting") and not s.get("connected"):
            title, sub = title, "Connecting…"
        else:
            sub = s.get("serial_tag", "")
        bar = VolumeBar(card, title, sub, lambda v, a=addr: self.on_volume(a, v),
                        model=s.get("model"))
        bar.pack(fill="x", padx=22)
        if "volume" in vals:
            bar.set_volume(vals["volume"], force=True)
        self.bars[addr] = bar

        tiles = ctk.CTkFrame(card, fg_color="transparent")
        tiles.pack(fill="x", padx=22, pady=(16, 14))
        items = []
        if has(s.get("model"), "teamup"):
            items.append(("teamup", "TeamUp", lambda a=addr: self.open_team(a)))
        name, icon = self.profile_of(addr)
        items.append((icon, name, lambda a=addr: self.open_eq(a)))
        if has(s.get("model"), "propanel"):
            items.append(("propanel", "Propanel",
                          lambda: self.toast("Propanel (XLR) settings are not in SpeakerDeck yet.")))
        for i, (icon, label, cmd) in enumerate(items):
            tiles.grid_columnconfigure(i, weight=1, uniform="tiles")
            Tile(tiles, icon, label, cmd).grid(row=0, column=i, sticky="ew",
                                                padx=(0 if i == 0 else 8, 0 if i == len(items) - 1 else 8))

    def toggle_collapse(self, host):
        self.collapsed ^= {host}
        self.render()

    def speaker_menu(self, event, addr):
        old = getattr(self, "device_sheet", None)
        if old is not None and old.winfo_exists():
            old.destroy()
        self.device_sheet = DeviceSheet(self, addr)
        self.ble.refresh_extras(addr)             # always fetch the latest values

    def confirm_end(self, members):
        sheet = Sheet(self, "End team?", height=260)
        ctk.CTkLabel(sheet, text="All speakers go back to playing on their own.",
                     text_color=MUTED, font=F("text", 14)).pack(anchor="w", padx=24)
        row = ctk.CTkFrame(sheet, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=24, side="bottom")
        ctk.CTkButton(row, text="Keep team", height=46, corner_radius=14, fg_color=PANEL,
                      hover_color=PANEL2, font=F("text", 16, "bold"), command=sheet.destroy
                      ).pack(side="left", expand=True, fill="x", padx=(0, 6))

        def end():
            self.ble.end_team(members)
            sheet.destroy()
        ctk.CTkButton(row, text="End team", height=46, corner_radius=14, fg_color=RED,
                      hover_color=RED_HOVER, font=F("text", 16, "bold"), command=end
                      ).pack(side="left", expand=True, fill="x", padx=(6, 0))

    def open_team(self, addr):
        for host, joins in self.teams().items():
            if addr in [host] + joins:
                TeamSheet(self, host, [host] + joins)
                return
        TeamSheet(self, addr)

    # ------------------------------------------------------------ profile page
    def render_profile(self):
        for w in self.profile_body.winfo_children():
            w.destroy()
        card = ctk.CTkFrame(self.profile_body, fg_color=CARD, corner_radius=24)
        card.pack(fill="x", padx=8, pady=(0, 14))
        ctk.CTkLabel(card, text="Saved speakers", font=F("display", 20, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=22, pady=(18, 4))
        ctk.CTkLabel(card, text="Switch on Auto-connect to connect a speaker as soon as "
                                "SpeakerDeck starts.", wraplength=380, justify="left",
                     text_color=MUTED, font=F("text", 13)).pack(anchor="w", padx=22, pady=(0, 8))
        if not self.known:
            ctk.CTkLabel(card, text="None yet.", text_color=MUTED,
                         font=F("text", 14)).pack(anchor="w", padx=22, pady=(0, 18))
        for addr, name in self.known.items():
            row = ctk.CTkFrame(card, fg_color=PANEL, corner_radius=14)
            row.pack(fill="x", padx=14, pady=(0, 8))
            title = self.spk.get(addr, {}).get("title")
            label = f"{title}  {name}" if title and title != name else name
            left = ctk.CTkFrame(row, fg_color="transparent")
            left.pack(side="left", fill="y", padx=14, pady=10)
            ctk.CTkLabel(left, text=label, font=F("display", 16, "bold"), text_color=TEXT
                         ).pack(anchor="w")
            ctk.CTkLabel(left, text=addr, font=F("text", 12), text_color=MUTED).pack(anchor="w")
            right = ctk.CTkFrame(row, fg_color="transparent")
            right.pack(side="right", padx=14, pady=10)
            sw = ctk.CTkSwitch(right, text="Auto-connect", text_color=TEXT, font=F("text", 13),
                               progress_color=RED, button_color=TEXT, button_hover_color=MUTED)
            sw.configure(command=lambda a=addr, w=sw: self.set_autoconnect(a, w.get()))
            sw.pack(anchor="e", pady=(0, 8))
            buttons = ctk.CTkFrame(right, fg_color="transparent")
            buttons.pack(anchor="e")
            st = self.spk.get(addr, {})
            if st.get("connected"):
                ctk.CTkButton(buttons, text="Disconnect", width=96, height=32, fg_color=PANEL2,
                              hover_color=RED_HOVER, command=lambda a=addr: self.disconnect(a)
                              ).pack(side="left", padx=(0, 6))
            elif st.get("connecting"):
                ctk.CTkButton(buttons, text="Connecting…", width=96, height=32, fg_color=PANEL2,
                              state="disabled", text_color_disabled=MUTED
                              ).pack(side="left", padx=(0, 6))
            else:
                ctk.CTkButton(buttons, text="Connect", width=96, height=32, fg_color=RED,
                              hover_color=RED_HOVER,
                              command=lambda a=addr, n=name: self.connect(a, n)
                              ).pack(side="left", padx=(0, 6))
            ctk.CTkButton(buttons, text="Forget", width=72, height=32, fg_color=PANEL2,
                          hover_color=RED_HOVER, command=lambda a=addr: self.forget(a)
                          ).pack(side="left")
            if addr in self.settings.get("auto", []):
                sw.select()
        ctk.CTkFrame(card, fg_color="transparent", height=10).pack()

        card = ctk.CTkFrame(self.profile_body, fg_color=CARD, corner_radius=24)
        card.pack(fill="x", padx=8, pady=(0, 14))
        ctk.CTkLabel(card, text="Claude", font=F("display", 20, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=22, pady=(18, 4))
        ctk.CTkLabel(card, text="Let Claude (desktop app) see and operate SpeakerDeck for help and "
                                "diagnostics. Works only on this PC. Claude can read everything and "
                                "use the normal app controls; raw speaker commands are read-only.",
                     wraplength=400, justify="left", text_color=MUTED, font=F("text", 13)
                     ).pack(anchor="w", padx=22, pady=(0, 10))
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=(0, 8))
        sw = ctk.CTkSwitch(row, text="Allow Claude to control SpeakerDeck", text_color=TEXT,
                           font=F("text", 14), progress_color=RED, button_color=TEXT,
                           button_hover_color=MUTED)
        sw.configure(command=lambda w=sw: self.set_claude(w.get()))
        sw.pack(side="left")
        if self.settings.get("claude"):
            sw.select()
        sw2 = ctk.CTkSwitch(card, text="Restart automatically when speakerdeck.py is updated",
                            text_color=TEXT, font=F("text", 13), progress_color=RED,
                            button_color=TEXT, button_hover_color=MUTED)
        sw2.configure(command=lambda w=sw2: self._set_setting("auto_restart", bool(w.get())))
        sw2.pack(anchor="w", padx=22, pady=(0, 8))
        if self.settings.get("auto_restart", True):
            sw2.select()
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=22, pady=(4, 18))
        ctk.CTkButton(row, text="Add to Claude desktop app", height=36, corner_radius=12,
                      fg_color=PANEL2, hover_color=RED_HOVER, font=F("text", 14, "bold"),
                      command=self.install_claude_bridge).pack(side="left")
        state = "on, waiting for Claude" if self.control.httpd else "off"
        ctk.CTkLabel(row, text=f"Status: {state}", text_color=MUTED,
                     font=F("text", 12)).pack(side="left", padx=12)

        card = ctk.CTkFrame(self.profile_body, fg_color=CARD, corner_radius=24)
        card.pack(fill="x", padx=8, pady=(0, 14))
        ctk.CTkLabel(card, text="About", font=F("display", 20, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=22, pady=(18, 4))
        ctk.CTkLabel(card, text="Made by Joey", font=F("display", 15, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=22, pady=(0, 4))
        ctk.CTkLabel(card, text=f"SpeakerDeck, unofficial SOUNDBOKS controller for Windows.\n"
                                f"{len(self.presets)} EQ preset(s) saved in\n{PRESET_FILE}",
                     justify="left", text_color=MUTED, font=F("text", 13)
                     ).pack(anchor="w", padx=22, pady=(0, 18))

    # ------------------------------------------------------------ automatic restart
    def _watch_self(self):
        """When a new speakerdeck.py is saved, check it and restart into it."""
        try:
            mtime = APP_FILE.stat().st_mtime
        except OSError:
            mtime = self._app_mtime
        if self._app_mtime is not None and mtime != self._app_mtime \
                and self.settings.get("auto_restart", True):
            self._app_mtime = mtime
            self.after(1200, self.restart_app)        # let the file finish writing
        self.after(2000, self._watch_self)

    def restart_app(self, reason="new version"):
        import py_compile
        import subprocess
        try:
            py_compile.compile(str(APP_FILE), doraise=True)
        except py_compile.PyCompileError as e:
            self.toast(f"New version has an error, not restarting: {str(e)[-160:]}")
            return f"not restarted: {e}"
        connected = {a: s.get("name") or a for a, s in self.spk.items() if s.get("connected")}
        save_json(RESTART_FILE, {"reconnect": connected, "page": self.page, "time": time.time(),
                                 "legacy": [a for a in connected if a in self.ble.legacy]})
        self.toast(f"Restarting SpeakerDeck ({reason})…")
        exe = Path(sys.executable)
        pyw = exe.with_name("pythonw.exe")
        cmd = [str(pyw if pyw.exists() else exe), str(APP_FILE)]
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

        def go():
            self.control.stop()
            self.ble.disconnect_all()
            self.after(1500, launch)

        def launch():
            try:
                subprocess.Popen(cmd, cwd=str(APP_FILE.parent), creationflags=flags, close_fds=True)
            except Exception as e:
                self.toast(f"Could not restart: {e}")
                return
            self.destroy()
        self.after(100, go)
        return "restarting"

    def _reconnect_after_restart(self):
        info = load_json(RESTART_FILE, {})
        if not info or time.time() - info.get("time", 0) > 120:
            return
        try:
            RESTART_FILE.unlink()
        except OSError:
            pass
        self.toast("SpeakerDeck restarted with the new version.")
        for addr in info.get("legacy", []):
            self.ble.legacy.add(addr)          # connect the older speaker the right way at once
        for addr, name in info.get("reconnect", {}).items():
            self.connect(addr, name)
        if info.get("page") in ("devices", "settings"):
            self.show_page(info["page"])

    # ------------------------------------------------------------ Claude
    def set_claude(self, on):
        self.settings["claude"] = bool(on)
        save_json(SETTINGS_FILE, self.settings)
        if on:
            ok = self.control.start()
            self.toast("Claude can now control SpeakerDeck (on this PC only)." if ok else
                       "Claude control could not start.")
        else:
            self.control.stop()
            self.toast("Claude control is off.")
        self.render_profile()

    @staticmethod
    def _claude_config_paths():
        """Claude desktop keeps its config in AppData\\Roaming\\Claude, or inside its package
        folder when it was installed from the Microsoft Store."""
        local = Path(os.environ.get("LOCALAPPDATA", Path.home()))
        paths = [Path(os.environ.get("APPDATA", Path.home())) / "Claude" / "claude_desktop_config.json",
                 local / "Claude" / "claude_desktop_config.json"]      # newer Claude desktop
        for pkg in (local / "Packages").glob("*Claude*"):
            paths.append(pkg / "LocalCache" / "Roaming" / "Claude" / "claude_desktop_config.json")
        found = [p for p in paths if p.parent.exists()]
        return found or paths[:1]

    def install_claude_bridge(self):
        """Register the bridge in Claude desktop (backup first), install 'mcp', show what's next."""
        sheet = Sheet(self, "Connect Claude", height=540)
        msg = ctk.CTkLabel(sheet, text="Working…", justify="left", wraplength=380,
                           text_color=TEXT, font=F("text", 14))
        msg.pack(anchor="w", padx=24, pady=(0, 10))
        lines = []
        if not BRIDGE_FILE.exists():
            msg.configure(text=f"{BRIDGE_FILE.name} is missing. Put it next to speakerdeck.py "
                               "and try again.")
            return
        entry = {"command": sys.executable.replace("pythonw.exe", "python.exe"),
                 "args": [str(BRIDGE_FILE)]}
        for cfg in self._claude_config_paths():
            try:
                data = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {}
                if cfg.exists():
                    cfg.with_name(cfg.name + ".backup").write_text(
                        cfg.read_text(encoding="utf-8"), encoding="utf-8")
                data.setdefault("mcpServers", {})["speakerdeck"] = entry
                cfg.parent.mkdir(parents=True, exist_ok=True)
                cfg.write_text(json.dumps(data, indent=2), encoding="utf-8")
                lines.append(f"✓ Added to Claude's settings:\n   {cfg}")
            except Exception as e:
                lines.append(f"✗ Could not update {cfg}: {e}")
        lines.append("… Installing the bridge library (mcp), this can take a minute…")
        msg.configure(text="\n\n".join(lines))

        def install():
            import subprocess
            try:
                r = subprocess.run([entry["command"], "-m", "pip", "install", "--user",
                                    "--disable-pip-version-check", "mcp"],
                                   capture_output=True, text=True, timeout=600,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                ok, tail = r.returncode == 0, (r.stderr or r.stdout).strip()[-300:]
            except Exception as e:
                ok, tail = False, str(e)

            result["done"] = (ok, tail)
        result = {}

        def check():
            if "done" not in result:
                self.after(400, check)
                return
            ok, tail = result["done"]
            if not msg.winfo_exists():
                return
            lines[-1] = ("✓ Bridge library installed." if ok else
                         f"✗ Installing 'mcp' failed. Run in a command prompt:\n"
                         f"   python -m pip install mcp\n{tail}")
            lines.append("Last step: fully quit the Claude desktop app (also via the icon "
                         "next to the clock, right-click → Quit) and start it again.")
            msg.configure(text="\n\n".join(lines))
        threading.Thread(target=install, daemon=True).start()
        self.after(400, check)
        ctk.CTkButton(sheet, text="Close", height=44, corner_radius=14, fg_color=PANEL,
                      hover_color=PANEL2, font=F("text", 15, "bold"), command=sheet.destroy
                      ).pack(side="bottom", fill="x", padx=16, pady=18)

    def _addr(self, address):
        """Accept an address, '#serial' or a model name."""
        if address in self.spk:
            return address
        for a, s in self.spk.items():
            if address.lstrip("#") in (s.get("serial_tag") or "") or address.lower() == \
                    (s.get("title") or "").lower():
                return a
        raise ValueError(f"unknown speaker {address!r}")

    def claude_state(self):
        speakers = {}
        for a, s in self.spk.items():
            speakers[a] = {k: v for k, v in s.items()}
            speakers[a]["volume_percent"] = round(s["vals"].get("volume", 0) / VOLUME_MAX * 100) \
                if "volume" in s["vals"] else None
        return {"speakers": speakers, "teams": self.teams(), "page": self.page,
                "scan": self.found, "settings": self.settings, "known": self.known,
                "presets": self.presets, "busy": self.busy}

    def claude_log(self, lines=80):
        return self.log[-int(lines):]

    @background
    def claude_scan(self, show_all=False):
        self.scanning = True
        self.ble.scan(show_all=show_all)
        for _ in range(100):
            time.sleep(0.1)
            if not self.scanning:
                break
        return self.found

    def claude_connect(self, address, name=None):
        self.connect(address, name or self.known.get(address) or address)
        return "connecting; check claude_state in a few seconds"

    def claude_disconnect(self, address):
        self.disconnect(self._addr(address))
        return "disconnecting"

    def claude_set_volume(self, address, percent):
        a = self._addr(address)
        v = round(max(0, min(100, float(percent))) / 100 * VOLUME_MAX)
        self.on_volume(a, v)
        bar = self.bars.get(a)
        if bar:
            bar.set_volume(v, force=True)
        return f"volume {percent}% ({v}/{VOLUME_MAX})"

    def claude_set_profile(self, address, profile):
        a = self._addr(address)
        prof = next((p for p in PROFILES if p[1].lower() == profile.lower()), None)
        if prof:
            self.ble.set_eq(a, prof[0], [EQ_MID] * EQ_BANDS)
            self.st(a)["eq"] = (prof[0], [])
        else:
            pre = next((p for p in self.presets if p["name"].lower() == profile.lower()), None)
            if not pre:
                raise ValueError("profile must be Bass+, Outdoor, Indoor or a saved preset name")
            self.ble.set_eq(a, 3, pre["values"])
            self.st(a)["eq"] = (3, list(pre["values"]))
        self.render_soon()
        return f"profile {profile}"

    def claude_set_eq_bands(self, address, db_values):
        a = self._addr(address)
        if len(db_values) != EQ_BANDS:
            raise ValueError(f"give {EQ_BANDS} values in dB (-10..+10), bass to treble")
        vals = [from_db(float(d)) for d in db_values]
        self.ble.set_eq(a, 3, vals)
        self.st(a)["eq"] = (3, vals)
        self.render_soon()
        return {"sent": vals}

    def claude_set_channel(self, address, channel):
        roles = {"mono": 0, "stereo": 0, "left": 1, "l": 1, "right": 2, "r": 2}
        a = self._addr(address)
        self.ble.set_channel(a, roles[str(channel).lower()])
        return f"channel {channel}"

    def claude_start_team(self, host, joins):
        h = self._addr(host)
        self.ble.start_team(h, [self._addr(j) for j in joins])
        return "starting team; follow progress with claude_log"

    def claude_end_team(self, members):
        self.ble.end_team([self._addr(m) for m in members])
        return "ending team"

    def claude_set_skaa_pro(self, address, on):
        self.ble.set_skaa_pro(self._addr(address), bool(on))
        return "sent"

    def claude_set_speaker_autoconnect(self, address, on):
        self.ble.set_bt_autoconnect(self._addr(address), bool(on))
        return "sent"

    def claude_refresh_settings(self, address):
        self.ble.refresh_extras(self._addr(address))
        return "re-reading SKAA Pro mode and autoconnect; check claude_state / claude_log"

    def claude_power_off(self, address, confirm=False):
        if confirm is not True:
            raise PermissionError("pass confirm=true, and only after the user agreed")
        self.ble.power_off(self._addr(address))
        return "turning off"

    def claude_show(self, page, address=None):
        if page == "eq":
            self.open_eq(self._addr(address))
        elif page == "device":
            self.speaker_menu(None, self._addr(address))
        else:
            self.show_page(page)
        return f"showing {page}"

    @background
    def claude_list_characteristics(self, address):
        return self.ble.run(self.ble.list_characteristics(self._addr(address)))

    @background
    def claude_read_characteristic(self, address, uuid):
        return self.ble.run(self.ble.read_characteristic(self._addr(address), uuid))

    @background
    def claude_legacy_get(self, address, command="gu2"):
        """Older speakers: send a read-only serial command (gu2 / gus) and return the raw answer."""
        a = self._addr(address)
        sp = self.ble.speakers.get(a)
        if not sp or not sp.legacy or not sp.connected:
            raise ValueError("needs a connected older (legacy) speaker")
        return self.ble.run(sp.serial_get(command), timeout=20)

    @background
    def claude_rpc_get(self, address, service, method, payload_hex=""):
        return self.ble.run(self.ble.rpc_get(self._addr(address), service, method, payload_hex))

    def claude_restart(self):
        """Restart SpeakerDeck (reconnects the connected speakers)."""
        return self.restart_app("asked by Claude")

    def claude_app_info(self):
        import platform
        try:
            import bleak
            bv = getattr(bleak, "__version__", "?")
        except Exception:
            bv = "?"
        return {"app_version": APP_VERSION, "file": str(APP_FILE),
                "file_modified": time.ctime(APP_FILE.stat().st_mtime),
                "python": platform.python_version(), "executable": sys.executable,
                "platform": platform.platform(), "bleak": bv,
                "customtkinter": getattr(ctk, "__version__", "?"),
                "control_server": bool(self.control.httpd), "settings": self.settings}

    @background
    def claude_connection_info(self, address):
        a = self._addr(address)
        sp = self.ble.speakers.get(a)
        if not sp:
            raise ValueError("speaker not known")
        info = {"connected": sp.connected, "legacy": sp.legacy, "name": sp.name,
                "way_that_worked": str(self.ble.ways.get(a)), "in_scan_as_legacy": a in self.ble.legacy}
        if sp.legacy:
            info.update(polled=sorted(sp.poll), characteristics=len(sp.chars),
                        services_open=len(getattr(sp, "services", [])))
        elif sp.client:
            info.update(mtu=getattr(sp.client, "mtu_size", None), eq_mode=sp.eq_mode,
                        skaa_interface=getattr(sp, "_skaa_if", None))
        return info

    @background
    def claude_read_all(self, address):
        """Read every readable characteristic of a speaker in one go."""
        a = self._addr(address)
        out = {}
        for ch in self.ble.run(self.ble.list_characteristics(a)):
            props = ch["props"]
            readable = ("read" in props) if isinstance(props, list) else bool(int(props) & 2)
            if not readable or ch["uuid"].lower() == RPC_RX:
                continue
            try:
                out[ch["uuid"]] = self.ble.run(self.ble.read_characteristic(a, ch["uuid"]), 10)
            except Exception as e:
                out[ch["uuid"]] = {"error": f"{type(e).__name__}: {e}"}
        return out

    @background
    def claude_rpc_survey(self, address):
        """Ask a newer speaker every known read-only RPC question and report what it supports."""
        a = self._addr(address)
        questions = [
            ("AudioControlService", "GetEqMode", ""), ("AudioControlService", "GetEqBands", ""),
            ("DeviceInformationService", "GetProductModel", ""),
            ("DeviceInformationService", "GetFirmwareVersion", ""),
            ("DeviceInformationService", "GetHardwareRevision", ""),
            ("DeviceInformationService", "GetSerialNumber", ""),
            ("DeviceInformationService", "GetBTMacAddress", "0802"),
            ("DeviceInformationService", "GetSkaaId", ""),
            ("BluetoothConfigService", "GetBluetoothAutoconnectStatus", ""),
            ("TeamUpService", "GetTeamUpMode", ""), ("TeamUpService", "GetTeamUpParams", ""),
            ("TeamUpService", "ListTeamUpInterfaces", ""),
            ("SystemService", "GetSystemState", ""), ("SystemService", "GetPowerState", ""),
        ]
        out = {}
        for service, method, payload in questions:
            try:
                r = self.ble.run(self.ble.rpc_get(a, service, method, payload), 15)
                out[f"{service}.{method}"] = {"status": r["status_name"], "payload": r["payload_hex"]}
            except Exception as e:
                out[f"{service}.{method}"] = {"error": f"{type(e).__name__}: {e}"}
        return out

    @background
    def claude_watch(self, address=None, seconds=10):
        """Record everything a speaker reports for some seconds (change things meanwhile)."""
        seconds = max(1, min(60, float(seconds)))
        a = self._addr(address) if address else None
        start = len(self.log)
        time.sleep(seconds)
        lines = self.log[start:] if len(self.log) >= start else self.log[-200:]
        if a is None:
            return lines
        name = self.spk.get(a, {}).get("name") or a
        return [l for l in lines if a in l or name in l]

    def claude_screenshot(self, to_file=False):
        try:
            from PIL import ImageGrab
        except ImportError:
            raise RuntimeError("needs Pillow: python -m pip install pillow")
        import base64
        import io
        x, y = self.winfo_rootx(), self.winfo_rooty()
        img = ImageGrab.grab((x, y, x + self.winfo_width(), y + self.winfo_height()))
        if to_file:
            MAILBOX.mkdir(exist_ok=True)
            path = MAILBOX / f"screenshot-{time.strftime('%H%M%S')}.png"
            img.save(path, "PNG")
            return {"file": str(path)}
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return {"png_base64": base64.b64encode(buf.getvalue()).decode()}

    def _set_setting(self, key, value):
        self.settings[key] = value
        save_json(SETTINGS_FILE, self.settings)

    def set_autoconnect(self, addr, on):
        auto = [a for a in self.settings.get("auto", []) if a != addr]
        if on:
            auto.append(addr)
        self.settings["auto"] = auto
        save_json(SETTINGS_FILE, self.settings)
        name = self.spk.get(addr, {}).get("title") or self.known.get(addr, addr)
        self.toast(f"{name} will connect when SpeakerDeck starts." if on else
                   f"{name} only connects when you add it with +.")

    # ------------------------------------------------------------ EQ page
    def open_eq(self, addr):
        s = self.spk.get(addr)
        if not s or not s.get("connected"):
            return
        self.eq_addr = addr
        self.eq_head.configure(text=s.get("title") or addr)
        self.info_lbl.configure(text=s.get("info_text", ""))
        eq = s.get("eq")
        self.show_page("eq")
        if eq:
            self.show_eq(*eq)
        else:
            self.select_profile(0, send=False)

    def show_eq(self, mode, bands):
        if mode != 3:
            if any(p[0] == mode for p in PROFILES):
                self.select_profile(mode, send=False)
            return
        if len(bands) != EQ_BANDS:
            return
        match = next((p for p in self.presets if p["values"] == bands), None)
        if match is None:
            name = "Speaker EQ"
            self.presets = [p for p in self.presets if p["name"] != name]
            self.presets.append({"name": name, "values": bands})
            save_json(PRESET_FILE, self.presets)
            match = self.presets[-1]
        self.select_preset(match["name"], send=False)

    def _refresh_tiles(self):
        items = [(("profile", t), name, (lambda t=t: self.select_profile(t)), icon)
                 for t, name, _d, _b, icon in PROFILES]
        items += [(("preset", p["name"]), p["name"], (lambda n=p["name"]: self.select_preset(n)), "eq")
                  for p in self.presets]
        items.append((("new", ""), "New", self.new_preset, "add"))
        keys = [k for k, *_ in items]
        if keys != self._tile_keys:                     # list changed: rebuild once
            for w in self.tiles.winfo_children():
                w.destroy()
            self._tile_widgets = {}
            for key, label, cmd, icon in items:
                t = Tile(self.tiles, icon, label, cmd, bg=BG)
                t.configure(width=104)
                t.pack(side="left", padx=5)
                self._tile_widgets[key] = t
            self._tile_keys = keys
        for key, t in self._tile_widgets.items():      # otherwise just move the highlight
            on = key == self.selected
            if t.selected != on:
                t.selected = on
                t.redraw()

    def _remember_eq(self, mode, bands):
        if self.eq_addr in self.spk:
            self.spk[self.eq_addr]["eq"] = (mode, list(bands))
            self.render_soon()

    def select_profile(self, eq_type, send=True):
        self.selected = ("profile", eq_type)
        _t, name, desc, batt, _i = next(p for p in PROFILES if p[0] == eq_type)
        self.eq_title.configure(text=name, font=F("display", 22, "bold"))
        self.eq_desc.configure(text=desc)
        self.eq_desc.pack(anchor="w", padx=20, pady=(4, 6), before=self.eq_bottom)
        self.delete_btn.pack_forget()
        self.graph.pack_forget()
        self.save_btn.pack_forget()
        self.batt_hint.configure(text=f"Battery at max volume: {batt}")
        self.batt_hint.pack(anchor="w")
        self._refresh_tiles()
        if send and self.eq_addr:
            self.ble.set_eq(self.eq_addr, eq_type, [EQ_MID] * EQ_BANDS)
            self._remember_eq(eq_type, [])

    def select_preset(self, name, send=True):
        preset = next((p for p in self.presets if p["name"] == name), None)
        if preset is None:
            return
        self.selected = ("preset", name)
        self.saved_values = list(preset["values"])
        self.eq_title.configure(text=name, font=F("display", 22, "bold underline"))
        self.eq_desc.pack_forget()
        self.delete_btn.pack(side="right")
        self.batt_hint.pack_forget()
        self.graph.pack(fill="x", padx=8, pady=(4, 4), before=self.eq_bottom)
        self.save_btn.pack()
        self.graph.set_values(preset["values"])
        self._update_save_state()
        self._refresh_tiles()
        if send and self.eq_addr:
            self.ble.set_eq(self.eq_addr, 3, preset["values"])
            self._remember_eq(3, preset["values"])

    def on_graph_change(self, values, final):
        if self.eq_addr:
            self.ble.set_eq(self.eq_addr, 3, values)       # live, like the phone app
            if final:
                self._remember_eq(3, values)
        self._update_save_state()

    def _update_save_state(self):
        dirty = self.graph.values != self.saved_values
        self.save_btn.configure(state="normal" if dirty else "disabled",
                                border_color=RED if dirty else LINE)

    def save_preset(self):
        _kind, name = self.selected
        for p in self.presets:
            if p["name"] == name:
                p["values"] = list(self.graph.values)
        save_json(PRESET_FILE, self.presets)
        self.saved_values = list(self.graph.values)
        self._update_save_state()
        self.render_soon()
        self.toast(f"Saved '{name}'.")

    def new_preset(self):
        name = (ctk.CTkInputDialog(text="Name for the new EQ preset:", title="New preset")
                .get_input() or "").strip()
        if not name:
            return
        if any(p["name"] == name for p in self.presets) or name in [p[1] for p in PROFILES]:
            self.toast(f"'{name}' already exists.")
            return
        self.presets.append({"name": name, "values": [EQ_MID] * EQ_BANDS})
        save_json(PRESET_FILE, self.presets)
        self.select_preset(name)

    def rename_preset(self):
        kind, old = self.selected
        if kind != "preset":
            return
        new = (ctk.CTkInputDialog(text="New name:", title="Rename preset").get_input() or "").strip()
        if not new or new == old or any(p["name"] == new for p in self.presets):
            return
        for p in self.presets:
            if p["name"] == old:
                p["name"] = new
        save_json(PRESET_FILE, self.presets)
        self.selected = ("preset", new)
        self.eq_title.configure(text=new)
        self._refresh_tiles()
        self.render_soon()

    def delete_preset(self):
        kind, name = self.selected
        if kind != "preset":
            return
        self.presets = [p for p in self.presets if p["name"] != name]
        save_json(PRESET_FILE, self.presets)
        self.select_profile(0)

    # ------------------------------------------------------------ actions
    def start_scan(self):
        self.scanning = True
        self.ble.scan()

    def open_add(self):
        if self.add_sheet and self.add_sheet.winfo_exists():
            self.add_sheet.focus()
            return
        self.add_sheet = AddSheet(self)

    def connect(self, addr, name, rssi=None):
        s = self.st(addr)
        s["name"] = s.get("name") or name
        s["title"] = s.get("title") or name
        if rssi is not None:
            s["rssi"] = rssi
        s["connecting"] = True
        self.ble.connect(addr, name)
        self.render_soon()
        self._refresh_settings()
        if self.add_sheet and self.add_sheet.winfo_exists():
            self.add_sheet.refresh()

    def disconnect(self, addr):
        self.ble.disconnect(addr)

    def _refresh_settings(self):
        if self.page == "settings":
            self.render_profile()

    def forget(self, addr):
        self.known.pop(addr, None)
        save_json(KNOWN_FILE, self.known)
        if addr in self.settings.get("auto", []):
            self.settings["auto"].remove(addr)
            save_json(SETTINGS_FILE, self.settings)
        self.ble.disconnect(addr)
        if self.page == "settings":
            self.render_profile()

    def on_volume(self, addr, v):
        self.st(addr)["vals"]["volume"] = v
        self.ble.set_volume(addr, v)

    def _on_close(self):
        self.control.stop()
        self.ble.disconnect_all()
        self.after(500, self.destroy)

    # ------------------------------------------------------------ events from BLE
    def _poll_events(self):
        while True:
            try:
                kind, data = self.ble.events.get_nowait()
            except queue.Empty:
                break
            try:
                if kind != "status":
                    first = data[0] if data and isinstance(data[0], str) else None
                    key = repr((kind, first, data[1] if kind == "value" else None))
                    val = repr(data)
                    if self._last_logged.get(key) != val:      # only log real changes
                        self._last_logged[key] = val
                        self.log.append(f"{time.strftime('%H:%M:%S')}  event {kind} {data}")
                getattr(self, f"ev_{kind}")(*data)
            except Exception as e:                           # one bad event must not stop the rest
                self.log.append(f"{time.strftime('%H:%M:%S')}  ERROR handling {kind}: "
                                f"{type(e).__name__}: {e}")
        try:
            self.control.pump()
            self._mail_tick = getattr(self, "_mail_tick", 0) + 1
            if self.settings.get("claude") and self._mail_tick % 10 == 0:     # every ~0.5 s
                self.control.poll_mailbox()
        except Exception as e:
            self.log.append(f"{time.strftime('%H:%M:%S')}  ERROR in control: {e}")
        finally:
            self.after(50, self._poll_events)

    def ev_status(self, text):
        self.toast(text)

    def ev_busy(self, on):
        self.busy = on
        self.render_soon()

    def ev_scan_result(self, speakers):
        self.scanning = False
        self.found = speakers
        for name, addr, rssi, _b in speakers:
            if addr in self.spk:
                self.spk[addr]["rssi"] = rssi
            if addr in self.settings.get("auto", []) and not self._autoconnect_done \
                    and addr in self.known and not self.spk.get(addr, {}).get("connected") \
                    and not self.spk.get(addr, {}).get("connecting"):
                self.connect(addr, self.known[addr], rssi)
        self._autoconnect_done = True        # only right after start, not on every scan
        if self.add_sheet and self.add_sheet.winfo_exists():
            self.add_sheet.refresh()

    def ev_connected(self, addr, name):
        s = self.st(addr)
        s.update(connected=True, connecting=False)
        s.setdefault("name", name)
        s.setdefault("title", name)
        self.known[addr] = name
        save_json(KNOWN_FILE, self.known)
        self.render_soon()
        self._refresh_settings()
        if self.add_sheet and self.add_sheet.winfo_exists():
            self.add_sheet.refresh()

    def ev_disconnected(self, addr):
        s = self.st(addr)
        was = s.get("connected") or s.get("connecting")
        s.update(connected=False, connecting=False)
        if was:
            self.toast(f"{s.get('title', addr)} disconnected.")
        if self.eq_addr == addr and self.page == "eq":
            self.show_page("devices")
        self.render_soon()
        self._refresh_settings()
        if self.add_sheet and self.add_sheet.winfo_exists():
            self.add_sheet.refresh()

    def ev_info(self, addr, info):
        s = self.st(addr)
        model = info.get("model", b"")
        code = model[0] if model else None
        s["model"] = code
        s["legacy"] = bool(info.get("legacy"))
        serial = info.get("serial", b"").rstrip(b"\0").decode(errors="replace").strip()
        fw = ".".join(str(b) for b in info.get("firmware", b"")) or "?"
        s["title"] = MODELS.get(code, s.get("name") or "Speaker")
        s["serial_tag"] = ("#" + serial.lstrip("#")) if serial else (s.get("name") or "")
        s["subtitle"] = f"{s['serial_tag']}"
        s["info_text"] = (f"{MODELS.get(code, f'model code {code}')}   ·   serial {serial or '?'}"
                          f"   ·   firmware {fw}\n{addr}")
        self.render_soon()
        self._refresh_settings()

    def ev_value(self, addr, key, data):
        if not data:
            return
        s = self.st(addr)
        v = data[0]
        old = s["vals"].get(key)
        s["vals"][key] = v
        if key == "volume":
            bar = self.bars.get(addr)
            if bar:
                bar.set_volume(v)
            for (kind, host), tbar in ((k, b) for k, b in self.bars.items() if isinstance(k, tuple)):
                members = [host] + self.teams().get(host, [])
                if addr in members:
                    vols = [self.spk[a]["vals"].get("volume", 0) for a in members]
                    tbar.set_volume(max(vols))
        elif old != v:
            self.render_soon()

    def ev_current_host(self, addr, mac):
        s = self.st(addr)
        if s.get("current_host") != mac:
            s["current_host"] = mac
            self.render_soon()

    def ev_bt_autoconnect(self, addr, on):
        s = self.st(addr)
        s["bt_autoconnect"] = on
        s.pop("bt_autoconnect_error", None)
        self._refresh_sheet(addr)

    def ev_skaa_pro(self, addr, on):
        s = self.st(addr)
        s["skaa_pro"] = on
        s.pop("skaa_pro_error", None)
        self._refresh_sheet(addr)

    def ev_skaa_pro_error(self, addr, why):
        self.st(addr)["skaa_pro_error"] = why
        self._refresh_sheet(addr)

    def ev_bt_autoconnect_error(self, addr, why):
        self.st(addr)["bt_autoconnect_error"] = why
        self._refresh_sheet(addr)

    def _refresh_sheet(self, addr):
        sheet = getattr(self, "device_sheet", None)
        if sheet is not None and sheet.winfo_exists() and sheet.addr == addr:
            sheet.build()

    def ev_skaa_id(self, addr, sid):
        self.st(addr)["skaa_id"] = sid
        self.render_soon()

    def ev_iso_mac(self, addr, mac):
        self.st(addr)["iso_mac"] = mac
        self.render_soon()

    def ev_eq(self, addr, mode, bands):
        self.st(addr)["eq"] = (mode, list(bands))
        if self.page == "eq" and self.eq_addr == addr:
            self.show_eq(mode, bands)
        self.render_soon()


if __name__ == "__main__":
    App().mainloop()
