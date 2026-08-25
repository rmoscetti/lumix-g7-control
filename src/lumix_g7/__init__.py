"""
Lumix G7 Vision — Public package interface

Defines the public interface of the ``lumix_g7`` package. The module re-exports
the main camera class, shared data models, package-specific exceptions, and
selected setting utilities so that users can access the supported API from a
single, stable namespace.

Author: Roberto Moscetti
Version: 0.2.0
"""

from .camera import (
    APERTURE_BY_KEY,
    ISO_AUTO_VALUES,
    ISO_SENSITIVITIES,
    PICTURE_QUALITY_VALUES,
    SHUTTER_SPEED_UNSUPPORTED,
    WHITE_BALANCE_PRESETS,
    WHITE_BALANCE_TEMPERATURE_MAX,
    WHITE_BALANCE_TEMPERATURE_MIN,
    WHITE_BALANCE_TEMPERATURE_STEP,
    LumixCamera,
)
from .errors import (
    LumixCameraError,
    LumixCaptureUncertainError,
    LumixConnectionError,
    LumixConnectionLostError,
    LumixDiscoveryTimeoutError,
    LumixError,
    LumixNotConnectedError,
    LumixProtocolError,
    LumixTimeoutError,
)
from .models import (
    AccessInfo,
    ApertureSetting,
    CameraMediaItem,
    CameraResource,
    CameraState,
    CapabilityInfo,
    CommandResult,
    ConnectionState,
    FailureInfo,
    FocusPosition,
    IsoSetting,
    LensInfo,
    MediaDownloadResult,
    MenuInfo,
    MenuItem,
    PictureQualitySetting,
    SettingValue,
    ShutterSpeedSetting,
)
from ._setting_values import SHUTTER_DISPLAY_BY_RAW, shutter_seconds


# ``__all__`` makes the intended public API explicit. Names not listed here
# remain implementation details even when they can technically be imported.
__all__ = [
    "APERTURE_BY_KEY",
    "AccessInfo",
    "ApertureSetting",
    "CameraMediaItem",
    "CameraResource",
    "CameraState",
    "CapabilityInfo",
    "CommandResult",
    "ConnectionState",
    "FailureInfo",
    "FocusPosition",
    "ISO_AUTO_VALUES",
    "ISO_SENSITIVITIES",
    "IsoSetting",
    "LensInfo",
    "LumixCamera",
    "LumixCameraError",
    "LumixCaptureUncertainError",
    "LumixConnectionError",
    "LumixConnectionLostError",
    "LumixDiscoveryTimeoutError",
    "LumixError",
    "LumixNotConnectedError",
    "LumixProtocolError",
    "LumixTimeoutError",
    "MediaDownloadResult",
    "MenuInfo",
    "MenuItem",
    "PICTURE_QUALITY_VALUES",
    "PictureQualitySetting",
    "SHUTTER_DISPLAY_BY_RAW",
    "SHUTTER_SPEED_UNSUPPORTED",
    "SettingValue",
    "shutter_seconds",
    "ShutterSpeedSetting",
    "WHITE_BALANCE_PRESETS",
    "WHITE_BALANCE_TEMPERATURE_MAX",
    "WHITE_BALANCE_TEMPERATURE_MIN",
    "WHITE_BALANCE_TEMPERATURE_STEP",
]
