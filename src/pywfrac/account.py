"""Which account management the unit's firmware speaks.

Newer firmware moves the account table off per-client operator ids: writes and
registrations are made under the unit's own MAC address instead. The official
app decides this per unit from the firmware strings alone, without asking the
unit, and this follows the same rule.
"""

from __future__ import annotations

from enum import Enum

from .models.status import FirmwareInfo

# Raw model number of the ZT series, which is judged by its wireless module's
# firmware rather than by the indoor unit's MCU.
_ZT_MODEL_NR_RAW = 3
_ZT_WIRELESS_V2_MIN = 40
# MCU firmware ranges that ship with V2 account management.
_MCU_V2_RANGES = ((140, 199), (220, 299))


class AccountManagementVersion(Enum):
    """How a client identifies itself to the unit on writes and registration."""

    V1 = "1"
    V2 = "2"


def _firmware_number(value: str) -> int | None:
    """The revision as a number; None for an empty, "unknown" or non-numeric one."""
    try:
        return int(value.strip())
    except ValueError:
        return None


def account_management_version(
    model_nr_raw: int | None, firmware: FirmwareInfo
) -> AccountManagementVersion:
    """Pick the account management for a unit, as the official app does.

    Anything that cannot be read as a number is V1: a unit that did not report
    its firmware is not one to switch protocols on.
    """
    if model_nr_raw == _ZT_MODEL_NR_RAW:
        wireless = _firmware_number(firmware.wireless)
        if wireless is not None and wireless >= _ZT_WIRELESS_V2_MIN:
            return AccountManagementVersion.V2
        return AccountManagementVersion.V1
    mcu = _firmware_number(firmware.mcu)
    if mcu is not None and any(low <= mcu <= high for low, high in _MCU_V2_RANGES):
        return AccountManagementVersion.V2
    return AccountManagementVersion.V1
