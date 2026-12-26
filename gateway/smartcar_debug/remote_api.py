"""Translate the selected Host device to the current Edge device id."""

from fastapi import HTTPException
import httpx

remote_errors = (ValueError, OSError, TimeoutError, httpx.HTTPError)


def remote_id(unit):
    value = (getattr(unit.backend, "remote", {}) or {}).get("device_id")
    if not value:
        raise HTTPException(409, "远端设备标识尚未建立")
    return value
