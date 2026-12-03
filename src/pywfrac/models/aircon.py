"""Aircon Base"""

from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import TypeVar

from ..capabilities import ModelCapabilities, get_capabilities
from ..enums import AirFlow, OperationMode, ProtectionState, WindDirectionLR, WindDirectionUD

_E = TypeVar("_E", bound=IntEnum)


def _member(enum: type[_E], raw: int | None) -> _E | None:
    """The member for a raw value, None when the unit sent none we know."""
    try:
        return enum(raw) if raw is not None else None
    except ValueError:
        return None


class AirconCommands(StrEnum):
    """Enum of all the supported airco commands"""

    Operation = "Operation"
    OperationMode = "OperationMode"
    AirFlow = "AirFlow"
    WindDirectionUD = "WindDirectionUD"
    WindDirectionLR = "WindDirectionLR"
    PresetTemp = "PresetTemp"
    Entrust = "Entrust"
    IsSelfCleanOperation = "IsSelfCleanOperation"
    IsSelfCleanReset = "IsSelfCleanReset"
    # CoolHotJudge = ''

    # Vacant = ''
    # ModelNr = ''

    # HomeLeaveMode (Tag 248 extension segment, capability index 7) - not a
    # fixed-byte field like the ones above, encoded/decoded as a variable
    # trailer in rac_parser.py. HomeLeaveModeStatusRequest asks the unit to
    # report its current values (it omits this segment from a plain
    # getAirconStat otherwise, confirmed empirically); the ForCooling/
    # ForHeating pair writes new ones. Both directions verified live.
    HomeLeaveModeStatusRequest = "HomeLeaveModeStatusRequest"
    HomeLeaveModeForCooling = "HomeLeaveModeForCooling"
    HomeLeaveModeForHeating = "HomeLeaveModeForHeating"

    # Service data (operation-data codes 0x11/0x90/0x85/0x13) - same one-shot
    # request pattern as HomeLeaveModeStatusRequest, see rac_parser.py's
    # SERVICE_DATA_CODES. Triggered periodically by Device, not by a climate
    # action - see Device._maybe_request_service_data().
    ServiceDataStatusRequest = "ServiceDataStatusRequest"

    # Silent operation write (trailer segment 0x21) - see the parser's
    # SILENT_OPERATION_WRITE_CODE for why the module's answer cannot confirm it.
    SilentOperationSet = "SilentOperationSet"


@dataclass
class HomeLeaveModeSetting:
    """One side (cooling or heating) of the HomeLeaveMode extension segment
    (Tag 248, sub-codes 27-32): temp threshold ("TempRule"), temp setting and
    airflow. AirFlow is the app's own 0=auto/1-4=volume index for this
    feature specifically - not the same encoding as the main AirFlow field.
    """

    TempRule: float
    TempSetting: float
    AirFlow: int


@dataclass
class AirconBase:
    """Base class of the aircon class"""

    Operation: bool = False
    OperationMode: int = 0
    AirFlow: int = 0
    WindDirectionUD: int = 0
    WindDirectionLR: int = 0
    PresetTemp: float = 18.0
    Entrust: bool = False
    ModelNr: int = 0
    Vacant: bool = False
    CoolHotJudge: bool = False


@dataclass
class Aircon(AirconBase):
    """Aircon (receive) class extends AirconBase class"""

    IndoorTemp: float = 0.0
    # Raw byte 5 of the receive half: the room temperature the controller is
    # working with, in 0.25 K steps (raw = round(T * 4) + 61). Compared as a
    # byte, never displayed - see rac_parser._parse_basic_settings().
    ControllerRoomTempRaw: int | None = None
    OutdoorTemp: float = 0.0
    Electric: float | None = None
    ErrorCode: str = ""
    IsSelfCleanOperation: bool = False
    # content[9] & 0x02 - not gated by ModelNr/Capabilities, present in every
    # ordinary status poll. See rac_parser.COMPRESSOR_RUNNING_MASK.
    CompressorRunning: bool = False
    # The whole content[9] byte behind CompressorRunning: bit 0x01 = defrost,
    # bit 0x02 = compressor running.
    OperationStatusRaw: int | None = None
    # The whole content[7] byte. Bit 0x10 there is the echo of the last
    # command[8] we sent, not a unit state flag; the other bits are not
    # established. Kept raw for diagnostics.
    StatusDb5Raw: int | None = None
    # Raw ModelNr byte (content[0] & 127) before mapping to the known 0/1/2
    # values - kept around so an unrecognized value (ModelNr == -1) is still
    # visible as a diagnostic, e.g. for unrecognized-model bug reports.
    ModelNrRaw: int = 0
    # Feature availability per the app's own model_no_type table, looked up
    # from ModelNrRaw - independent of the ModelNr 0/1/2 grouping above,
    # which instead reflects the wire-protocol byte layout.
    Capabilities: ModelCapabilities = field(default_factory=lambda: get_capabilities(0))
    # Populated only after a HomeLeaveModeStatusRequest round-trip (see
    # AirconCommands) - stays None otherwise, including on units that
    # support the feature but haven't been asked yet.
    HomeLeaveModeForCooling: HomeLeaveModeSetting | None = None
    HomeLeaveModeForHeating: HomeLeaveModeSetting | None = None
    # Populated only after a ServiceDataStatusRequest round-trip (see
    # AirconCommands) - stays None otherwise. Carried forward across polls by
    # Device._carry_forward_service_data(), same rationale as HomeLeaveMode
    # above: the unit reports these extension segments exactly once.
    CompressorFrequency: float | None = None  # Hz
    CompressorFrequencyRaw: int | None = None
    OperatingCurrent: float | None = None  # A
    OperatingCurrentRaw: int | None = None
    HotGasTemp: float | None = None  # deg C
    HotGasTempRaw: int | None = None
    EevPulses: int | None = None
    # % of EEV_FULL_OPEN_PULSES, capped at 100; the stroke is assumed, not confirmed per model.
    EevPosition: int | None = None
    # deg C, THI-R1/THI-R3, per indoor unit. None outside the calibrated band,
    # which the raw bytes below still cover - see RacParser._coil_temp().
    IndoorCoilTemp: float | None = None
    IndoorCoilOutletTemp: float | None = None
    # The bytes behind the thermistor and status codes, unconverted. Kept
    # alongside the temperatures because the conversion is only established
    # over part of the range, and calibrating the rest needs the raw reading -
    # see docs/wf-rac-module-reference.md section 5.4.
    IndoorCoilRaw: int | None = None  # THI-R1, per indoor unit
    IndoorCoilOutletRaw: int | None = None  # THI-R3, per indoor unit
    OutdoorCoilRaw: int | None = None  # THO-R1, shared by one outdoor unit
    # deg C from OutdoorCoilRaw, same thermistor model as the indoor coils
    # behind its own series resistor; extrapolated above about 22 C.
    OutdoorCoilTemp: float | None = None
    DischargeSuperheatRaw: int | None = None  # TDSH
    ProtectionRaw: int | None = None  # protection number, answer untested
    Protection: ProtectionState | None = None  # None for a number without a member
    # Silent operation (0xDD); None until a read was answered with its selector.
    SilentOperation: bool | None = None
    IndoorHumidity: int | None = None  # % relative; None for 0 (broken wire), 30 (no sensor), 255
    IndoorHumidityRaw: int | None = None
    # Deprecated, use parser.defrost_detected(). Outdoor unit defrosting
    # (0x0C); None for any answer other than 0x10/0x11. Stays 0x10 during real
    # defrosts, so it carries no defrost information.
    Defrosting: bool | None = None
    DefrostingRaw: int | None = None  # op1 as received
    # Indoor unit hot start (0x0D); None for any answer other than 0x00/0x02.
    HotStart: bool | None = None
    HotStartRaw: int | None = None  # op1 as received
    # Setpoint the indoor unit regulates on (0x05), deg C; None unless op1 is 0x13
    # and op2 carries a value.
    InternalSetpoint: float | None = None
    InternalSetpointRaw: int | None = None  # op2 as received
    # Every operation-data segment of this frame as (op1, op2, op3), keyed by
    # code - decoded or not. The undecoded ones are what a reader without a
    # formula still gets to look at.
    ServiceDataRaw: dict[int, tuple[int, int, int]] = field(default_factory=dict)

    @property
    def operation_mode(self) -> OperationMode | None:
        """OperationMode as an enum, None for a value without a member."""
        return _member(OperationMode, self.OperationMode)

    @property
    def air_flow(self) -> AirFlow | None:
        """AirFlow as an enum, None for AIRFLOW_UNKNOWN or any other non-member."""
        return _member(AirFlow, self.AirFlow)

    @property
    def wind_direction_ud(self) -> WindDirectionUD | None:
        """WindDirectionUD as an enum, None for a value without a member."""
        return _member(WindDirectionUD, self.WindDirectionUD)

    @property
    def wind_direction_lr(self) -> WindDirectionLR | None:
        """WindDirectionLR as an enum, None for no member or an absent field."""
        return _member(WindDirectionLR, self.WindDirectionLR)


@dataclass
class AirconStat(AirconBase):
    """Aircon (command) class extends AirconBase class"""

    # The receive half of an outgoing frame echoes the model byte verbatim, so
    # it needs the value the unit actually reported rather than the coarse
    # ModelNr grouping. None marks a stat built by hand instead of from a
    # received state - see receive_to_bytes() for what it falls back to.
    ModelNrRaw: int | None = None
    IsSelfCleanOperation: bool = False
    IsSelfCleanReset: bool = False
    # See AirconCommands - only ever set explicitly via
    # Device.async_request_home_leave_mode_status()/async_set_home_leave_mode(),
    # never carried over from from_aircon() below.
    HomeLeaveModeStatusRequest: bool = False
    HomeLeaveModeForCooling: HomeLeaveModeSetting | None = None
    HomeLeaveModeForHeating: HomeLeaveModeSetting | None = None
    ExternalTemperature: float | None = None
    # See AirconCommands - only ever set via Device._maybe_request_service_data().
    ServiceDataStatusRequest: tuple[int, ...] = ()
    # See AirconCommands.SilentOperationSet; None sends nothing.
    SilentOperationSet: bool | None = None

    @classmethod
    def from_aircon(cls, aircon: Aircon) -> "AirconStat":
        """Create a command object seeded from the current (received) state."""
        return cls(
            Operation=aircon.Operation,
            OperationMode=aircon.OperationMode,
            AirFlow=aircon.AirFlow,
            WindDirectionUD=aircon.WindDirectionUD,
            WindDirectionLR=aircon.WindDirectionLR,
            PresetTemp=aircon.PresetTemp,
            Entrust=aircon.Entrust,
            ModelNr=aircon.ModelNr,
            ModelNrRaw=aircon.ModelNrRaw,
            Vacant=aircon.Vacant,
            CoolHotJudge=aircon.CoolHotJudge,
            IsSelfCleanOperation=aircon.IsSelfCleanOperation,
            IsSelfCleanReset=False,
        )
