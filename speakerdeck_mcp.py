"""
SpeakerDeck bridge for Claude (MCP server, stdio).

The Claude desktop app starts this script. It forwards Claude's tool calls to the running
SpeakerDeck app over 127.0.0.1 with a secret token. SpeakerDeck must be running, with
Settings -> Claude -> "Allow Claude to control SpeakerDeck" switched on.

Install once:  python -m pip install mcp
SpeakerDeck's "Add to Claude desktop app" button registers this file in Claude's settings.
"""
import base64
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

try:                                    # mcp 2.x
    from mcp.server.mcpserver import Image, MCPServer as FastMCP
except ImportError:                     # mcp 1.x
    from mcp.server.fastmcp import FastMCP, Image

PORT = 47811
TOKEN_FILE = Path(os.environ.get("APPDATA", Path.home())) / "SpeakerDeck" / "claude_token.txt"

mcp = FastMCP("speakerdeck", instructions=(
    "Controls SpeakerDeck, an unofficial Windows app for SOUNDBOKS speakers, on the user's PC. "
    "Start with speakerdeck_state. Speakers can be named by Bluetooth address, '#serial' or model "
    "name. Changes are sent to real speakers: tell the user what you are about to change. "
    "Never turn a speaker off without the user's clear agreement."))


def call(tool, **args):
    try:
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        raise RuntimeError("SpeakerDeck has not set up Claude control yet. Open SpeakerDeck -> "
                           "Settings -> Claude and switch it on.")
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/call", method="POST",
        data=json.dumps({"tool": tool, "args": args}).encode(),
        headers={"Content-Type": "application/json", "X-SpeakerDeck-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=100) as r:
            box = json.loads(r.read())
    except urllib.error.URLError as e:
        raise RuntimeError("Can't reach SpeakerDeck. Is it running, with Settings -> Claude -> "
                           f"'Allow Claude to control SpeakerDeck' on? ({e})")
    if "error" in box:
        raise RuntimeError(box["error"])
    return box.get("result")


@mcp.tool()
def speakerdeck_state() -> dict:
    """Everything SpeakerDeck knows: speakers (connection, model, volume, EQ, TeamUp mode,
    channel, SKAA Pro, autoconnect, errors), teams, last scan, settings and presets."""
    return call("state")


@mcp.tool()
def speakerdeck_log(lines: int = 80) -> list:
    """Last status messages and events from SpeakerDeck (newest last)."""
    return call("log", lines=lines)


@mcp.tool()
def speakerdeck_screenshot() -> Image:
    """Screenshot of the SpeakerDeck window."""
    res = call("screenshot")
    return Image(data=base64.b64decode(res["png_base64"]), format="png")


@mcp.tool()
def speakerdeck_scan(show_all: bool = False) -> list:
    """Scan ~6 s for speakers. Returns [name, address, rssi, is_soundboks]."""
    return call("scan", show_all=show_all)


@mcp.tool()
def speakerdeck_connect(address: str, name: str = "") -> str:
    """Connect to a speaker by Bluetooth address (from scan or state)."""
    return call("connect", address=address, name=name or None)


@mcp.tool()
def speakerdeck_disconnect(speaker: str) -> str:
    """Disconnect SpeakerDeck from a speaker (music keeps playing)."""
    return call("disconnect", address=speaker)


@mcp.tool()
def speakerdeck_set_volume(speaker: str, percent: float) -> str:
    """Set a speaker's volume, 0-100 %."""
    return call("set_volume", address=speaker, percent=percent)


@mcp.tool()
def speakerdeck_set_profile(speaker: str, profile: str) -> str:
    """Sound profile: 'Bass+', 'Outdoor', 'Indoor' or the name of a saved EQ preset."""
    return call("set_profile", address=speaker, profile=profile)


@mcp.tool()
def speakerdeck_set_eq_bands(speaker: str, db_values: list[float]) -> dict:
    """Custom EQ: 6 values in dB from -10 to +10, bass to treble."""
    return call("set_eq_bands", address=speaker, db_values=db_values)


@mcp.tool()
def speakerdeck_set_channel(speaker: str, channel: str) -> str:
    """Stereo role: 'left', 'right' or 'mono'."""
    return call("set_channel", address=speaker, channel=channel)


@mcp.tool()
def speakerdeck_start_team(host: str, joins: list[str]) -> str:
    """TeamUp: make `host` the host and let the `joins` speakers join it."""
    return call("start_team", host=host, joins=joins)


@mcp.tool()
def speakerdeck_end_team(members: list[str]) -> str:
    """End a team: all given speakers go back to solo."""
    return call("end_team", members=members)


@mcp.tool()
def speakerdeck_set_skaa_pro(speaker: str, on: bool) -> str:
    """Turn SKAA Pro mode on/off (newer speakers)."""
    return call("set_skaa_pro", address=speaker, on=on)


@mcp.tool()
def speakerdeck_set_speaker_autoconnect(speaker: str, on: bool) -> str:
    """The speaker's own Bluetooth autoconnect to the last audio device (newer speakers)."""
    return call("set_speaker_autoconnect", address=speaker, on=on)


@mcp.tool()
def speakerdeck_refresh_settings(speaker: str) -> str:
    """Read SKAA Pro mode and autoconnect again from the speaker."""
    return call("refresh_settings", address=speaker)


@mcp.tool()
def speakerdeck_power_off(speaker: str, confirm: bool = False) -> str:
    """Turn a speaker off. Only with confirm=true after the user explicitly agreed."""
    return call("power_off", address=speaker, confirm=confirm)


@mcp.tool()
def speakerdeck_show(page: str, speaker: str = "") -> str:
    """Show a screen in the app: 'devices', 'settings', 'eq' (needs speaker) or 'device'
    (the ••• sheet, needs speaker)."""
    return call("show", page=page, address=speaker or None)


@mcp.tool()
def speakerdeck_list_characteristics(speaker: str) -> list:
    """Diagnostics: all Bluetooth characteristics of a connected speaker."""
    return call("list_characteristics", address=speaker)


@mcp.tool()
def speakerdeck_read_characteristic(speaker: str, uuid: str) -> dict:
    """Diagnostics: read one characteristic (hex, decimal, text)."""
    return call("read_characteristic", address=speaker, uuid=uuid)


@mcp.tool()
def speakerdeck_rpc_get(speaker: str, service: str, method: str, payload_hex: str = "") -> dict:
    """Diagnostics: ask a newer speaker a bifrost RPC question. Only Get…/List… methods, e.g.
    service 'TeamUpService' method 'ListTeamUpInterfaces', or 'DeviceInformationService'
    'GetFirmwareVersion'. payload_hex is the protobuf request (often empty)."""
    return call("rpc_get", address=speaker, service=service, method=method,
                payload_hex=payload_hex)


@mcp.tool()
def speakerdeck_app_info() -> dict:
    """SpeakerDeck version, Python/bleak versions, settings and whether control is on."""
    return call("app_info")


@mcp.tool()
def speakerdeck_connection_info(speaker: str) -> dict:
    """How a speaker is connected (legacy or not, MTU, polled values, way of connecting)."""
    return call("connection_info", address=speaker)


@mcp.tool()
def speakerdeck_read_all(speaker: str) -> dict:
    """Diagnostics: read every readable characteristic of a speaker at once."""
    return call("read_all", address=speaker)


@mcp.tool()
def speakerdeck_rpc_survey(speaker: str) -> dict:
    """Diagnostics: ask a newer speaker every known read-only RPC question."""
    return call("rpc_survey", address=speaker)


@mcp.tool()
def speakerdeck_watch(seconds: float = 10, speaker: str = "") -> list:
    """Record what speakers report for some seconds (change something meanwhile)."""
    return call("watch", address=speaker or None, seconds=seconds)


@mcp.tool()
def speakerdeck_legacy_get(speaker: str, command: str = "gu2") -> dict:
    """Older speakers: send a read-only serial command ('gu2' or 'gus') and get the raw answer."""
    return call("legacy_get", address=speaker, command=command)


@mcp.tool()
def speakerdeck_restart() -> str:
    """Restart SpeakerDeck; connected speakers are reconnected."""
    return call("restart")


@mcp.tool()
def speakerdeck_call(tool: str, args: dict | None = None):
    """Advanced: call any SpeakerDeck command by name (for commands newer than this bridge)."""
    return call(tool, **(args or {}))


if __name__ == "__main__":
    mcp.run()
