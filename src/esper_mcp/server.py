"""
Esper MDM MCP Server

Exposes Esper fleet management as AI tools via the Model Context Protocol.
All Esper REST API calls are made directly — no espercli dependency.

Required environment variables:
    ESPER_ENVIRONMENT    - Your Esper environment name (e.g. "ncpfe")
    ESPER_API_KEY        - Your Esper API key
    ESPER_ENTERPRISE_ID  - Your enterprise UUID
"""

import json
import os
from ast import literal_eval
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("Esper Fleet Management")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _creds() -> tuple[str, str, str]:
    """Return (environment, api_key, enterprise_id) from env vars.

    Raises ValueError if any required variable is missing.
    """
    env = os.environ.get("ESPER_ENVIRONMENT", "")
    key = os.environ.get("ESPER_API_KEY", "")
    eid = os.environ.get("ESPER_ENTERPRISE_ID", "")
    if not all([env, key, eid]):
        raise ValueError(
            "Missing required env vars: ESPER_ENVIRONMENT, ESPER_API_KEY, ESPER_ENTERPRISE_ID"
        )
    return env, key, eid


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------


def _get(environment: str, api_key: str, path: str, **params) -> dict:
    """Issue a GET request to the Esper API.

    Args:
        environment: Esper environment name.
        api_key: Bearer token.
        path: URL path, starting with '/'. Will be appended to the base URL.
        **params: Query parameters; None-valued keys are omitted.

    Returns:
        Parsed JSON response as a dict.
    """
    url = f"https://{environment}-api.esper.cloud/api{path}"
    r = requests.get(
        url,
        headers={"Authorization": f"Bearer {api_key}"},
        params={k: v for k, v in params.items() if v is not None},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()


def _post(environment: str, api_key: str, path: str, body: dict) -> dict:
    """Issue a POST request to the Esper API.

    Args:
        environment: Esper environment name.
        api_key: Bearer token.
        path: URL path, starting with '/'.
        body: JSON body dict.

    Returns:
        Parsed JSON response as a dict.
    """
    url = f"https://{environment}-api.esper.cloud/api{path}"
    r = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json=body,
        timeout=15,
    )
    r.raise_for_status()
    return r.json()


def _patch(environment: str, api_key: str, path: str, body: dict) -> dict:
    """Issue a PATCH request to the Esper API.

    Args:
        environment: Esper environment name.
        api_key: Bearer token.
        path: URL path, starting with '/'.
        body: JSON body dict.

    Returns:
        Parsed JSON response as a dict.
    """
    url = f"https://{environment}-api.esper.cloud/api{path}"
    r = requests.patch(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json=body,
        timeout=15,
    )
    r.raise_for_status()
    return r.json()


def _delete(environment: str, api_key: str, path: str) -> int:
    """Issue a DELETE request to the Esper API.

    Args:
        environment: Esper environment name.
        api_key: Bearer token.
        path: URL path, starting with '/'.

    Returns:
        HTTP status code.
    """
    url = f"https://{environment}-api.esper.cloud/api{path}"
    r = requests.delete(
        url,
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=15,
    )
    return r.status_code


# ---------------------------------------------------------------------------
# Resolution helpers
# ---------------------------------------------------------------------------


def _resolve_device(environment: str, api_key: str, eid: str, name_or_id: str) -> dict:
    """Look up a device by display name or UUID.

    Tries name-based search first, then falls back to direct ID lookup.

    Args:
        environment: Esper environment name.
        api_key: Bearer token.
        eid: Enterprise UUID.
        name_or_id: Device alias name or device UUID.

    Returns:
        Device dict from the Esper API.

    Raises:
        ValueError: If device is not found by either method.
    """
    data = _get(environment, api_key, f"/enterprise/{eid}/device/", limit=1, name=name_or_id)
    if data.get("results"):
        return data["results"][0]
    try:
        return _get(environment, api_key, f"/enterprise/{eid}/device/{name_or_id}/")
    except Exception:
        raise ValueError(f"Device not found: {name_or_id}")


def _device_name(device: dict) -> str:
    """Return the human-readable name for a device dict."""
    return device.get("alias_name") or device.get("device_name", "unknown")


def _resolve_group(environment: str, api_key: str, eid: str, name_or_id: str) -> dict:
    """Look up a device group by name or UUID.

    Tries name-based search first (exact match preferred), then direct ID lookup.

    Args:
        environment: Esper environment name.
        api_key: Bearer token.
        eid: Enterprise UUID.
        name_or_id: Group name or group UUID.

    Returns:
        Group dict from the Esper API.

    Raises:
        ValueError: If group is not found.
    """
    data = _get(environment, api_key, f"/enterprise/{eid}/devicegroup/", limit=25, name=name_or_id)
    if data.get("results"):
        for g in data["results"]:
            if g["name"] == name_or_id:
                return g
        return data["results"][0]
    try:
        return _get(environment, api_key, f"/enterprise/{eid}/devicegroup/{name_or_id}/")
    except Exception:
        raise ValueError(f"Group not found: {name_or_id}")


# Device state constants
_STATE_MAP: dict[str, int] = {
    "active": 20,
    "inactive": 10,
    "disabled": 60,
    "ACTIVE": 20,
    "INACTIVE": 10,
    "DISABLED": 60,
}
_STATUS_STR: dict[int, str] = {20: "ACTIVE", 10: "INACTIVE", 60: "DISABLED"}


def _parse_status_data(raw: str | dict) -> dict:
    """Safely parse the 'data' field from a device status event.

    The field is sometimes a JSON string and sometimes already a dict.
    Uses ast.literal_eval as a fallback for single-quoted JSON variants.

    Args:
        raw: Raw data value, either a string or a dict.

    Returns:
        Parsed dict, or empty dict on failure.
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            try:
                return literal_eval(raw)
            except Exception:
                return {}
    return {}


# ---------------------------------------------------------------------------
# Tools — Devices
# ---------------------------------------------------------------------------


@mcp.tool()
def list_devices(
    state: Optional[str] = None,
    group_name: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = 50,
) -> list[dict] | str:
    """List devices in the fleet, with optional filtering.

    Args:
        state: Filter by device state. One of: "active", "inactive", "disabled"
               (case-insensitive). Omit for all states.
        group_name: Filter by group name or group UUID. Omit for all groups.
        search: Filter by device name (substring search).
        limit: Maximum number of devices to return (default 50).

    Returns:
        List of dicts with keys: id, name, model, state, api_level, is_gms, tags.
    """
    try:
        env, key, eid = _creds()
        params: dict = {"limit": limit}
        if state:
            state_int = _STATE_MAP.get(state)
            if state_int is None:
                return f"Unknown state '{state}'. Use: active, inactive, disabled."
            params["state"] = state_int
        if group_name:
            group = _resolve_group(env, key, eid, group_name)
            params["group"] = group["id"]
        if search:
            params["name"] = search

        data = _get(env, key, f"/enterprise/{eid}/device/", **params)
        results = []
        for d in data.get("results", []):
            hw = d.get("hardware_info") or {}
            results.append(
                {
                    "id": d.get("id"),
                    "name": _device_name(d),
                    "model": hw.get("hardware_model") or hw.get("model", ""),
                    "state": _STATUS_STR.get(d.get("status", 0), str(d.get("status", "unknown"))),
                    "api_level": d.get("api_level"),
                    "is_gms": d.get("is_gms"),
                    "tags": d.get("tags", []),
                }
            )
        return results
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def get_device(name_or_id: str) -> dict | str:
    """Get detailed information about a specific device.

    Args:
        name_or_id: Device alias/display name or device UUID.

    Returns:
        Dict with keys: id, name, hardware_name, state, api_level, is_gms,
        manufacturer, tags.
    """
    try:
        env, key, eid = _creds()
        d = _resolve_device(env, key, eid, name_or_id)
        hw = d.get("hardware_info") or {}
        return {
            "id": d.get("id"),
            "name": _device_name(d),
            "device_name": d.get("device_name"),
            "alias_name": d.get("alias_name"),
            "hardware_name": hw.get("hardware_model") or hw.get("model", ""),
            "state": _STATUS_STR.get(d.get("status", 0), str(d.get("status", "unknown"))),
            "api_level": d.get("api_level"),
            "is_gms": d.get("is_gms"),
            "manufacturer": hw.get("manufacturer", ""),
            "serial_number": hw.get("serial_number", ""),
            "tags": d.get("tags", []),
        }
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def get_device_status(device_name: str) -> dict | str:
    """Get the latest telemetry status for a device.

    Includes battery level/temperature, RAM, storage, and WiFi info.

    Args:
        device_name: Device alias/display name or device UUID.

    Returns:
        Dict with keys: device_name, battery_level, battery_temperature,
        storage_free_mb, ram_free_mb, link_speed, signal_strength.
        Any field may be None if the data is unavailable.
    """
    try:
        env, key, eid = _creds()
        device = _resolve_device(env, key, eid, device_name)
        device_id = device["id"]
        name = _device_name(device)

        data = _get(
            env, key,
            f"/enterprise/{eid}/device/{device_id}/status/",
            latest_event=1,
        )
        results = data.get("results", [])
        if not results:
            return {
                "device_name": name,
                "battery_level": None,
                "battery_temperature": None,
                "storage_free_mb": None,
                "ram_free_mb": None,
                "link_speed": None,
                "signal_strength": None,
                "note": "No status data available",
            }

        parsed = _parse_status_data(results[0].get("data", {}))

        # Battery
        batt = {}
        try:
            batt = (
                parsed.get("powerManagementEvent", {})
                .get("batteryStatus", {})
            )
        except Exception:
            pass

        # Memory: index 0 = RAM, index 1 = storage
        mem_events = parsed.get("memoryEvents", [])
        ram_free = mem_events[0].get("countInMb") if len(mem_events) > 0 else None
        storage_free = mem_events[1].get("countInMb") if len(mem_events) > 1 else None

        # Network
        net = {}
        try:
            net = (
                parsed.get("networkEvent", {})
                .get("wifiNetworkInfo", {})
            )
        except Exception:
            pass

        return {
            "device_name": name,
            "battery_level": batt.get("batteryLevel"),
            "battery_temperature": batt.get("batteryTemperature"),
            "storage_free_mb": storage_free,
            "ram_free_mb": ram_free,
            "link_speed": net.get("linkSpeed"),
            "signal_strength": net.get("signalStrength"),
        }
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def get_device_heartbeat(device_name: str) -> dict | str:
    """Get the last heartbeat status for a device (online/offline check).

    Args:
        device_name: Device alias/display name or device UUID.

    Returns:
        Dict with keys: device_name, last_seen (ISO timestamp), status
        ("ONLINE" or "OFFLINE"), minutes_ago (float).
    """
    try:
        env, key, eid = _creds()
        device = _resolve_device(env, key, eid, device_name)
        device_id = device["id"]
        name = _device_name(device)

        data = _get(env, key, f"/device/v0/heartbeat/{device_id}/")
        content = data.get("content", {})
        ts_str = content.get("timestamp")
        status_code = content.get("status", 0)

        minutes_ago = None
        if ts_str:
            try:
                ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                now = datetime.now(timezone.utc)
                minutes_ago = round((now - ts).total_seconds() / 60, 1)
            except Exception:
                pass

        return {
            "device_name": name,
            "last_seen": ts_str,
            "status": "ONLINE" if status_code == 1 else "OFFLINE",
            "minutes_ago": minutes_ago,
        }
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def list_all_heartbeats() -> list[dict] | str:
    """Get heartbeat status for every device in the fleet.

    Fetches all devices and checks each heartbeat in parallel (up to 8
    concurrent requests). Results are sorted by last_seen descending.

    Returns:
        List of dicts sorted by last_seen desc, each with keys:
        name, last_seen, status, ago (minutes since last seen).
    """
    try:
        env, key, eid = _creds()
        # Fetch up to 500 devices
        data = _get(env, key, f"/enterprise/{eid}/device/", limit=500)
        devices = data.get("results", [])

        def _fetch_hb(device: dict) -> dict:
            device_id = device["id"]
            name = _device_name(device)
            try:
                hb_data = _get(env, key, f"/device/v0/heartbeat/{device_id}/")
                content = hb_data.get("content", {})
                ts_str = content.get("timestamp")
                status_code = content.get("status", 0)
                minutes_ago = None
                ts = None
                if ts_str:
                    try:
                        ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        now = datetime.now(timezone.utc)
                        minutes_ago = round((now - ts).total_seconds() / 60, 1)
                    except Exception:
                        pass
                return {
                    "name": name,
                    "last_seen": ts_str,
                    "_ts": ts,
                    "status": "ONLINE" if status_code == 1 else "OFFLINE",
                    "ago": minutes_ago,
                }
            except Exception as e:
                return {
                    "name": name,
                    "last_seen": None,
                    "_ts": None,
                    "status": "UNKNOWN",
                    "ago": None,
                    "error": str(e),
                }

        results = []
        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = {executor.submit(_fetch_hb, d): d for d in devices}
            for future in as_completed(futures):
                results.append(future.result())

        # Sort by timestamp descending (None last)
        results.sort(
            key=lambda x: x["_ts"] or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        # Remove internal sort key
        for r in results:
            r.pop("_ts", None)

        return results
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


# ---------------------------------------------------------------------------
# Tools — Location
# ---------------------------------------------------------------------------


@mcp.tool()
def get_device_location(device_name: str) -> dict | str:
    """Get the last known GPS location for a specific device.

    Args:
        device_name: Device alias/display name or device UUID.

    Returns:
        Dict with keys: device_name, latitude, longitude, altitude,
        last_updated.
    """
    try:
        env, key, eid = _creds()
        device = _resolve_device(env, key, eid, device_name)
        device_id = device["id"]
        name = _device_name(device)

        loc_data = _get(env, key, f"/v1/enterprise/{eid}/report/location/", limit=100)
        for loc in loc_data.get("results", []):
            # Extract device ID from the URL in the 'device' field
            device_url = loc.get("device", "")
            url_device_id = device_url.rstrip("/").split("/")[-1]
            if url_device_id == device_id:
                return {
                    "device_name": name,
                    "latitude": loc.get("latitude"),
                    "longitude": loc.get("longitude"),
                    "altitude": loc.get("altitude"),
                    "last_updated": loc.get("last_updated_on"),
                }
        return {
            "device_name": name,
            "latitude": None,
            "longitude": None,
            "altitude": None,
            "last_updated": None,
            "note": "No location data available for this device",
        }
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def list_all_locations() -> list[dict] | str:
    """Get the last known location for all devices that have reported location.

    Fetches all location records and resolves device names in a single
    additional API call.

    Returns:
        List of dicts, each with keys: name, latitude, longitude,
        altitude, last_updated.
    """
    try:
        env, key, eid = _creds()
        loc_data = _get(env, key, f"/v1/enterprise/{eid}/report/location/", limit=100)
        locations = loc_data.get("results", [])

        if not locations:
            return []

        # Build device ID -> name map in one call
        device_data = _get(env, key, f"/enterprise/{eid}/device/", limit=500)
        id_to_name: dict[str, str] = {
            d["id"]: _device_name(d) for d in device_data.get("results", [])
        }

        results = []
        for loc in locations:
            device_url = loc.get("device", "")
            device_id = device_url.rstrip("/").split("/")[-1]
            results.append(
                {
                    "name": id_to_name.get(device_id, device_id),
                    "latitude": loc.get("latitude"),
                    "longitude": loc.get("longitude"),
                    "altitude": loc.get("altitude"),
                    "last_updated": loc.get("last_updated_on"),
                }
            )
        return results
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


# ---------------------------------------------------------------------------
# Tools — Commands
# ---------------------------------------------------------------------------


@mcp.tool()
def send_device_command(
    device_name: str,
    command: str,
    version_id: Optional[str] = None,
    package_name: Optional[str] = None,
) -> dict | str:
    """Send a command to a specific device.

    Args:
        device_name: Device alias/display name or device UUID.
        command: Command to execute. One of:
            REBOOT, LOCK, PING, WIPE, INSTALL, UNINSTALL,
            CLEAR_APP_DATA, UPDATE_HEARTBEAT_FREQUENCY, CONVERGE.
        version_id: App version ID (UUID). Required for INSTALL and UNINSTALL.
        package_name: App package name. Required for CLEAR_APP_DATA.

    Returns:
        Dict with keys: request_id, command, status.
    """
    try:
        env, key, eid = _creds()
        device = _resolve_device(env, key, eid, device_name)
        device_id = device["id"]

        command_upper = command.upper()
        valid_commands = {
            "REBOOT", "LOCK", "PING", "WIPE", "INSTALL",
            "UNINSTALL", "CLEAR_APP_DATA", "UPDATE_HEARTBEAT_FREQUENCY", "CONVERGE",
        }
        if command_upper not in valid_commands:
            return f"Unknown command '{command}'. Valid commands: {', '.join(sorted(valid_commands))}"

        command_args: dict = {}
        if command_upper in ("INSTALL", "UNINSTALL"):
            if not version_id:
                return f"version_id is required for {command_upper}"
            command_args["app_version"] = version_id
        elif command_upper == "CLEAR_APP_DATA":
            if not package_name:
                return "package_name is required for CLEAR_APP_DATA"
            command_args["package_name"] = package_name

        body = {
            "command_type": "DEVICE",
            "devices": [device_id],
            "groups": [],
            "device_type": "active",
            "command": command_upper,
            "command_args": command_args,
            "schedule": "IMMEDIATE",
        }

        result = _post(env, key, f"/v0/enterprise/{eid}/command/", body)
        return {
            "request_id": result.get("id"),
            "command": command_upper,
            "status": result.get("status", "QUEUED"),
        }
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def send_group_command(group_name: str, command: str) -> dict | str:
    """Send a command to all devices in a group.

    Args:
        group_name: Group name or group UUID.
        command: Command to execute. One of: REBOOT, LOCK, PING, INSTALL.

    Returns:
        Dict with keys: request_id, command, status.
    """
    try:
        env, key, eid = _creds()
        group = _resolve_group(env, key, eid, group_name)
        group_id = group["id"]

        command_upper = command.upper()
        valid_commands = {"REBOOT", "LOCK", "PING", "INSTALL"}
        if command_upper not in valid_commands:
            return f"Unknown group command '{command}'. Valid: {', '.join(sorted(valid_commands))}"

        body = {
            "command_type": "GROUP",
            "devices": [],
            "groups": [group_id],
            "device_type": "active",
            "command": command_upper,
            "command_args": {},
            "schedule": "IMMEDIATE",
        }

        result = _post(env, key, f"/v0/enterprise/{eid}/command/", body)
        return {
            "request_id": result.get("id"),
            "command": command_upper,
            "status": result.get("status", "QUEUED"),
        }
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def get_command_status(request_id: str) -> list[dict] | str:
    """Get the current status of a command request across all targeted devices.

    Args:
        request_id: Command request UUID returned by send_device_command or
                    send_group_command.

    Returns:
        List of dicts, each with keys: device_id, state, reason.
        State values: SUCCESS, FAILURE, IN_PROGRESS, QUEUED.
    """
    try:
        env, key, eid = _creds()
        data = _get(env, key, f"/v0/enterprise/{eid}/command/{request_id}/status/")
        results = []
        for item in data.get("results", []):
            device_url = item.get("device", "")
            device_id = device_url.rstrip("/").split("/")[-1] if device_url else item.get("device")
            results.append(
                {
                    "device_id": device_id,
                    "state": item.get("state"),
                    "reason": item.get("reason", ""),
                }
            )
        return results
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def get_device_command_history(device_name: str, limit: int = 25) -> list[dict] | str:
    """Get the command history for a specific device.

    Args:
        device_name: Device alias/display name or device UUID.
        limit: Maximum number of history records to return (default 25).

    Returns:
        List of dicts, each with keys: id, command, state, reason.
    """
    try:
        env, key, eid = _creds()
        device = _resolve_device(env, key, eid, device_name)
        device_id = device["id"]

        data = _get(env, key, f"/v0/enterprise/{eid}/device/{device_id}/command-history/", limit=limit)
        results = []
        for item in data.get("results", []):
            results.append(
                {
                    "id": item.get("id"),
                    "command": item.get("command"),
                    "state": item.get("state"),
                    "reason": item.get("reason", ""),
                }
            )
        return results[:limit]
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


# ---------------------------------------------------------------------------
# Tools — Groups
# ---------------------------------------------------------------------------


@mcp.tool()
def list_groups() -> list[dict] | str:
    """List all device groups in the enterprise.

    Returns:
        List of dicts, each with keys: id, name, parent_id, path.
    """
    try:
        env, key, eid = _creds()
        data = _get(env, key, f"/enterprise/{eid}/devicegroup/", limit=200)
        results = []
        for g in data.get("results", []):
            results.append(
                {
                    "id": g.get("id"),
                    "name": g.get("name"),
                    "parent_id": g.get("parent"),
                    "path": g.get("path", ""),
                }
            )
        return results
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def get_group(name_or_id: str) -> dict | str:
    """Get detailed information about a specific device group.

    Args:
        name_or_id: Group name or group UUID.

    Returns:
        Dict with keys: id, name, parent_id, path, and any other fields
        returned by the Esper API.
    """
    try:
        env, key, eid = _creds()
        group = _resolve_group(env, key, eid, name_or_id)
        return {
            "id": group.get("id"),
            "name": group.get("name"),
            "parent_id": group.get("parent"),
            "path": group.get("path", ""),
        }
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def create_group(name: str, parent_name: Optional[str] = None) -> dict | str:
    """Create a new device group.

    Args:
        name: Name for the new group.
        parent_name: Optional parent group name or UUID. If omitted, the group
                     will be created at the root level.

    Returns:
        Dict with keys: id, name, parent_id, path.
    """
    try:
        env, key, eid = _creds()
        parent_id = None
        if parent_name:
            parent = _resolve_group(env, key, eid, parent_name)
            parent_id = parent["id"]

        body: dict = {"name": name}
        if parent_id:
            body["parent"] = parent_id

        result = _post(env, key, f"/enterprise/{eid}/devicegroup/", body)
        return {
            "id": result.get("id"),
            "name": result.get("name"),
            "parent_id": result.get("parent"),
            "path": result.get("path", ""),
        }
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def delete_group(name_or_id: str) -> str:
    """Delete a device group.

    Args:
        name_or_id: Group name or group UUID.

    Returns:
        Success message string or error description.
    """
    try:
        env, key, eid = _creds()
        group = _resolve_group(env, key, eid, name_or_id)
        group_id = group["id"]
        group_name = group.get("name", group_id)

        status = _delete(env, key, f"/enterprise/{eid}/devicegroup/{group_id}/")
        if status in (200, 204):
            return f"Group '{group_name}' deleted successfully."
        return f"Delete returned status {status} for group '{group_name}'."
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def list_group_devices(group_name: str) -> list[dict] | str:
    """List all devices in a specific group.

    Args:
        group_name: Group name or group UUID.

    Returns:
        List of dicts, each with keys: id, name, state.
    """
    try:
        env, key, eid = _creds()
        group = _resolve_group(env, key, eid, group_name)
        group_id = group["id"]

        data = _get(env, key, f"/enterprise/{eid}/device/", group=group_id, limit=100)
        results = []
        for d in data.get("results", []):
            results.append(
                {
                    "id": d.get("id"),
                    "name": _device_name(d),
                    "state": _STATUS_STR.get(d.get("status", 0), str(d.get("status", "unknown"))),
                }
            )
        return results
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def add_device_to_group(device_name: str, group_name: str) -> str:
    """Add a device to a group.

    Attempts to add the device using the Esper groups/devices endpoint.

    Args:
        device_name: Device alias/display name or device UUID.
        group_name: Group name or group UUID.

    Returns:
        Success message or error description.
    """
    try:
        env, key, eid = _creds()
        device = _resolve_device(env, key, eid, device_name)
        device_id = device["id"]
        d_name = _device_name(device)
        group = _resolve_group(env, key, eid, group_name)
        group_id = group["id"]
        g_name = group.get("name", group_id)

        # Try the devices sub-endpoint on the group
        try:
            _post(env, key, f"/enterprise/{eid}/devicegroup/{group_id}/devices/", {"device_ids": [device_id]})
            return f"Device '{d_name}' added to group '{g_name}'."
        except requests.HTTPError as sub_err:
            # Fall back: PATCH the group with the device list approach
            # Some Esper versions expose this differently; surface the original error
            return (
                f"Could not add device '{d_name}' to group '{g_name}'. "
                f"The Esper API returned {sub_err.response.status_code}: {sub_err.response.text}. "
                "You may need to manage group membership from the Esper console."
            )
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def remove_device_from_group(device_name: str, group_name: str) -> str:
    """Remove a device from a group.

    Attempts to remove the device using the Esper groups/devices endpoint.

    Args:
        device_name: Device alias/display name or device UUID.
        group_name: Group name or group UUID.

    Returns:
        Success message or error description.
    """
    try:
        env, key, eid = _creds()
        device = _resolve_device(env, key, eid, device_name)
        device_id = device["id"]
        d_name = _device_name(device)
        group = _resolve_group(env, key, eid, group_name)
        group_id = group["id"]
        g_name = group.get("name", group_id)

        # Try DELETE on the devices sub-endpoint
        try:
            url = f"https://{env}-api.esper.cloud/api/enterprise/{eid}/devicegroup/{group_id}/devices/"
            r = requests.delete(
                url,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={"device_ids": [device_id]},
                timeout=15,
            )
            if r.status_code in (200, 204):
                return f"Device '{d_name}' removed from group '{g_name}'."
            return (
                f"Remove returned status {r.status_code} for device '{d_name}' "
                f"from group '{g_name}': {r.text}"
            )
        except requests.HTTPError as sub_err:
            return (
                f"Could not remove device '{d_name}' from group '{g_name}'. "
                f"API returned {sub_err.response.status_code}: {sub_err.response.text}. "
                "You may need to manage group membership from the Esper console."
            )
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


# ---------------------------------------------------------------------------
# Tools — Applications
# ---------------------------------------------------------------------------


@mcp.tool()
def list_apps(name_filter: Optional[str] = None) -> list[dict] | str:
    """List applications in the enterprise app catalog.

    Args:
        name_filter: Optional substring to filter by application name.
                     Omit to list all apps.

    Returns:
        List of dicts, each with keys: id, name, package_name.
    """
    try:
        env, key, eid = _creds()
        params: dict = {"limit": 100}
        if name_filter:
            params["application_name"] = name_filter

        data = _get(env, key, f"/enterprise/{eid}/application/", **params)
        return [
            {
                "id": app.get("id"),
                "name": app.get("application_name"),
                "package_name": app.get("package_name"),
            }
            for app in data.get("results", [])
        ]
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def get_app(app_id: str) -> dict | str:
    """Get detailed information about a specific application.

    Args:
        app_id: Application UUID.

    Returns:
        Dict with all application fields returned by the Esper API.
    """
    try:
        env, key, eid = _creds()
        app = _get(env, key, f"/enterprise/{eid}/application/{app_id}/")
        return {
            "id": app.get("id"),
            "name": app.get("application_name"),
            "package_name": app.get("package_name"),
            "developer": app.get("developer", ""),
            "category": app.get("category", ""),
            "content_rating": app.get("content_rating", ""),
            "compatibility": app.get("compatibility", ""),
        }
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def list_app_versions(app_id: str) -> list[dict] | str:
    """List all uploaded versions of a specific application.

    Args:
        app_id: Application UUID.

    Returns:
        List of dicts, each with keys: id, version_code, build_number.
    """
    try:
        env, key, eid = _creds()
        data = _get(env, key, f"/enterprise/{eid}/application/{app_id}/version/", limit=50)
        return [
            {
                "id": v.get("id"),
                "version_code": v.get("version_code"),
                "build_number": v.get("build_number"),
            }
            for v in data.get("results", [])
        ]
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def get_device_installs(device_name: str) -> list[dict] | str:
    """List applications installed on a specific device.

    Args:
        device_name: Device alias/display name or device UUID.

    Returns:
        List of dicts, each with keys: app_name, package_name, version_code.
    """
    try:
        env, key, eid = _creds()
        device = _resolve_device(env, key, eid, device_name)
        device_id = device["id"]

        data = _get(env, key, f"/enterprise/{eid}/device/{device_id}/install/", limit=100)
        results = []
        for item in data.get("results", []):
            app_info = item.get("application") or {}
            version_info = item.get("version") or {}
            results.append(
                {
                    "app_name": app_info.get("application_name"),
                    "package_name": app_info.get("package_name"),
                    "version_code": version_info.get("version_code"),
                }
            )
        return results
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


# ---------------------------------------------------------------------------
# Tools — Fleet Status
# ---------------------------------------------------------------------------


@mcp.tool()
def get_fleet_status() -> dict | str:
    """Get high-level fleet status metrics.

    Calls both the v1 and v2 status-metrics endpoints and merges results
    to include last-seen breakdowns (devices seen in last 24h, 1-7d, 7-30d).

    Returns:
        Dict with keys: active, in_active, low_battery, total_devices,
        risk (low/medium/high), secure, under_provisioning,
        last_seen (first_period/second_period/third_period).
    """
    try:
        env, key, eid = _creds()

        v1: dict = {}
        v2: dict = {}

        try:
            v1 = _get(env, key, f"/v1/enterprise/{eid}/report/status-metrics/")
        except Exception:
            pass

        try:
            v2 = _get(env, key, f"/v2/enterprise/{eid}/report/status-metrics")
        except Exception:
            pass

        merged = {**v1, **v2}  # v2 values override v1 where keys overlap

        last_seen = merged.get("last_seen", {})
        return {
            "active": merged.get("active"),
            "in_active": merged.get("in_active"),
            "low_battery": merged.get("low_battery"),
            "low_risk": merged.get("low_risk"),
            "medium_risk": merged.get("medium_risk"),
            "high_risk": merged.get("high_risk"),
            "total_devices_under_risk": merged.get("total_devices_under_risk"),
            "secure": merged.get("secure"),
            "under_provisioning": merged.get("under_provisioning"),
            "last_seen": {
                "last_24h": last_seen.get("first_period"),
                "last_1_to_7d": last_seen.get("second_period"),
                "last_7_to_30d": last_seen.get("third_period"),
            },
        }
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


# ---------------------------------------------------------------------------
# Tools — Telemetry
# ---------------------------------------------------------------------------


@mcp.tool()
def get_telemetry(
    device_name: str,
    metric: str = "battery-level",
    last_n: int = 24,
    period: str = "hour",
    statistic: str = "avg",
) -> list[dict] | str:
    """Get time-series telemetry data for a device.

    Args:
        device_name: Device alias/display name or device UUID.
        metric: Metric to retrieve in "category-name" format. Examples:
                "battery-level", "battery-temperature". The format is
                split on '-' to derive the category and metric name.
        last_n: How many periods to look back (default 24).
        period: Aggregation period. One of: "hour", "day".
        statistic: Aggregation function. One of: "avg", "sum", "count".

    Returns:
        List of dicts, each with keys: time (ISO string), value (float).
    """
    try:
        env, key, eid = _creds()
        device = _resolve_device(env, key, eid, device_name)
        device_id = device["id"]

        # Split "battery-level" -> category="battery", metric_name="level"
        parts = metric.split("-", 1)
        if len(parts) != 2:
            return (
                f"Invalid metric format '{metric}'. "
                "Use 'category-name' e.g. 'battery-level', 'battery-temperature'."
            )
        category, metric_name = parts

        now = datetime.now(timezone.utc)
        if period == "day":
            from_time = now - timedelta(days=last_n)
        else:
            from_time = now - timedelta(hours=last_n)

        url = (
            f"https://{env}-api.esper.cloud/api/graph/{category}/{metric_name}/"
        )
        r = requests.get(
            url,
            headers={"Authorization": f"Bearer {key}"},
            params={
                "from_time": from_time.isoformat(),
                "to_time": now.isoformat(),
                "period": period,
                "statistic": statistic,
                "device_id": device_id,
                "enterprise_id": eid,
            },
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()

        return [{"time": point.get("x"), "value": point.get("y")} for point in data.get("data", [])]
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


# ---------------------------------------------------------------------------
# Tools — Policies
# ---------------------------------------------------------------------------


@mcp.tool()
def list_policies() -> list[dict] | str:
    """List all device policies in the enterprise.

    Returns:
        List of dicts, each with keys: id, policy_name.
    """
    try:
        env, key, eid = _creds()
        data = _get(env, key, f"/enterprise/{eid}/policy/", limit=100)
        return [
            {"id": p.get("id"), "policy_name": p.get("policy_name")}
            for p in data.get("results", [])
        ]
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def get_policy(policy_id: str) -> dict | str:
    """Get the full details of a specific policy.

    Args:
        policy_id: Policy UUID.

    Returns:
        Full policy dict as returned by the Esper API.
    """
    try:
        env, key, eid = _creds()
        return _get(env, key, f"/enterprise/{eid}/policy/{policy_id}/")
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


# ---------------------------------------------------------------------------
# Tools — Users
# ---------------------------------------------------------------------------


@mcp.tool()
def list_users(include_system_accounts: bool = False) -> list[dict] | str:
    """List users in the Esper tenant.

    Args:
        include_system_accounts: If False (default), filters out system device
                                 accounts with emails matching device-*@esper.io.

    Returns:
        List of dicts, each with keys: user_id, email, name, created_at.
    """
    try:
        env, key, eid = _creds()
        data = _get(env, key, "/authn2/v1/users/")
        content = data.get("content", {})
        users = content.get("results", [])

        results = []
        for u in users:
            email = u.get("email", "")
            if not include_system_accounts and email.startswith("device-") and email.endswith("@esper.io"):
                continue
            results.append(
                {
                    "user_id": u.get("user_id"),
                    "email": email,
                    "name": u.get("name", ""),
                    "created_at": u.get("created_at"),
                }
            )
        return results
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def invite_user(email: str, role: str = "Viewer") -> dict | str:
    """Invite a new user to the Esper tenant.

    Args:
        email: Email address of the user to invite.
        role: Role to assign. Common values: "Viewer", "Developer",
              "Enterprise Admin". Check your Esper console for valid roles.

    Returns:
        Response dict from the Esper API, or error description.
    """
    try:
        env, key, eid = _creds()
        result = _post(env, key, f"/authn2/v0/tenant/{eid}/invite", {"email": email, "role": role})
        return result
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


# ---------------------------------------------------------------------------
# Tools — Content
# ---------------------------------------------------------------------------


@mcp.tool()
def list_content() -> list[dict] | str:
    """List files in the enterprise content library.

    Returns:
        List of dicts, each with keys: id, name, size_bytes, tags, created_on.
    """
    try:
        env, key, eid = _creds()
        data = _get(env, key, f"/v0/enterprise/{eid}/content/", limit=100)
        return [
            {
                "id": c.get("id"),
                "name": c.get("content_file_name"),
                "size_bytes": c.get("file_size"),
                "tags": c.get("tags", []),
                "created_on": c.get("created_on"),
            }
            for c in data.get("results", [])
        ]
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


@mcp.tool()
def delete_content(content_id: str) -> str:
    """Delete a file from the enterprise content library.

    Args:
        content_id: Content item UUID.

    Returns:
        Success message or error description.
    """
    try:
        env, key, eid = _creds()
        status = _delete(env, key, f"/v0/enterprise/{eid}/content/{content_id}/")
        if status in (200, 204):
            return f"Content '{content_id}' deleted successfully."
        return f"Delete returned status {status} for content '{content_id}'."
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


# ---------------------------------------------------------------------------
# Tools — Bug Reports
# ---------------------------------------------------------------------------


@mcp.tool()
def list_bugreports(device_name: str) -> list[dict] | str:
    """List bug reports generated on a specific device.

    Args:
        device_name: Device alias/display name or device UUID.

    Returns:
        List of bug report dicts as returned by the Esper API, or an empty
        list with a note if none are available.
    """
    try:
        env, key, eid = _creds()
        device = _resolve_device(env, key, eid, device_name)
        device_id = device["id"]
        name = _device_name(device)

        data = _get(env, key, f"/v0/enterprise/{eid}/device/{device_id}/bugreport/")
        results = data.get("results", [])
        if not results:
            return [{"note": f"No bug reports found for device '{name}'"}]
        return results
    except ValueError as e:
        return f"Error: {e}"
    except requests.HTTPError as e:
        return f"API error {e.response.status_code}: {e.response.text}"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Run the Esper MCP server."""
    mcp.run()


if __name__ == "__main__":
    main()
