from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from .errors import LumixError


class ConnectionState(str, Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    CONNECTION_LOST = "connection_lost"
    CLOSING = "closing"


@dataclass(frozen=True)
class AccessInfo:
    status: str
    camera_name: str | None
    control_mode: str | None
    security: str | None
    raw_response: str


@dataclass(frozen=True)
class CameraState:
    values: Mapping[str, str]
    received_at: datetime

    @classmethod
    def from_values(
        cls, values: Mapping[str, str], received_at: datetime
    ) -> CameraState:
        return cls(MappingProxyType(dict(values)), received_at)

    @property
    def camera_mode(self) -> str | None:
        return self.values.get("cammode")

    @property
    def battery(self) -> str | None:
        return self.values.get("batt")

    @property
    def sd_card_status(self) -> str | None:
        return self.values.get("sdcardstatus")

    @property
    def sd_memory(self) -> str | None:
        return self.values.get("sd_memory")

    @property
    def remaining_pictures(self) -> int | None:
        return _optional_int(self.values.get("remaincapacity"))

    @property
    def remaining_video(self) -> int | None:
        return _optional_int(self.values.get("video_remaincapacity"))

    @property
    def recording(self) -> bool | None:
        return _optional_on_off(self.values.get("rec"))

    @property
    def sd_access(self) -> bool | None:
        return _optional_on_off(self.values.get("sd_access"))

    @property
    def firmware_version(self) -> str | None:
        return self.values.get("version")

    @property
    def lens_status(self) -> str | None:
        return self.values.get("lens")

    def get(self, name: str, default: str | None = None) -> str | None:
        return self.values.get(name, default)

    def __getitem__(self, name: str) -> str:
        return self.values[name]


@dataclass(frozen=True)
class FailureInfo:
    occurred_at: datetime
    operation: str
    error: LumixError
    heartbeat: bool
    attempt: int | None = None


@dataclass(frozen=True)
class CommandResult:
    operation: str
    result: str
    raw_response: str
    http_status: int
    duration_seconds: float
    received_at: datetime


@dataclass(frozen=True)
class FocusPosition:
    """AF area position set via the touch_trace gesture, in Panasonic raw
    protocol units (0..1000 range)."""

    x: int
    y: int
    confirmed_x: int | None
    confirmed_y: int | None
    raw_response: str
    received_at: datetime


@dataclass(frozen=True)
class SettingValue:
    name: str
    raw_value: str
    received_at: datetime


@dataclass(frozen=True)
class IsoSetting(SettingValue):
    iso: int | None
    automatic: bool


@dataclass(frozen=True)
class ShutterSpeedSetting(SettingValue):
    display_value: str | None
    seconds: float | None
    bulb: bool


@dataclass(frozen=True)
class ApertureSetting(SettingValue):
    f_number: float | None


@dataclass(frozen=True)
class PictureQualitySetting(SettingValue):
    includes_raw: bool
    includes_jpeg: bool
    jpeg_quality: str | None


@dataclass(frozen=True)
class CapabilityInfo:
    protocol_version: str | None
    model_name: str | None
    camera_commands: tuple[str, ...]
    camera_specs: tuple[str, ...]
    raw_response: str
    received_at: datetime

    def supports_command(self, command: str) -> bool:
        return command in self.camera_commands

    def supports_spec(self, spec: str) -> bool:
        return spec in self.camera_specs


@dataclass(frozen=True)
class LensInfo:
    closed_aperture: float | None
    open_aperture: float | None
    maximum_shutter_raw: str | None
    minimum_shutter_raw: str | None
    has_power_zoom: bool
    maximum_zoom: int | None
    minimum_zoom: int | None
    raw_fields: tuple[str, ...]
    raw_response: str
    received_at: datetime


@dataclass(frozen=True)
class MenuItem:
    item_id: str | None
    attributes: Mapping[str, str]
    children: tuple[MenuItem, ...]

    @classmethod
    def from_values(
        cls,
        item_id: str | None,
        attributes: Mapping[str, str],
        children: tuple[MenuItem, ...],
    ) -> MenuItem:
        return cls(item_id, MappingProxyType(dict(attributes)), children)

    def find(self, item_id: str) -> MenuItem | None:
        if self.item_id == item_id:
            return self
        for child in self.children:
            found = child.find(item_id)
            if found is not None:
                return found
        return None


@dataclass(frozen=True)
class MenuInfo:
    info_type: str
    model: str | None
    version: str | None
    date: str | None
    items: tuple[MenuItem, ...]
    raw_response: str
    received_at: datetime

    def find(self, item_id: str) -> MenuItem | None:
        for item in self.items:
            found = item.find(item_id)
            if found is not None:
                return found
        return None


def _optional_int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _optional_on_off(value: str | None) -> bool | None:
    if value == "on":
        return True
    if value == "off":
        return False
    return None
