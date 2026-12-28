"""Reading the YAML configuration and turning it into the objects the rest of the app wants.

None of this has anything to do with the portal, which is why it no longer hangs off the client
class as a pair of static methods.
"""

import datetime
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml
from loguru import logger
from pydantic import ValidationError

from .models import DoctorLocator, LocatorSet, LuxmedSniperError

SECRET_KEYS = frozenset({"password", "api_token", "user_key", "access_token", "token"})
ACTIVE_HOURS = re.compile(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})")

ActiveHours = tuple[datetime.time, datetime.time]


def redacted(config: dict[str, Any]) -> dict[str, Any]:
    """Copy of the config with secrets masked, so LOGURU_LEVEL=DEBUG stays safe to turn on."""
    return {
        key: (
            redacted(value)
            if isinstance(value, dict)
            else "***" if key in SECRET_KEYS and value else value
        )
        for key, value in config.items()
    }


def load_configuration(configuration_files: Iterable[str]) -> dict[str, Any]:
    def merge(a: dict[str, Any], b: dict[str, Any], error_path: str = "") -> dict[str, Any]:
        for kb, vb in b.items():
            va = a.get(kb, vb)
            if va == vb:
                a[kb] = va
            elif isinstance(a[kb], dict) and isinstance(vb, dict):
                merge(a[kb], vb, f"{error_path}.{kb}")
            else:
                err_msg = f"Conflict at {error_path}.{kb}"
                raise LuxmedSniperError(err_msg)
        return a

    config: dict[str, Any] = {}
    for configuration_file in configuration_files:
        configuration_path = Path(configuration_file).expanduser()
        with configuration_path.open(encoding="utf-8") as stream:
            cf = yaml.safe_load(stream)
            config = merge(config, cf)

    logger.debug("Configuration: {}", redacted(config))

    return config


def build_locators(config: dict[str, Any]) -> LocatorSet:
    """Every configured search, parsed one at a time.

    The context is how `luxmedsniper.facilities_ids` reaches the locator: the validator appends
    those ids to the ones spelled out in the locator's own `id`.

    One unparseable locator must not cost the others their searches, so each is validated on its
    own and the failures are handed back for the caller to count. Validating the whole list up
    front would mean a single typo silently stops every working search instead.
    """
    luxmedsniper_config = config["luxmedsniper"]
    context = {"luxmedsniper_config": luxmedsniper_config}

    locators: list[DoctorLocator] = []
    errors: list[str] = []
    for raw in luxmedsniper_config["doctor_locators"]:
        try:
            locators.append(DoctorLocator.model_validate(raw, context=context))
        except ValidationError as e:
            raw_id = raw.get("id") if isinstance(raw, dict) else raw
            # The message is the pydantic one, which quotes only the locator - no credentials.
            errors.append(f"locator {raw_id!r}: {e.errors()[0]['msg']}")
            logger.error("Skipping unparseable locator {!r}", raw_id)

    return LocatorSet(locators=locators, errors=errors)


def parse_active_hours(config: dict[str, Any]) -> ActiveHours | None:
    """The `luxmedsniper.active_hours` window, or None when polling is not restricted.

    One "HH:MM-HH:MM" string rather than a pair of keys: YAML 1.1 reads a bare `22:00` as the
    sexagesimal integer 1320, so separate keys would need quoting that is easy to forget.

    A value that does not parse raises instead of falling back to "always": the fallback would
    quietly poll all night, which is the one thing the option exists to prevent.
    """
    raw = config["luxmedsniper"].get("active_hours")
    if raw is None:
        return None

    match = ACTIVE_HOURS.fullmatch(raw.strip()) if isinstance(raw, str) else None
    if match is None:
        raise LuxmedSniperError(f"luxmedsniper.active_hours must look like '05:00-00:00', got {raw!r}")

    start_hour, start_minute, end_hour, end_minute = map(int, match.groups())
    if (end_hour, end_minute) == (24, 0):
        end_hour = 0  # "until midnight" the way people write it
    try:
        return datetime.time(start_hour, start_minute), datetime.time(end_hour, end_minute)
    except ValueError:
        raise LuxmedSniperError(f"luxmedsniper.active_hours is not a valid time range: {raw!r}") from None


def within_active_hours(window: ActiveHours | None, now: datetime.time) -> bool:
    """Start inclusive, end exclusive. An end at or before the start runs past midnight, so
    05:00-00:00 is 05:00 to midnight, 22:00-06:00 is overnight, and equal ends are the whole day.
    """
    if window is None:
        return True
    start, end = window
    if start < end:
        return start <= now < end
    return now >= start or now < end
