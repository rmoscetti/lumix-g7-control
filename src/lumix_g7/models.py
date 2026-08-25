"""
Lumix G7 Vision — Shared data models

Defines the immutable data structures exchanged between the camera, transport,
media, and analysis layers. These models give protocol responses a stable
Python representation so higher-level code can work with explicit attributes
instead of raw dictionaries, XML fragments, or HTTP responses.

Most classes are frozen dataclasses: once created, their recorded values cannot
be changed accidentally. This is useful for camera observations and provenance,
where preserving the state that was actually received is more important than
mutating an object in place.

Author: Roberto Moscetti
Version: 0.2.0
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from .errors import LumixError


class ConnectionState(str, Enum):
    """Lifecycle states of a ``LumixCamera`` connection.

    Inheriting from both ``str`` and ``Enum`` keeps each state strongly typed
    while still giving it a stable string representation for logs and external
    serialization.
    """
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    CONNECTION_LOST = "connection_lost"
    CLOSING = "closing"


@dataclass(frozen=True)
class AccessInfo:
    """Information returned when remote-control access is negotiated."""
    status: str
    camera_name: str | None
    control_mode: str | None
    security: str | None
    raw_response: str


@dataclass(frozen=True)
class CameraState:
    """Snapshot of the camera state returned by Panasonic ``getstate``.

    The complete protocol mapping is preserved in ``values`` while commonly
    used fields are exposed through named properties. This keeps unknown or
    future camera fields available without forcing every protocol key into the
    public API.
    """

    values: Mapping[str, str]
    received_at: datetime

    @classmethod
    def from_values(
        cls, values: Mapping[str, str], received_at: datetime
    ) -> CameraState:
        """Create an immutable snapshot from a mapping of protocol values.

        ``MappingProxyType`` exposes the mapping as read-only, preventing later
        mutation of the original dictionary from changing an already recorded
        camera state.
        """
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
    """Diagnostic record of a library error associated with one operation."""
    occurred_at: datetime
    operation: str
    error: LumixError
    heartbeat: bool
    attempt: int | None = None


@dataclass(frozen=True)
class CommandResult:
    """Normalized result of a successfully completed camera command."""
    operation: str
    result: str
    raw_response: str
    http_status: int
    duration_seconds: float
    received_at: datetime


@dataclass(frozen=True)
class FocusPosition:
    """Requested and camera-confirmed autofocus-area position.

    Coordinates use Panasonic protocol units in the nominal 0..1000 range.
    ``confirmed_x`` and ``confirmed_y`` may differ slightly from the requested
    values because the camera aligns the focus area to its internal grid.
    """

    x: int
    y: int
    confirmed_x: int | None
    confirmed_y: int | None
    raw_response: str
    received_at: datetime


@dataclass(frozen=True)
class SettingValue:
    """Raw value of one Panasonic camera setting and its observation time."""
    name: str
    raw_value: str
    received_at: datetime


@dataclass(frozen=True)
class IsoSetting(SettingValue):
    """ISO setting with parsed numeric value and automatic-mode flag."""
    iso: int | None
    automatic: bool


@dataclass(frozen=True)
class ShutterSpeedSetting(SettingValue):
    """Shutter setting with photographic display form and exposure duration."""
    display_value: str | None
    seconds: float | None
    bulb: bool


@dataclass(frozen=True)
class ApertureSetting(SettingValue):
    """Aperture setting with the parsed photographic f-number."""
    f_number: float | None


@dataclass(frozen=True)
class PictureQualitySetting(SettingValue):
    """Picture-quality setting decomposed into RAW and JPEG components."""
    includes_raw: bool
    includes_jpeg: bool
    jpeg_quality: str | None


@dataclass(frozen=True)
class CapabilityInfo:
    """Commands and features advertised by the camera protocol."""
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
    """Lens limits and capabilities reported by the attached lens."""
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
    """One node in the hierarchical Panasonic menu description.

    ``children`` preserves the menu tree, while ``attributes`` keeps the full
    set of protocol fields for settings that are not represented by dedicated
    Python properties.
    """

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
        """Create a menu node with an immutable attribute mapping."""
        return cls(item_id, MappingProxyType(dict(attributes)), children)

    def find(self, item_id: str) -> MenuItem | None:
        """Find a menu item recursively by its Panasonic identifier."""
        if self.item_id == item_id:
            return self
        for child in self.children:
            found = child.find(item_id)
            if found is not None:
                return found
        return None


@dataclass(frozen=True)
class MenuInfo:
    """Parsed camera menu together with its protocol metadata."""
    info_type: str
    model: str | None
    version: str | None
    date: str | None
    items: tuple[MenuItem, ...]
    raw_response: str
    received_at: datetime

    def find(self, item_id: str) -> MenuItem | None:
        """Search all top-level menu trees for a Panasonic item identifier."""
        for item in self.items:
            found = item.find(item_id)
            if found is not None:
                return found


@dataclass(frozen=True)
class CameraResource:
    """One downloadable resource exposed by the camera ContentDirectory.

    ``uri`` is preserved exactly as returned by the camera rather than rebuilt
    from a filename. ``protocol_info`` identifies the media representation,
    while ``attributes`` retains any additional UPnP metadata.

    ``size`` is populated only when the resource advertises a valid size. The
    tested DMC-G7 may omit it, so callers must not rely on this field to know
    the final download length in advance.
    """

    uri: str
    protocol_info: str
    size: int | None
    attributes: Mapping[str, str]

    @classmethod
    def from_values(
        cls,
        uri: str,
        protocol_info: str,
        attributes: Mapping[str, str],
    ) -> CameraResource:
        """Create a resource while normalizing optional size metadata."""
        raw_size = attributes.get("size")
        try:
            size = None if raw_size is None else int(raw_size)
        except ValueError:
            size = None
        return cls(uri, protocol_info, size, MappingProxyType(dict(attributes)))


@dataclass(frozen=True)
class CameraMediaItem:
    """One item or container returned by the camera ContentDirectory.

    ``item_id`` is the protocol identity used to distinguish already known
    media from newly created media. Filenames and display titles are deliberately
    not treated as identity because numbering can contain gaps or change
    independently of the resource itself.

    Each item may expose several ``CameraResource`` representations, for example
    an original JPEG and a RAW file.
    """

    item_id: str | None
    parent_id: str | None
    title: str | None
    kind: str
    upnp_class: str | None
    resources: tuple[CameraResource, ...]

    @classmethod
    def from_values(
        cls,
        item_id: str | None,
        parent_id: str | None,
        title: str | None,
        kind: str,
        upnp_class: str | None,
        resources: tuple[CameraResource, ...],
    ) -> CameraMediaItem:
        return cls(
            item_id,
            parent_id,
            title,
            kind,
            upnp_class,
            tuple(resources),
        )

    def select_original(self) -> CameraResource | None:
        """Choose the most suitable original representation listed by the camera.

        Selection is based only on resource metadata that actually exists in the
        ContentDirectory response. Original JPEG is preferred first, then RAW,
        then a generic binary video resource, with the first listed resource as
        a final fallback. No filename-based resource is ever invented.
        """
        candidates = []
        for resource in self.resources:
            pn = ""
            marker = "PANASONIC.COM_PN="
            for part in resource.protocol_info.split(";"):
                if marker in part:
                    pn = part.split(marker, 1)[1]
                    break
            else:
                if marker in resource.protocol_info:
                    pn = resource.protocol_info.split(marker, 1)[1]
            candidates.append((pn, resource))
        for priority in ("CAM_ORG", "CAM_RAW"):
            for pn, resource in candidates:
                if pn == priority:
                    return resource
        for pn, resource in candidates:
            if resource.protocol_info.startswith(
                "http-get:*:application/octet-stream"
            ):
                return resource
        if self.resources:
            return self.resources[0]
        return None


@dataclass(frozen=True)
class MediaDownloadResult:
    """Transfer metadata returned after a media resource is downloaded."""

    uri: str
    destination: str
    bytes_transferred: int
    http_status: int
    content_length: int | None
    duration_seconds: float
    received_at: datetime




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
