"""Unit tests for wfrac/rac_parser.py - pure logic, no HA/network involved.

Two kinds of ground truth are used here:

1. Live device captures (live_captures.py): real airconStat payloads from a
   physical unit, cross-checked against fields independently computed by
   wfrac_live_monitor.py's own (separately hand-written) decode_fields() at
   capture time - not derived by calling into rac_parser.py itself.
2. Synthetic AirconStat round-trips through receive_to_bytes() ->
   _parse_basic_settings(): these two use a shared "receive" byte layout by
   design (unlike command_to_byte(), which uses a different layout for the
   *command* direction - see test_command_to_byte_self_clean_byte12 below),
   so encoding then decoding should reproduce the original values.
"""

from base64 import b64decode, b64encode

import pytest

from pywfrac import (
    AIRFLOW_UNKNOWN,
    ProtectionState,
    defrost_detected,
    defrost_from_indoor_coil,
    defrost_possible,
    defrost_status_bit,
    hot_start_possible,
    setpoint_compensation,
)
from pywfrac.models.aircon import (
    Aircon,
    AirconStat,
    HomeLeaveModeSetting,
)
from pywfrac.parser import (
    EXTERNAL_TEMPERATURE_MAX,
    EXTERNAL_TEMPERATURE_MIN,
    RCV_AIRFLOW_MASKS,
    SERVICE_DATA_CODE_BY_FIELD,
    SERVICE_DATA_OUTDOOR_COIL_RAW,
    RacParser,
)
from pywfrac.utils import find_match, indoorTempList

from .live_captures import LIVE_CAPTURES


@pytest.fixture
def parser() -> RacParser:
    return RacParser()


# --- find_match (utils.py) ---------------------------------------------


def test_find_match_returns_index_of_first_match():
    assert find_match(16, 8, 16, 12, 4) == 1


def test_find_match_returns_minus_one_when_absent():
    assert find_match(99, 8, 16, 12, 4) == -1


# --- translate_bytes() against real live captures -----------------------


@pytest.mark.parametrize("name", LIVE_CAPTURES.keys())
def test_translate_bytes_matches_live_capture(parser, name):
    payload, expected = LIVE_CAPTURES[name]
    aircon = parser.translate_bytes(payload)

    assert aircon.Operation == expected["Operation"]
    assert aircon.OperationMode == expected["OperationMode"]
    assert aircon.PresetTemp == expected["PresetTemp"]
    assert aircon.AirFlow == expected["AirFlow"]
    assert aircon.ModelNrRaw == expected["ModelNrRaw"]
    assert aircon.Vacant == expected["Vacant"]


def test_translate_bytes_temperatures_are_in_table_range(parser):
    # Real captures don't have an independently-known exact IndoorTemp/
    # OutdoorTemp (the monitor script didn't record those separately), but
    # both must land inside the respective lookup table's range - anything
    # else means the segment offset math or table indexing is broken.
    payload, _ = LIVE_CAPTURES["on_cool"]
    aircon = parser.translate_bytes(payload)
    assert -50.0 <= aircon.OutdoorTemp <= 43.0
    assert -30.0 <= aircon.IndoorTemp <= 52.0


def test_translate_bytes_model_nr_1_maps_directly(parser):
    payload, _ = LIVE_CAPTURES["on_cool"]
    aircon = parser.translate_bytes(payload)
    assert aircon.ModelNrRaw == 1
    assert aircon.ModelNr == 1


# --- ModelNr edge cases (_parse_basic_settings) --------------------------


def test_model_nr_raw_3_maps_to_model_nr_2(parser):
    # ZT series (2026 model line, see #189) - same wire-protocol byte layout
    # as ModelNr 2, but a different raw byte value. Its #187 capability table
    # (Capabilities) is looked up from ModelNrRaw directly and does *not*
    # collapse the same way - see test_capabilities.py.
    ac = Aircon()
    content = [3] + [0] * 17
    parser._parse_basic_settings(ac, content)
    assert ac.ModelNrRaw == 3
    assert ac.ModelNr == 2
    assert ac.Capabilities.vacant_property is True


def test_model_nr_raw_4_maps_to_model_nr_2(parser):
    # Global-2026 has self-clean like ZT-2025, so it shares the ModelNr 2
    # self-clean bits while its capabilities come from its own table.
    ac = Aircon()
    content = [4] + [0] * 17
    parser._parse_basic_settings(ac, content)
    assert ac.ModelNrRaw == 4
    assert ac.ModelNr == 2
    assert ac.Capabilities.entrust is True
    assert ac.Capabilities.operation_data is True


def test_model_nr_raw_5_maps_to_model_nr_0(parser):
    ac = Aircon()
    content = [5] + [0] * 17
    parser._parse_basic_settings(ac, content)
    assert ac.ModelNrRaw == 5
    assert ac.ModelNr == 0
    assert ac.Capabilities.self_clean_operation is False


def test_model_nr_raw_6_maps_to_model_nr_2(parser):
    ac = Aircon()
    content = [6] + [0] * 17
    parser._parse_basic_settings(ac, content)
    assert ac.ModelNrRaw == 6
    assert ac.ModelNr == 2
    assert ac.Capabilities.self_clean_operation is True
    assert ac.Capabilities.vacant_property is False


def test_model_nr_raw_unrecognized_yields_minus_one(parser):
    ac = Aircon()
    content = [99] + [0] * 17
    parser._parse_basic_settings(ac, content)
    assert ac.ModelNrRaw == 99
    assert ac.ModelNr == -1


@pytest.mark.parametrize("raw,expected", [(0, 0), (1, 1), (2, 2)])
def test_model_nr_raw_known_values(parser, raw, expected):
    ac = Aircon()
    content = [raw] + [0] * 17
    parser._parse_basic_settings(ac, content)
    assert ac.ModelNr == expected


# --- ErrorCode (byte 6: bit7 = M vs E, low 7 bits = code) ----------------
# Ground truth cross-checked against the official app's AirconStatCoder.java:
# bit7 set -> "M<code>" (maintenance code), bit7 clear + code!=0 -> "E<code>".
# A prior `(content[6] & -128) <= 0` check was always true (AND of a signed
# byte with -128 can only yield 0 or -128, both <= 0), so the "E" branch was
# dead code and every non-zero code surfaced as "M".


@pytest.mark.parametrize(
    "byte6,expected",
    [
        (0, "00"),
        (5, "E5"),
        (127, "E127"),
        (-128, "M00"),
        (-127, "M01"),
        (-1, "M127"),
    ],
)
def test_error_code_decodes_m_vs_e_by_bit7(parser, byte6, expected):
    ac = Aircon()
    content = [1] + [0] * 5 + [byte6] + [0] * 11
    parser._parse_basic_settings(ac, content)
    assert ac.ErrorCode == expected


# --- OperationMode's "-1 => AUTO" edge case ------------------------------


def test_operation_mode_no_bit_set_decodes_to_auto(parser):
    # RCV_MODE_MASKS[0] (AUTO) == 0, i.e. AUTO is legitimately encoded as
    # "none of the cool/heat/fan/dry bits are set" - find_match() therefore
    # returns -1 (no match in the candidate list), and +1 recovers AUTO (0).
    # Confirmed against a real live capture (LIVE_CAPTURES["on_auto"]).
    ac = Aircon()
    content = [0, 0, 0b00000001, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
    parser._parse_basic_settings(ac, content)
    assert ac.OperationMode == 0


# --- _parse_temperatures: index-bound regression + electric -------------


def test_parse_temperatures_trailing_partial_segment_is_ignored(parser):
    # Regression test for the `len(vals) - 3` loop bound (previously
    # `len(vals)`): a trailing segment shorter than 4 bytes must be skipped,
    # not raise IndexError on vals[i+1]/[i+2]/[i+3].
    ac = Aircon()
    full_outdoor_segment = [-128, 16, 100, 0]  # tag=-128 sub=16 -> OutdoorTemp
    trailing_partial = [-128, 16]  # only 2 of 4 bytes - must not be read
    parser._parse_temperatures(ac, full_outdoor_segment + trailing_partial)
    assert ac.OutdoorTemp == pytest.approx(2.7)  # outdoorTempList[100]


def test_parse_temperatures_indoor_and_outdoor(parser):
    ac = Aircon()
    vals = [-128, 16, 100, 0, -128, 32, 50, 0]
    parser._parse_temperatures(ac, vals)
    assert ac.OutdoorTemp == pytest.approx(2.7)  # outdoorTempList[100]
    assert ac.IndoorTemp == pytest.approx(-7.5)  # indoorTempList[50]


def test_parse_temperatures_electric(parser):
    ac = Aircon()
    # tag=-108, sub=16 -> electric, value bytes little-endian * 0.25
    vals = [-108, 16, 40, 0]
    parser._parse_temperatures(ac, vals)
    assert ac.Electric == pytest.approx(10.0)  # 40 * 0.25


def test_parse_temperatures_unknown_segment_does_not_raise(parser):
    ac = Aircon()
    parser._parse_temperatures(ac, [1, 2, 3, 4])
    assert ac.Electric is None


def test_parse_temperatures_unknown_subtag_under_temp_tag_does_not_raise(parser):
    # tag=-128 (the indoor/outdoor temp tag) but an unrecognized sub-tag -
    # a different code path than an entirely unknown tag above.
    ac = Aircon()
    parser._parse_temperatures(ac, [-128, 99, 0, 0])
    assert ac.OutdoorTemp == 0.0
    assert ac.IndoorTemp == 0.0


# --- HomeLeaveMode (Tag 248 extension segment, #187 capability index 7) --


def test_parse_temperatures_home_leave_mode_all_six_subcodes_present(parser):
    ac = Aircon()
    # tag=-8 (248 signed), sub=16 (status marker), subcodes 27-32 in order:
    # cool rule, heat rule, cool setting, heat setting, cool airflow, heat airflow.
    vals = []
    for sub, value in zip((27, 28, 29, 30, 31, 32), (70, 0, 66, 20, 3, 7)):
        vals += [-8, 16, sub, value]
    parser._parse_temperatures(ac, vals)
    assert ac.HomeLeaveModeForCooling == HomeLeaveModeSetting(
        TempRule=35.0, TempSetting=33.0, AirFlow=1
    )
    assert ac.HomeLeaveModeForHeating == HomeLeaveModeSetting(
        TempRule=0.0, TempSetting=10.0, AirFlow=3
    )


def test_parse_temperatures_home_leave_mode_unreadable_airflow(parser):
    """An unknown nibble has to say so, not read as the last option.

    find_match() answers -1, which a caller indexing its own option list
    accepts silently and reports as the top fan step.
    """
    vals = []
    # 9 is not one of HOME_LEAVE_MODE_AIRFLOW_BYTES.
    for sub, value in zip((27, 28, 29, 30, 31, 32), (70, 0, 66, 20, 9, 7)):
        vals += [-8, 16, sub, value]
    ac = Aircon()

    parser._parse_temperatures(ac, vals)

    assert ac.HomeLeaveModeForCooling.AirFlow == AIRFLOW_UNKNOWN
    assert ac.HomeLeaveModeForHeating.AirFlow == 3


def test_parse_temperatures_home_leave_mode_partial_does_not_commit(parser):
    # Mirrors AirconStatCoder.byteToStat's all-or-nothing commit: five of six
    # subcodes present must leave both sides None, not a half-filled result.
    ac = Aircon()
    vals = []
    for sub, value in zip((27, 28, 29, 30, 31), (70, 0, 66, 20, 0)):
        vals += [-8, 16, sub, value]
    parser._parse_temperatures(ac, vals)
    assert ac.HomeLeaveModeForCooling is None
    assert ac.HomeLeaveModeForHeating is None


def test_home_leave_mode_trailer_default_is_the_plain_sentinel(parser):
    # Every command that doesn't touch HomeLeaveMode (i.e. every command this
    # integration sent before this feature existed) must keep producing the
    # same 5-byte "nothing to send" sentinel.
    stat = _base_stat()
    assert parser._variable_trailer(stat) == bytearray([1, 255, 255, 255, 255])


def test_home_leave_mode_trailer_status_request(parser):
    stat = _base_stat(HomeLeaveModeStatusRequest=True)
    trailer = parser._variable_trailer(stat)
    assert trailer[0] == 6  # six 4-byte groups
    groups = [trailer[1 + i * 4 : 5 + i * 4] for i in range(6)]
    for group, sub in zip(groups, (27, 28, 29, 30, 31, 32)):
        assert list(group) == [248, 255, sub, 0]


def test_home_leave_mode_trailer_set_values(parser):
    stat = _base_stat(
        HomeLeaveModeForCooling=HomeLeaveModeSetting(TempRule=35.0, TempSetting=33.0, AirFlow=0),
        HomeLeaveModeForHeating=HomeLeaveModeSetting(TempRule=0.0, TempSetting=10.0, AirFlow=4),
    )
    trailer = parser._variable_trailer(stat)
    assert trailer[0] == 6
    groups = [trailer[1 + i * 4 : 5 + i * 4] for i in range(6)]
    expected = [
        (27, 70),
        (28, 0),
        (29, 66),
        (30, 20),
        (31, 0),
        (32, 14),
    ]
    for group, (sub, value) in zip(groups, expected):
        assert list(group) == [248, 0, sub, value]


def test_home_leave_mode_encode_decode_round_trip(parser):
    # Encode a "set" trailer, then feed the same 4-byte groups (with the
    # status marker 16 substituted for the write marker 0/255, as a real
    # response would use) back through the decoder.
    stat = _base_stat(
        HomeLeaveModeForCooling=HomeLeaveModeSetting(TempRule=35.0, TempSetting=33.0, AirFlow=2),
        HomeLeaveModeForHeating=HomeLeaveModeSetting(TempRule=0.0, TempSetting=10.0, AirFlow=1),
    )
    trailer = parser._variable_trailer(stat)
    signed = lambda b: b - 256 if b > 127 else b
    groups = [trailer[1 + i * 4 : 5 + i * 4] for i in range(6)]
    vals = []
    for group in groups:
        tag, _marker, sub, value = group
        vals += [signed(tag), 16, sub, value]

    ac = Aircon()
    parser._parse_temperatures(ac, vals)
    assert ac.HomeLeaveModeForCooling == stat.HomeLeaveModeForCooling
    assert ac.HomeLeaveModeForHeating == stat.HomeLeaveModeForHeating


def test_service_data_trailer_status_request(parser):
    requested_codes = (0x90, 0x13, 0x11)
    stat = _base_stat(ServiceDataStatusRequest=requested_codes)
    trailer = parser._variable_trailer(stat)
    assert trailer[0] == len(requested_codes)
    groups = [trailer[1 + i * 4 : 5 + i * 4] for i in range(len(requested_codes))]
    for group, code in zip(groups, sorted(requested_codes)):
        # OP1=OP2=OP3=255 -> "report current value", never 0 (a write to the
        # climate MCU).
        assert list(group) == [code, 255, 255, 255]


def test_parse_temperatures_service_data_segments(parser):
    # Real values from a live batched request (Klima Schlafzimmer) - see
    # wf-rac-module-reference.md §5.4. Unlike HomeLeaveMode's Tag 248, op1
    # carries data (part of the frequency formula) rather than a fixed
    # status marker.
    signed = lambda b: b - 256 if b > 127 else b
    vals = []
    for code, op1, op2 in (
        (0x11, 0x10, 0xC8),
        (0x90, 0x10, 0x04),
        (0x85, 0x10, 0x15),
        (0x13, 0x10, 0x6A),
        (0x81, 0x20, 0x2F),
        (0x82, 0x10, 0x43),
        (0x87, 0x10, 0x5D),
        (0xB1, 0x10, 0x0C),
        (0x7C, 0x10, 0x03),
    ):
        vals += [signed(code), op1, op2, 0]

    ac = Aircon()
    parser._parse_temperatures(ac, vals)

    assert ac.CompressorFrequency == pytest.approx(20.0)
    assert ac.CompressorFrequencyRaw == 0x10C8
    assert ac.OperatingCurrent == pytest.approx(4 * 14 / 51)
    assert ac.OperatingCurrentRaw == 0x04
    assert ac.HotGasTemp == pytest.approx(42.5)
    assert ac.HotGasTempRaw == 0x15
    assert ac.EevPulses == 106
    assert ac.EevPosition == 21
    # 0x2F = 47 and 0x5D = 93 through the thermistor curve, see
    # COIL_SERIES_RESISTOR. 93 lands on room temperature, which is where a
    # coil settles after a long standstill.
    assert ac.IndoorCoilTemp == pytest.approx(5.5)
    assert ac.IndoorCoilOutletTemp == pytest.approx(23.2)
    # Both coils also publish the byte they were converted from: that is what
    # the missing part of the curve has to be measured against.
    assert ac.IndoorCoilRaw == 0x2F
    assert ac.IndoorCoilOutletRaw == 0x5D
    # No conversion is known for these three, so they stay raw bytes.
    assert ac.OutdoorCoilRaw == 0x43
    assert ac.DischargeSuperheatRaw == 0x0C
    assert ac.ProtectionRaw == 0x03
    assert ac.Protection is ProtectionState.CURRENT_SAFE_PRIMARY


def test_silent_operation_trailer_is_the_write_segment_alone(parser):
    for state, op1 in ((True, 1), (False, 0)):
        trailer = parser._variable_trailer(_base_stat(SilentOperationSet=state))
        assert list(trailer) == [1, 0x21, op1, 255, 255]


def test_silent_operation_write_travels_in_a_set_bit_free_block(parser):
    # The segment is the only thing that may change on the unit; the block
    # around it must be the read-only one, not a command echoing the state.
    stat = _base_stat(SilentOperationSet=True)
    assert parser._is_status_request(stat)
    assert parser.status_request_to_byte(stat) != parser.command_to_byte(stat)


def test_silent_operation_unset_sends_nothing(parser):
    stat = _base_stat()
    assert stat.SilentOperationSet is None
    assert not parser._is_status_request(stat)


@pytest.mark.parametrize(
    ("op1", "op2", "expected"),
    [
        # Read back from both indoor units after a write (27.09. and 03.10.2026).
        (0x80, 0x20, True),
        (0x80, 0x00, False),
        # Without the selector the flags byte means nothing.
        (0x10, 0x20, None),
    ],
)
def test_parse_temperatures_silent_operation(parser, op1, op2, expected):
    ac = Aircon()
    parser._parse_temperatures(ac, [0xDD - 256, op1 - 256 if op1 > 127 else op1, op2, 0])
    assert ac.SilentOperation is expected


@pytest.mark.parametrize(
    ("op2", "expected"),
    [
        (47, 47),
        (31, 31),
        (100, 100),
        # Units without a humidity sensor answer a constant 30.
        (30, None),
        # A broken sensor wire reads 0.
        (0, None),
        (0xFF, None),
    ],
)
def test_parse_temperatures_humidity(parser, op2, expected):
    ac = Aircon()
    parser._parse_temperatures(ac, [0xAD - 256, 0x10, op2 - 256 if op2 > 127 else op2, -1])
    assert ac.IndoorHumidity == expected
    assert ac.IndoorHumidityRaw == op2


@pytest.mark.parametrize(
    ("op1", "expected"),
    [
        (0x10, False),
        (0x11, True),
        # Anything else is not a defrost answer we know.
        (0x12, None),
        (0x01, None),
        (0x00, None),
        (0xFF, None),
    ],
)
def test_parse_temperatures_defrosting(parser, op1, expected):
    ac = Aircon()
    parser._parse_temperatures(ac, [0x0C, op1 - 256 if op1 > 127 else op1, -1, -1])
    assert ac.Defrosting is expected
    assert ac.DefrostingRaw == op1


@pytest.mark.parametrize(
    ("op1", "expected"),
    [
        (0x00, False),
        (0x02, True),
        # Another model has answered 0x01; its meaning is unknown.
        (0x01, None),
        (0xFF, None),
    ],
)
def test_parse_temperatures_hot_start(parser, op1, expected):
    ac = Aircon()
    parser._parse_temperatures(ac, [0x0D, op1 - 256 if op1 > 127 else op1, -1, -1])
    assert ac.HotStart is expected
    assert ac.HotStartRaw == op1


@pytest.mark.parametrize(
    ("op1", "op2", "expected", "raw"),
    [
        (0x13, 0x30, 24.0, 0x30),
        (0x13, 0x2D, 22.5, 0x2D),
        # 0xFF is the "no value" filler.
        (0x13, 0xFF, None, 0xFF),
        # Another selector is not this reading.
        (0x12, 0x30, None, None),
        (0x00, 0x30, None, None),
    ],
)
def test_parse_temperatures_internal_setpoint(parser, op1, op2, expected, raw):
    ac = Aircon()
    parser._parse_temperatures(ac, [0x05, op1, op2 - 256 if op2 > 127 else op2, -1])
    assert ac.InternalSetpoint == expected
    assert ac.InternalSetpointRaw == raw


@pytest.mark.parametrize(
    ("op2", "expected"),
    [
        (0, ProtectionState.NORMAL),
        (8, ProtectionState.FROST_PROTECTION),
        (18, ProtectionState.ACTIVE_FILTER_FAULT),
        # 13 is unassigned in MHI's table; anything past 18 is unknown.
        (13, None),
        (19, None),
        (0xFF, None),
    ],
)
def test_parse_temperatures_protection(parser, op2, expected):
    ac = Aircon()
    parser._parse_temperatures(ac, [0x7C, 0x10, op2 - 256 if op2 > 127 else op2, -1])
    assert ac.Protection is expected
    assert ac.ProtectionRaw == op2


def test_parse_temperatures_keeps_every_operation_data_segment_raw(parser):
    # One decoded code, one nobody has a formula for: both reach ServiceDataRaw.
    ac = Aircon()
    parser._parse_temperatures(ac, [0x11, 0x10, 0x14, 0, 0xD2 - 256, 0x10, 0x01, -1])
    assert ac.ServiceDataRaw == {0x11: (0x10, 0x14, 0x00), 0xD2: (0x10, 0x01, 0xFF)}


def test_parse_temperatures_fixed_tags_are_not_operation_data(parser):
    ac = Aircon()
    parser._parse_temperatures(ac, [-128, 16, 100, -1, -108, 16, 4, 0])
    assert ac.ServiceDataRaw == {}


def test_parse_temperatures_service_data_absent_by_default(parser):
    # A plain poll without a prior ServiceDataStatusRequest must leave every
    # field at its None default (see AirconCommands), not e.g. 0.
    ac = Aircon()
    parser._parse_temperatures(ac, [])
    assert ac.CompressorFrequency is None
    assert ac.CompressorFrequencyRaw is None
    assert ac.OperatingCurrent is None
    assert ac.OperatingCurrentRaw is None
    assert ac.HotGasTemp is None
    assert ac.HotGasTempRaw is None
    assert ac.EevPulses is None
    assert ac.EevPosition is None
    assert ac.IndoorCoilTemp is None
    assert ac.IndoorCoilOutletTemp is None
    assert ac.IndoorCoilRaw is None
    assert ac.IndoorCoilOutletRaw is None
    assert ac.OutdoorCoilRaw is None
    assert ac.DischargeSuperheatRaw is None
    assert ac.ProtectionRaw is None
    assert ac.Protection is None
    assert ac.SilentOperation is None
    assert ac.IndoorHumidity is None
    assert ac.IndoorHumidityRaw is None
    assert ac.Defrosting is None
    assert ac.DefrostingRaw is None
    assert ac.HotStart is None
    assert ac.HotStartRaw is None
    assert ac.InternalSetpoint is None
    assert ac.InternalSetpointRaw is None
    assert ac.ServiceDataRaw == {}


def test_coil_temp_converts_the_heating_range(parser):
    # Where the old table stopped: a heating coil spends its whole season above
    # byte 127, and every one of those polls used to report no temperature.
    ac = Aircon()
    parser._parse_temperatures(ac, [0x81 - 256, 0x20, 0x80, 0])
    assert ac.IndoorCoilTemp == pytest.approx(33.8)
    assert ac.IndoorCoilRaw == 0x80


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(129, 34.1), (152, 40.7), (170, 45.8)],
)
def test_coil_temp_matches_the_infrared_measurements(parser, raw, expected):
    # The three heating-run points measured against a thermometer on the fins
    # (11.08.2026), which is what COIL_SERIES_RESISTOR was fitted to. A change
    # to the constants that moves these has to be re-measured, not re-guessed.
    ac = Aircon()
    parser._parse_temperatures(ac, [0x81 - 256, 0x20, raw, 0])
    assert ac.IndoorCoilTemp == pytest.approx(expected)


def test_coil_temp_rejects_a_zero_byte(parser):
    # 0 is the divider's endpoint, not a temperature - the curve would run off
    # to nonsense there rather than report a cold coil.
    ac = Aircon()
    parser._parse_temperatures(ac, [0x81 - 256, 0x20, 0, 0])
    assert ac.IndoorCoilTemp is None
    assert ac.IndoorCoilRaw == 0


@pytest.mark.parametrize("raw", [0, 8, 15, 16, 17])
def test_hot_gas_temp_below_the_conversion_range_reports_nothing(parser, raw):
    # An idle outdoor unit parks here for hours. byte/2 + 32 turns those bytes
    # into a steady 32-40 C, which reads like a running crankcase heater on a
    # unit that has none (#288) - the source states the conversion only from
    # byte 0x12 upwards, below it the sensor means "30 C or colder".
    ac = Aircon()
    parser._parse_temperatures(ac, [0x85 - 256, 0x10, raw, 0])
    assert ac.HotGasTemp is None
    # The byte still goes out, so the distinction stays available.
    assert ac.HotGasTempRaw == raw


@pytest.mark.parametrize(("raw", "expected"), [(0x12, 41.0), (0x15, 42.5)])
def test_hot_gas_temp_converts_from_the_threshold_upwards(parser, raw, expected):
    ac = Aircon()
    parser._parse_temperatures(ac, [0x85 - 256, 0x10, raw, 0])
    assert ac.HotGasTemp == pytest.approx(expected)


def test_to_base64_default_length_unchanged_by_home_leave_mode(parser):
    from base64 import b64decode

    stat = _base_stat()
    decoded = b64decode(parser.to_base64(stat))
    assert len(decoded) == 50


def test_calculate_electric_little_endian():
    # 0x0100 little-endian = 256, * 0.25 = 64.0
    assert RacParser._calculate_electric([0, 1]) == pytest.approx(64.0)


def test_calculate_electric_handles_negative_signed_bytes():
    # Signed-byte input (as produced by translate_bytes's sign conversion)
    # must be normalized back to unsigned before the little-endian read.
    assert RacParser._calculate_electric([-1, 0]) == pytest.approx(63.75)  # 255 * 0.25


# --- CRC16 (regression lock - see module docstring for why) -------------


def test_crc16_of_empty_input_is_the_initial_value(parser):
    # No bytes -> the bit loop never runs, so this holds by construction,
    # not just as a snapshot of current behavior.
    assert parser.crc16ccitt([]) == 0xFFFF


def test_crc16_known_value(parser):
    assert parser.crc16ccitt(list(b"123456789")) == 0x29B1


def test_add_crc16_appends_little_endian(parser):
    buf = parser.add_crc16(bytearray([1, 2, 3]))
    crc = parser.crc16ccitt([1, 2, 3])
    assert buf[-2:] == bytearray([crc & 0xFF, (crc >> 8) & 0xFF])


# --- encode/decode round trip via the shared "receive" byte layout ------


@pytest.mark.parametrize(
    "stat_kwargs",
    [
        {
            "Operation": True,
            "OperationMode": 0,
            "AirFlow": 0,
            "WindDirectionUD": 0,
            "WindDirectionLR": 0,
        },
        {
            "Operation": True,
            "OperationMode": 1,
            "AirFlow": 1,
            "WindDirectionUD": 2,
            "WindDirectionLR": 3,
        },
        {
            "Operation": True,
            "OperationMode": 2,
            "AirFlow": 4,
            "WindDirectionUD": 4,
            "WindDirectionLR": 7,
        },
        {
            "Operation": False,
            "OperationMode": 3,
            "AirFlow": 2,
            "WindDirectionUD": 3,
            "WindDirectionLR": 5,
        },
        {
            "Operation": True,
            "OperationMode": 4,
            "AirFlow": 3,
            "WindDirectionUD": 1,
            "WindDirectionLR": 1,
        },
    ],
)
def test_receive_to_bytes_round_trips_through_parse_basic_settings(parser, stat_kwargs):
    stat = AirconStat(
        PresetTemp=23.5,
        Entrust=False,
        ModelNr=1,
        Vacant=True,
        CoolHotJudge=True,
        **stat_kwargs,
    )
    content = parser.receive_to_bytes(stat)
    ac = Aircon()
    parser._parse_basic_settings(ac, content)

    assert ac.Operation == stat.Operation
    assert ac.OperationMode == stat.OperationMode
    assert ac.AirFlow == stat.AirFlow
    assert ac.WindDirectionUD == stat.WindDirectionUD
    assert ac.WindDirectionLR == stat.WindDirectionLR
    assert ac.PresetTemp == stat.PresetTemp
    assert ac.Entrust == stat.Entrust
    assert ac.ModelNr == stat.ModelNr
    assert ac.Vacant == stat.Vacant
    assert ac.CoolHotJudge == stat.CoolHotJudge


# --- fan field: a nibble the tables do not cover -------------------------
#
# 15 & content[3] spans 0-15 while only {7, 0, 1, 2, 6} are known, so eight
# values are unaccounted for. find_match() answers -1 for them, and -1 is the
# one out-of-range index a list accepts without complaint - a caller reading
# the field through its own fan-mode list would silently report the last entry.


@pytest.mark.parametrize("nibble", [3, 4, 5, 8, 9, 10, 11, 12, 13, 15])
def test_an_unknown_fan_nibble_decodes_out_of_range(parser, nibble):
    content = parser.receive_to_bytes(_base_stat())
    content[3] = (content[3] & ~15) | nibble
    ac = Aircon()

    parser._parse_basic_settings(ac, content)

    assert ac.AirFlow == AIRFLOW_UNKNOWN
    assert ac.AirFlow not in RCV_AIRFLOW_MASKS
    # The point of a positive marker: indexing raises instead of wrapping.
    with pytest.raises(IndexError):
        ["auto", "quiet", "low", "medium", "high"][ac.AirFlow]


@pytest.mark.parametrize("build", ["command_to_byte", "receive_to_bytes"])
def test_a_fan_value_without_an_encoding_is_refused(parser, build):
    # Both halves travel in the same frame, so both have to refuse.
    with pytest.raises(ValueError, match="no encoding for AirFlow 5"):
        getattr(parser, build)(_base_stat(AirFlow=AIRFLOW_UNKNOWN))


def test_the_refusal_says_the_value_came_from_the_unit(parser):
    # The message reaches a caller through to_base64()'s wrapper, where a bare
    # key would say nothing about what went wrong or where it came from.
    with pytest.raises(ValueError, match="cannot read"):
        parser.command_to_byte(_base_stat(AirFlow=AIRFLOW_UNKNOWN))


def test_a_fan_value_that_is_merely_wrong_is_refused_without_that_note(parser):
    with pytest.raises(ValueError, match="no encoding for AirFlow 99") as refusal:
        parser.command_to_byte(_base_stat(AirFlow=99))
    assert "cannot read" not in str(refusal.value)


def test_an_unencodable_fan_value_fails_the_whole_frame(parser):
    # to_base64() is the only way a frame reaches the device, and it turns the
    # refusal into the encode error its callers already handle - rather than
    # sending a cleared nibble that the module reads back as a real fan step.
    with pytest.raises(ValueError, match="Failed to encode aircon state"):
        parser.to_base64(_base_stat(AirFlow=AIRFLOW_UNKNOWN))


def test_receive_to_bytes_entrust_round_trips(parser):
    stat = AirconStat(
        Operation=True,
        OperationMode=0,
        AirFlow=0,
        WindDirectionUD=0,
        WindDirectionLR=0,
        PresetTemp=22.0,
        Entrust=True,
        ModelNr=0,
        Vacant=False,
        CoolHotJudge=False,
    )
    content = parser.receive_to_bytes(stat)
    ac = Aircon()
    parser._parse_basic_settings(ac, content)
    assert ac.Entrust is True


# --- receive_to_bytes(): byte 0 carries the reported model constant -----
#
# ModelNr folds ZT (raw 3) and Global-2026 (raw 4) onto 2 and leaves anything
# unrecognised at -1, so echoing it would send a ZT unit a 2 and a PAC unit
# nothing. The app echoes
# the reported byte instead, and a mismatch here is what other clients saw
# answered with result 12.


@pytest.mark.parametrize(
    ("model_nr", "model_nr_raw"),
    [(1, 1), (2, 2), (2, 3), (2, 4), (0, 5), (2, 6), (-1, 64)],
)
def test_receive_to_bytes_preserves_raw_model_byte(parser, model_nr, model_nr_raw):
    stat = _base_stat(ModelNr=model_nr, ModelNrRaw=model_nr_raw)
    assert parser.receive_to_bytes(stat)[0] == model_nr_raw


@pytest.mark.parametrize(
    ("model_nr", "expected"),
    [(1, 1), (2, 2), (0, 0), (-1, 0)],
)
def test_receive_to_bytes_falls_back_to_model_nr_without_raw(parser, model_nr, expected):
    # Only hand-built stats get here - from_aircon() always carries the raw
    # byte along - and the byte has to stay inside the seven-bit model field.
    stat = _base_stat(ModelNr=model_nr)
    assert parser.receive_to_bytes(stat)[0] == expected


# --- command_to_byte(): command-direction self-clean encoding -----------
#
# IsSelfCleanOperation is *not* part of the round-trip tests above: the
# command direction (command_to_byte/receive_to_bytes, byte 12, masks
# 144/128) and the status direction (_parse_basic_settings, byte 15 bit 0)
# are genuinely different fields in the wire protocol, confirmed against
# the decompiled official app (fremde-projekte/WF-RAC/AirconStatCoder.py:
# COMMAND_OPERATION_MODE2_ON/OFF write byte 12, STATUS_OPERATION_MODE2_ON
# reads byte 15). They are not meant to mirror each other.


def _base_stat(**overrides) -> AirconStat:
    defaults = dict(
        Operation=True,
        OperationMode=1,
        AirFlow=0,
        WindDirectionUD=0,
        WindDirectionLR=0,
        PresetTemp=22.0,
        Entrust=False,
        ModelNr=1,
        Vacant=False,
        CoolHotJudge=True,
        IsSelfCleanOperation=False,
        IsSelfCleanReset=False,
    )
    defaults.update(overrides)
    return AirconStat(**defaults)


def test_command_to_byte_cool_hot_judge_false_sets_byte8(parser):
    stat_byte = parser.command_to_byte(_base_stat(CoolHotJudge=False))
    assert stat_byte[8] & 8 == 8


def test_command_to_byte_cool_hot_judge_true_leaves_byte8_bit_unset(parser):
    stat_byte = parser.command_to_byte(_base_stat(CoolHotJudge=True))
    assert stat_byte[8] & 8 == 0


def test_command_to_byte_self_clean_on_sets_byte12(parser):
    stat_byte = parser.command_to_byte(_base_stat(IsSelfCleanOperation=True, ModelNr=1))
    assert stat_byte[12] & 144 == 144


def test_command_to_byte_self_clean_off_sets_byte12(parser):
    stat_byte = parser.command_to_byte(_base_stat(IsSelfCleanOperation=False, ModelNr=1))
    assert stat_byte[12] & 144 == 128


def test_command_to_byte_self_clean_skipped_for_unsupported_model(parser):
    on = parser.command_to_byte(_base_stat(IsSelfCleanOperation=True, ModelNr=0))
    off = parser.command_to_byte(_base_stat(IsSelfCleanOperation=False, ModelNr=0))
    # ModelNr not in (1, 2): command_to_byte returns before touching the
    # self-clean bits at all, so both must produce identical byte 12.
    assert on[12] == off[12]


def test_parse_basic_settings_self_clean_reads_byte15_bit0(parser):
    ac_on = Aircon()
    content_on = [1] + [0] * 14 + [1, 0, 0]  # ModelNr=1, byte[15] bit0 set
    parser._parse_basic_settings(ac_on, content_on)
    assert ac_on.IsSelfCleanOperation is True

    ac_off = Aircon()
    content_off = [1] + [0] * 17
    parser._parse_basic_settings(ac_off, content_off)
    assert ac_off.IsSelfCleanOperation is False


def test_parse_basic_settings_compressor_running_reads_byte9_bit1(parser):
    ac_on = Aircon()
    content_on = [0] * 9 + [2] + [0] * 8  # byte[9] bit 0x02 set
    parser._parse_basic_settings(ac_on, content_on)
    assert ac_on.CompressorRunning is True

    ac_off = Aircon()
    content_off = [0] * 18
    parser._parse_basic_settings(ac_off, content_off)
    assert ac_off.CompressorRunning is False


# --- to_base64() smoke test ----------------------------------------------


def test_to_base64_roundtrips_through_b64decode(parser):
    from base64 import b64decode

    stat = _base_stat()
    encoded = parser.to_base64(stat)
    decoded = b64decode(encoded)
    # command (18 + 5 + 2) + receive (18 + 5 + 2) = 50 bytes
    assert len(decoded) == 50


def test_to_base64_wraps_failures_in_value_error(parser):
    with pytest.raises(ValueError):
        parser.to_base64(None)


def test_translate_bytes_wraps_failures_in_value_error(parser):
    with pytest.raises(ValueError):
        parser.translate_bytes("not valid base64!!!")


def test_status_request_block_leaves_every_set_bit_clear(parser):
    stat = _base_stat(ServiceDataStatusRequest=(0x11,))
    block = parser.status_request_to_byte(stat)
    # Power DB0[1], mode DB0[5], vane DB0[7]/DB1[7], fan DB1[3], setpoint
    # DB2[7], plus the extended bytes command_to_byte() fills in.
    assert list(block) == [0, 0, 0, 0, 0, 255, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]


def test_a_status_request_is_empty_unless_it_is_told_to_carry_the_state(parser):
    stat = _base_stat(Operation=True, PresetTemp=23.0, ServiceDataStatusRequest=(0x11,))

    assert parser.status_request_to_byte(stat) != parser.command_to_byte(stat)


def test_a_carrying_status_request_is_the_full_state_block(parser):
    """The shape the manufacturer's app uses: the state, sent straight back."""
    parser.status_request_carries_state = True
    stat = _base_stat(Operation=True, PresetTemp=23.0, ServiceDataStatusRequest=(0x11,))

    assert parser.status_request_to_byte(stat) == parser.command_to_byte(stat)


@pytest.mark.parametrize(
    ("index", "name"),
    [
        pytest.param(2, "power, mode and the vertical vane", id="byte-2"),
        pytest.param(3, "fan step and the vertical vane", id="byte-3"),
        pytest.param(4, "setpoint", id="byte-4"),
        pytest.param(12, "horizontal vane and entrust", id="byte-12"),
    ],
)
def test_carrying_fills_the_bytes_the_empty_block_leaves_at_zero(parser, index, name):
    """These are the bytes a module that applies the empty frame reads as a
    command to clear the setting - see issue #329."""
    stat = _base_stat(
        Operation=True,
        OperationMode=2,
        AirFlow=3,
        WindDirectionUD=3,
        WindDirectionLR=3,
        PresetTemp=23.0,
        ServiceDataStatusRequest=(0x11,),
    )
    assert parser.status_request_to_byte(stat)[index] == 0, name

    parser.status_request_carries_state = True

    assert parser.status_request_to_byte(stat)[index] != 0, name


def test_the_carried_setpoint_travels_with_its_set_bit(parser):
    parser.status_request_carries_state = True
    stat = _base_stat(Operation=True, PresetTemp=23.0, ServiceDataStatusRequest=(0x11,))

    # int(23.0 / 0.5) = 46, plus the 128 that makes the value count.
    assert parser.status_request_to_byte(stat)[4] == 46 + 128


def test_status_request_block_still_carries_cool_hot_judge(parser):
    # Byte 8 has no set-bit of its own and is carried by every frame; dropping
    # it clears the unit's echo of it in DB5 bit 4 (see status_request_to_byte).
    assert parser.status_request_to_byte(_base_stat(CoolHotJudge=False))[8] & 8 == 8
    assert parser.status_request_to_byte(_base_stat(CoolHotJudge=True))[8] & 8 == 0


@pytest.mark.parametrize(
    "request_kwargs",
    [{"ServiceDataStatusRequest": (0x11,)}, {"HomeLeaveModeStatusRequest": True}],
)
def test_to_base64_sends_no_set_bits_for_a_status_request(parser, request_kwargs):
    stat = _base_stat(Operation=True, PresetTemp=22.0, **request_kwargs)
    block = b64decode(parser.to_base64(stat))[:18]
    assert block == parser.status_request_to_byte(stat)


def test_to_base64_still_writes_the_full_state_for_a_command(parser):
    stat = _base_stat(Operation=True, PresetTemp=22.0)
    block = b64decode(parser.to_base64(stat))[:18]
    assert block == parser.command_to_byte(stat)
    assert block[2] & 2  # the power set-bit really is in there


def test_to_base64_writes_the_state_alongside_a_home_leave_mode_set(parser):
    # Setting Home Leave values is a real write, not a status request: its
    # command block stays the full one.
    setting = HomeLeaveModeSetting(TempRule=10.0, TempSetting=10.0, AirFlow=0)
    stat = _base_stat(HomeLeaveModeForCooling=setting, HomeLeaveModeForHeating=setting)
    block = b64decode(parser.to_base64(stat))[:18]
    assert block == parser.command_to_byte(stat)


def test_command_to_byte_external_temperature_defaults_to_internal_sensor(parser):
    stat_byte = parser.command_to_byte(_base_stat())
    assert stat_byte[5] == 0xFF


def test_status_request_to_byte_preserves_external_temperature_override(parser):
    stat = _base_stat(
        Operation=True,
        OperationMode=1,
        ExternalTemperature=23.5,
        ServiceDataStatusRequest=True,
    )
    stat_byte = parser.status_request_to_byte(stat)
    assert stat_byte[5] == 0x99


def test_status_request_to_byte_leaves_the_override_out_when_off(parser):
    # Confirmed on hardware: a request carrying byte 5 ends a running
    # self-clean cycle, and self-clean runs from the off state. The override
    # lapses to the internal sensor there and is written again by the first
    # frame that goes out once the unit is back in a regulating mode.
    stat = _base_stat(
        Operation=False,
        OperationMode=1,
        ExternalTemperature=23.5,
        ServiceDataStatusRequest=True,
    )
    stat_byte = parser.status_request_to_byte(stat)
    assert stat_byte[5] == 0xFF


def test_command_to_byte_external_temperature_encodes_correctly(parser):
    # 0x99 is the byte both units under test report while their own sensor
    # reads 23.5 °C, and the byte the official app renders as 23.5 (#218).
    stat_byte = parser.command_to_byte(
        _base_stat(Operation=True, OperationMode=1, ExternalTemperature=23.5)
    )
    assert stat_byte[5] == 0x99


@pytest.mark.parametrize("temperature", [x / 4 for x in range(16 * 4, 31 * 4 + 1)])
def test_external_temperature_is_linear_over_the_living_range(temperature):
    # The manufacturer's table is (raw - 59) / 4 between 16 and 31 °C; the
    # SPI-bus projects' (raw - 61) / 4 would land every value 0.5 K warm.
    assert RacParser.encode_external_temperature(temperature) == round(temperature * 4) + 59


@pytest.mark.parametrize(
    "temperature", [EXTERNAL_TEMPERATURE_MIN, -3.1, 0.0, 9.65, 40.3, EXTERNAL_TEMPERATURE_MAX]
)
def test_external_temperature_round_trips_through_the_table(temperature):
    # Outside the linear range the table is a thermistor curve; whatever byte
    # goes out must decode back to the nearest entry, i.e. what the unit will
    # report and the app will show once the value is in use.
    raw = RacParser.encode_external_temperature(temperature)
    assert 0x10 <= raw <= 0xFE
    assert abs(indoorTempList[raw] - temperature) <= 0.16
    assert all(
        abs(indoorTempList[other] - temperature) >= abs(indoorTempList[raw] - temperature)
        for other in range(0x10, 0xFF)
    )


@pytest.mark.parametrize(
    "temperature", [EXTERNAL_TEMPERATURE_MIN - 0.01, EXTERNAL_TEMPERATURE_MAX + 0.01]
)
def test_external_temperature_outside_the_table_raises(temperature):
    with pytest.raises(ValueError):
        RacParser.encode_external_temperature(temperature)


def test_command_to_byte_external_temperature_skipped_when_off(parser):
    stat_byte = parser.command_to_byte(
        _base_stat(Operation=False, OperationMode=1, ExternalTemperature=23.5)
    )
    assert stat_byte[5] == 0xFF


def test_command_to_byte_external_temperature_skipped_in_fan_only(parser):
    stat_byte = parser.command_to_byte(
        _base_stat(Operation=True, OperationMode=3, ExternalTemperature=23.5)
    )
    assert stat_byte[5] == 0xFF


@pytest.mark.parametrize(
    "operation,operation_mode,status_request",
    [
        (False, 1, True),
        (True, 3, True),
        (False, 1, False),
        (True, 3, False),
    ],
)
def test_external_temperature_raw_in_frame_follows_the_frame(
    parser, operation, operation_mode, status_request
):
    # What this reports is recorded as the byte that went out and later
    # compared against the unit's echo, so reporting a value the builder left
    # at 0xFF would read back as an override the unit never received. Off and
    # fan_only drop it in both frame kinds - a status request is no exception.
    stat = _base_stat(
        Operation=operation,
        OperationMode=operation_mode,
        ExternalTemperature=23.5,
        ServiceDataStatusRequest=status_request,
    )
    build = parser.status_request_to_byte if status_request else parser.command_to_byte
    assert build(stat)[5] == 0xFF
    assert parser.external_temperature_raw_in_frame(stat) is None


@pytest.mark.parametrize("status_request", [True, False])
def test_external_temperature_raw_in_frame_reports_the_carried_byte(parser, status_request):
    stat = _base_stat(
        Operation=True,
        OperationMode=1,
        ExternalTemperature=23.5,
        ServiceDataStatusRequest=status_request,
    )
    build = parser.status_request_to_byte if status_request else parser.command_to_byte
    assert parser.external_temperature_raw_in_frame(stat) == build(stat)[5]


def test_command_to_byte_external_temperature_out_of_range_raises(parser):
    with pytest.raises(ValueError):
        parser.command_to_byte(
            _base_stat(Operation=True, OperationMode=1, ExternalTemperature=100.0)
        )


@pytest.mark.parametrize(
    ("frequency", "outdoor", "expected"),
    [
        (40.0, 3.0, True),
        (40.0, 7.5, True),
        (40.0, 8.0, False),
        (40.0, 20.0, False),
        (0.0, 3.0, False),
        (None, 3.0, False),
    ],
)
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_defrost_possible(frequency, outdoor, expected):
    ac = Aircon(CompressorFrequency=frequency, OutdoorTemp=outdoor)
    assert defrost_possible(ac) is expected


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_defrost_possible_without_a_reading():
    assert defrost_possible(None) is False


@pytest.mark.parametrize(
    ("operation", "mode", "cool_hot", "expected"),
    [
        (True, 2, False, True),
        (True, 0, True, True),
        (True, 0, False, False),
        (True, 1, True, False),
        (True, 3, True, False),
        (False, 2, False, False),
    ],
)
def test_hot_start_possible(operation, mode, cool_hot, expected):
    ac = Aircon(Operation=operation, OperationMode=mode, CoolHotJudge=cool_hot)
    assert hot_start_possible(ac) is expected


def test_hot_start_possible_without_a_reading():
    assert hot_start_possible(None) is False


def _coil(raw, *, on=True, mode=2, judge=False, hz=40.0):
    return Aircon(
        Operation=on,
        OperationMode=mode,
        CoolHotJudge=judge,
        IndoorCoilRaw=raw,
        CompressorFrequency=hz,
    )


@pytest.mark.parametrize(
    ("airco", "expected"),
    [
        (None, None),
        (_coil(None), None),
        (_coil(15, on=False), None),
        (_coil(15, mode=1), False),
        (_coil(15, mode=3), False),
        (_coil(15, mode=2), True),
        (_coil(15, mode=0, judge=True), True),
        (_coil(15, mode=0, judge=False), False),
        (_coil(29), True),
        (_coil(30), False),
        (_coil(189), False),
        (_coil(15, hz=0.0), True),
        (_coil(15, hz=None), True),
    ],
)
def test_defrost_detected(airco, expected):
    assert defrost_detected(airco) is expected


def _status(raw, coil=None, *, on=True, mode=2):
    ac = _coil(coil, on=on, mode=mode)
    ac.OperationStatusRaw = raw
    return ac


@pytest.mark.parametrize(
    ("airco", "bit", "coil", "detected"),
    [
        (_status(0x01, coil=150), True, False, True),
        (_status(0x03, coil=150), True, False, True),
        (_status(0x02, coil=15), False, True, False),
        (_status(0x02, coil=150), False, False, False),
        (_status(0x01, coil=15), True, True, True),
        (_status(0x01, coil=15, mode=1), False, False, False),
        (_status(0x01, coil=15, on=False), None, None, None),
        (_status(0x80, coil=15), False, True, False),
        (_status(0x81, coil=150), True, False, True),
        (_status(None, coil=15), None, True, True),
        (_status(None, coil=150), None, False, False),
        (_status(0x01, coil=None), True, None, True),
        (_status(0x02, coil=None), False, None, False),
        (_status(None, coil=None), None, None, None),
        (None, None, None, None),
    ],
)
def test_defrost_signals(airco, bit, coil, detected):
    assert defrost_status_bit(airco) is bit
    assert defrost_from_indoor_coil(airco) is coil
    assert defrost_detected(airco) is detected


@pytest.mark.parametrize(
    ("op2", "op3", "pulses", "position"),
    [
        (0x4E, 0x01, 334, 67),
        (0xD6, 0x01, 470, 94),
        (0x73, 0x00, 115, 23),
        (0xFF, 0x03, 1023, 100),
        (0x73, 0xFF, 115, 23),
    ],
)
def test_parse_temperatures_eev_pulses_are_two_bytes(parser, op2, op3, pulses, position):
    ac = Aircon()
    parser._parse_temperatures(ac, [0x13, 0x10, op2 - 256 if op2 > 127 else op2, op3])
    assert ac.EevPulses == pulses
    assert ac.EevPosition == position


def test_operation_status_raw_from_live_frames(parser):
    end = parser.translate_bytes(LIVE_CAPTURES["heat_defrost_end"][0])
    after = parser.translate_bytes(LIVE_CAPTURES["heat_after_defrost"][0])
    assert (end.OperationStatusRaw, end.CompressorRunning) == (0x01, False)
    assert (after.OperationStatusRaw, after.CompressorRunning) == (0x02, True)
    assert (end.EevPulses, end.EevPosition) == (334, 67)
    assert (after.EevPulses, after.EevPosition) == (115, 23)
    assert end.Defrosting is False
    assert defrost_status_bit(end) is True
    assert defrost_status_bit(after) is False
    assert defrost_detected(end) is True
    assert defrost_detected(after) is False


@pytest.mark.parametrize("db5", [0x00, 0x10, 0xA5])
def test_status_db5_raw_is_decoded_from_content_7(parser, db5):
    raw = bytearray(b64decode(LIVE_CAPTURES["heat_defrost_end"][0]))
    # content starts after the header: 4 bytes per entry in byte 18, plus 21.
    raw[raw[18] * 4 + 21 + 7] = db5

    ac = parser.translate_bytes(b64encode(bytes(raw)).decode())

    assert ac.StatusDb5Raw == db5
    assert ac.OperationStatusRaw == 0x01


def test_operation_status_raw_is_unsigned(parser):
    raw = bytearray(b64decode(LIVE_CAPTURES["heat_defrost_end"][0]))
    raw[raw[18] * 4 + 21 + 9] = 0x81

    ac = parser.translate_bytes(b64encode(bytes(raw)).decode())

    assert ac.OperationStatusRaw == 0x81
    assert defrost_status_bit(ac) is True


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(15, -9.5), (19, -5.0), (25, 0.4), (38, 9.5), (60, 20.7)],
)
def test_outdoor_coil_temp_converts_with_its_own_series_resistor(parser, raw, expected):
    ac = Aircon()
    parser._parse_temperatures(ac, [0x82 - 256, 0x20, raw, 0])
    assert ac.OutdoorCoilRaw == raw
    assert ac.OutdoorCoilTemp == pytest.approx(expected, abs=0.1)


def test_outdoor_coil_temp_of_a_zero_byte_is_none(parser):
    ac = Aircon()
    parser._parse_temperatures(ac, [0x82 - 256, 0x20, 0, 0])
    assert ac.OutdoorCoilRaw == 0
    assert ac.OutdoorCoilTemp is None


@pytest.mark.parametrize("raw", [367, 400])
def test_coil_temp_above_the_adc_gain_is_none(raw):
    assert RacParser._coil_temp(raw, 0x82, 1230.0) is None


def test_outdoor_coil_temp_is_requested_by_field():
    assert SERVICE_DATA_CODE_BY_FIELD["OutdoorCoilTemp"] == SERVICE_DATA_OUTDOOR_COIL_RAW


def test_defrost_possible_is_deprecated():
    with pytest.warns(DeprecationWarning, match="defrost_detected"):
        defrost_possible(Aircon(CompressorFrequency=40.0, OutdoorTemp=3.0))


@pytest.mark.parametrize(
    ("operation", "preset", "internal", "expected"),
    [
        (True, 21.0, 24.0, 3.0),
        (True, 20.5, 24.0, 3.0),
        (True, 22.0, 21.0, -1.0),
        (True, 24.0, 25.0, 1.0),
        (False, 21.0, 21.0, None),
        (True, 21.0, None, None),
    ],
)
def test_setpoint_compensation(operation, preset, internal, expected):
    ac = Aircon(Operation=operation, PresetTemp=preset, InternalSetpoint=internal)
    assert setpoint_compensation(ac) == expected


def test_setpoint_compensation_without_a_reading():
    assert setpoint_compensation(None) is None


def test_the_carried_fields_are_aircon_fields_with_a_code():
    from dataclasses import fields

    from pywfrac import SERVICE_DATA_DERIVED_FROM, SERVICE_DATA_FIELDS, Aircon

    names = {f.name for f in fields(Aircon)}
    assert set(SERVICE_DATA_FIELDS) <= names
    assert set(SERVICE_DATA_FIELDS) <= set(SERVICE_DATA_CODE_BY_FIELD)
    assert "Protection" not in SERVICE_DATA_FIELDS
    # The internal setpoint (0x05) only arrives in some requests; it is carried.
    assert {"InternalSetpoint", "InternalSetpointRaw"} <= set(SERVICE_DATA_FIELDS)
    assert SERVICE_DATA_DERIVED_FROM["InternalSetpoint"] == "InternalSetpointRaw"
    for converted, raw in SERVICE_DATA_DERIVED_FROM.items():
        assert converted in SERVICE_DATA_FIELDS
        assert raw in SERVICE_DATA_FIELDS
