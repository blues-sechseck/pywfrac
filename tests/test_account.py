"""Account management V2: the version rule, the request envelope per command,
the registration fallback and the MAC's redaction.
"""

import json

import pytest

from pywfrac import AccountManagementVersion, RacParser, account_management_version
from pywfrac.models.status import AirconStatus, FirmwareInfo
from pywfrac.repository import (
    Repository,
    WfRacAccountTableFullError,
    WfRacCommandError,
    WfRacMalformedResponseError,
)

from .live_captures import LIVE_CAPTURES
from .test_repository import _FakeResponse, _FakeSession, _recorded, _result, _set_answer, sleeps

__all__ = ["sleeps"]

V1 = AccountManagementVersion.V1
V2 = AccountManagementVersion.V2
_MAC = "AA:BB:CC:DD:EE:FF"
_STAT = LIVE_CAPTURES["on_cool"][0]


def _fw(mcu: str = "unknown", wireless: str = "unknown") -> FirmwareInfo:
    return FirmwareInfo(firm_type="x", mcu=mcu, wireless=wireless)


@pytest.mark.parametrize(
    ("mcu", "expected"),
    [
        ("139", V1),
        ("140", V2),
        ("199", V2),
        ("200", V1),
        ("219", V1),
        ("220", V2),
        ("299", V2),
        ("300", V1),
        ("", V1),
        ("unknown", V1),
        ("1.4.0", V1),
    ],
)
def test_mcu_firmware_ranges(mcu, expected):
    assert account_management_version(0, _fw(mcu=mcu)) is expected
    assert account_management_version(None, _fw(mcu=mcu)) is expected


@pytest.mark.parametrize(
    ("wireless", "expected"),
    [("39", V1), ("40", V2), ("41", V2), ("", V1), ("unknown", V1), ("abc", V1)],
)
def test_zt_models_are_judged_by_the_wireless_firmware(wireless, expected):
    assert account_management_version(3, _fw(mcu="150", wireless=wireless)) is expected


def test_the_mcu_does_not_decide_for_a_zt_model():
    assert account_management_version(3, _fw(mcu="150", wireless="10")) is V1


def test_the_wireless_firmware_does_not_decide_for_other_models():
    assert account_management_version(1, _fw(mcu="100", wireless="99")) is V1
    assert account_management_version(None, _fw(mcu="100", wireless="99")) is V1


@pytest.fixture
def v2_repository(sleeps):
    def _build(outcomes, version=V2, mac=_MAC):
        session = _FakeSession(outcomes)
        repo = Repository(session, "127.0.0.1", 51443, "operator-id", "device-id", method="http")
        repo.configure_account_management(version, mac)
        return repo, session, _recorded(session)

    return _build


def _body(contents=None):
    return _FakeResponse(200, json.dumps({"result": 0, "contents": contents or {}}))


async def test_defaults_are_v1_without_a_mac():
    repo = Repository(_FakeSession([]), "h", 1, "op", "dev")
    assert repo.account_management_version is V1
    assert repo.device_mac is None
    assert repo.account_management_fallback_used is False


async def test_set_air_con_stat_under_v2_uses_the_mac_and_opemode(v2_repository):
    repo, _, bodies = v2_repository([_set_answer()])
    await repo.send_airco_command("airco-id", "frame")

    body = bodies[0]
    assert body["apiVer"] == "2.0"
    assert body["operatorId"] == _MAC
    assert body["deviceId"] == "device-id"
    assert body["opemode"] == 0
    assert body["contents"] == {"airconId": "airco-id", "airconStat": "frame"}


async def test_the_typed_write_path_is_v2_too(v2_repository):
    repo, _, bodies = v2_repository([_set_answer()])
    base = RacParser().translate_bytes(_STAT)

    await repo.async_send_command("airco-id", base, {})

    assert bodies[0]["apiVer"] == "2.0"
    assert bodies[0]["operatorId"] == _MAC
    assert bodies[0]["opemode"] == 0


async def test_reads_stay_v1_under_v2(v2_repository):
    repo, _, bodies = v2_repository([_body(), _body()])
    await repo.get_aircon_stats("airco-id")
    await repo.get_info()

    for body in bodies:
        assert body["apiVer"] == "1.0"
        assert body["operatorId"] == "operator-id"
        assert "opemode" not in body


@pytest.mark.parametrize("command", ["update", "delete"])
async def test_account_requests_under_v2(v2_repository, command):
    repo, _, bodies = v2_repository([_body()])
    if command == "update":
        await repo.update_account_info("airco-id", "Europe/Berlin")
    else:
        await repo.del_account_info("airco-id")

    body = bodies[0]
    assert body["apiVer"] == "2.0"
    assert body["operatorId"] == _MAC
    assert body["contents"]["accountId"] == _MAC
    assert "opemode" not in body


async def test_everything_is_v1_under_v1(v2_repository):
    repo, _, bodies = v2_repository([_set_answer(), _body(), _body()], version=V1)
    await repo.send_airco_command("airco-id", "frame")
    await repo.update_account_info("airco-id", "Europe/Berlin")
    await repo.del_account_info("airco-id")

    for body in bodies:
        assert body["apiVer"] == "1.0"
        assert body["operatorId"] == "operator-id"
        assert "opemode" not in body
    assert bodies[1]["contents"]["accountId"] == "operator-id"
    assert bodies[2]["contents"]["accountId"] == "operator-id"


async def test_v2_without_a_mac_is_sent_as_v1_and_logged_once(v2_repository, caplog):
    caplog.set_level("DEBUG", logger="pywfrac.repository")
    repo, _, bodies = v2_repository([_set_answer(), _set_answer()], mac=None)
    await repo.send_airco_command("airco-id", "frame")
    await repo.send_airco_command("airco-id", "frame")

    for body in bodies:
        assert body["apiVer"] == "1.0"
        assert body["operatorId"] == "operator-id"
        assert "opemode" not in body
    assert sum("without a known MAC" in r.getMessage() for r in caplog.records) == 1


async def test_the_mac_comes_from_get_info_and_is_cached(v2_repository):
    repo, session, bodies = v2_repository([_body({"macAddress": _MAC})], mac=None)

    assert await repo.async_get_device_mac() == _MAC
    assert await repo.async_get_device_mac() == _MAC

    assert repo.device_mac == _MAC
    assert [body["command"] for body in bodies] == ["getDeviceInfo"]
    assert len(session.urls) == 1


async def test_a_unit_without_a_mac_is_asked_again(v2_repository):
    repo, _, bodies = v2_repository([_body({}), _body({})], mac=None)

    assert await repo.async_get_device_mac() is None
    assert await repo.async_get_device_mac() is None
    assert len(bodies) == 2


def _status(mcu, model_nr_raw=0, wireless="unknown"):
    aircon = RacParser().translate_bytes(_STAT)
    aircon.ModelNrRaw = model_nr_raw
    return AirconStatus(aircon=aircon, firmware=_fw(mcu=mcu, wireless=wireless))


def test_detection_uses_the_status_firmware_and_model():
    repo = Repository(_FakeSession([]), "h", 1, "op", "dev")

    assert repo.detect_account_management(_status("150")) is V2
    assert repo.account_management_version is V2
    assert repo.detect_account_management(_status("100")) is V1
    assert repo.detect_account_management(_status("1", 3, "40")) is V2


# --- registration fallback ------------------------------------------------


async def test_register_under_v2_sends_the_mac_as_account(v2_repository):
    repo, _, bodies = v2_repository([_result(0)])

    await repo.async_register("airco-id", "Europe/Berlin")

    assert bodies[0]["contents"]["accountId"] == _MAC
    assert repo.account_management_fallback_used is False
    assert repo.account_management_version is V2


@pytest.mark.parametrize("refusal", [_result(10), _result(20), _result(77), "garbage", "{}"])
async def test_v2_refused_falls_back_to_v1(v2_repository, refusal, caplog):
    caplog.set_level("DEBUG", logger="pywfrac.repository")
    if isinstance(refusal, str):
        refusal = _FakeResponse(200, refusal)
    repo, _, bodies = v2_repository([refusal, _result(0)])

    await repo.async_register("airco-id", "Europe/Berlin")

    assert [b["apiVer"] for b in bodies] == ["2.0", "1.0"]
    assert bodies[1]["operatorId"] == "operator-id"
    assert bodies[1]["contents"]["accountId"] == "operator-id"
    assert repo.account_management_version is V1
    assert repo.account_management_fallback_used is True
    assert not [r for r in caplog.records if r.levelname in ("INFO", "WARNING")]


@pytest.mark.parametrize("refusal", [_result(20), "garbage"])
async def test_v1_refused_falls_back_to_v2(v2_repository, refusal):
    if isinstance(refusal, str):
        refusal = _FakeResponse(200, refusal)
    repo, _, bodies = v2_repository([refusal, _result(0)], version=V1)

    await repo.async_register("airco-id", "Europe/Berlin")

    assert [b["apiVer"] for b in bodies] == ["1.0", "2.0"]
    assert bodies[1]["contents"]["accountId"] == _MAC
    assert repo.account_management_version is V2
    assert repo.account_management_fallback_used is True


@pytest.mark.parametrize("version", [V1, V2])
@pytest.mark.parametrize("code", [1, 11, 12, 429])
async def test_a_passing_refusal_does_not_switch_format(v2_repository, version, code):
    # The write lock looks the same in either format; switching on it would
    # move a unit onto the other format for good.
    repo, _, bodies = v2_repository([_result(code), _result(0)], version=version)

    with pytest.raises(WfRacCommandError, match=f"result {code} "):
        await repo.async_register("airco-id", "Europe/Berlin")

    assert len(bodies) == 1
    assert repo.account_management_version is version
    assert repo.account_management_fallback_used is False


async def test_a_settled_fallback_is_not_overridden_by_detection(v2_repository):
    repo, _, _ = v2_repository([_result(20), _result(0)])
    await repo.async_register("airco-id", "Europe/Berlin")

    assert repo.detect_account_management(_status("150")) is V1


async def test_both_formats_refused_raises_the_first_error(v2_repository):
    repo, _, bodies = v2_repository([_result(20), _result(10)])

    with pytest.raises(WfRacCommandError, match="result 20 "):
        await repo.async_register("airco-id", "Europe/Berlin")

    assert len(bodies) == 2
    assert repo.account_management_version is V2
    assert repo.account_management_fallback_used is False


async def test_malformed_in_both_formats_stays_malformed(v2_repository):
    repo, _, _ = v2_repository([_FakeResponse(200, "{}"), _FakeResponse(200, "{}")])

    with pytest.raises(WfRacMalformedResponseError):
        await repo.async_register("airco-id", "Europe/Berlin")


@pytest.mark.parametrize("version", [V1, V2])
async def test_a_full_account_table_is_not_retried(v2_repository, version):
    repo, _, bodies = v2_repository([_result(2), _result(0)], version=version)

    with pytest.raises(WfRacAccountTableFullError):
        await repo.async_register("airco-id", "Europe/Berlin")

    assert len(bodies) == 1
    assert repo.account_management_fallback_used is False


async def test_register_without_a_mac_has_nothing_to_fall_back_to(v2_repository):
    repo, _, bodies = v2_repository([_result(1), _result(0)], version=V1, mac=None)

    with pytest.raises(WfRacCommandError):
        await repo.async_register("airco-id", "Europe/Berlin")

    assert len(bodies) == 1


async def test_a_refused_write_does_not_switch_the_format(v2_repository, caplog):
    caplog.set_level("DEBUG", logger="pywfrac.repository")
    repo, _, bodies = v2_repository([_result(2)])

    with pytest.raises(WfRacCommandError):
        await repo.async_send_command("airco-id", RacParser().translate_bytes(_STAT), {})

    assert len(bodies) == 1
    assert repo.account_management_version is V2
    assert repo.account_management_fallback_used is False
    assert any("not registered" in r.getMessage() for r in caplog.records)
    assert not [r for r in caplog.records if r.levelname in ("INFO", "WARNING")]


async def test_unregister_follows_the_version(v2_repository):
    repo, _, bodies = v2_repository([_result(0)])

    assert await repo.async_unregister("airco-id") is True

    assert bodies[0]["apiVer"] == "2.0"
    assert bodies[0]["contents"]["accountId"] == _MAC


# --- redaction ------------------------------------------------------------


async def test_the_mac_is_not_logged(v2_repository, caplog):
    caplog.set_level("DEBUG", logger="pywfrac.repository.http")
    info = _body({"airconId": "14b5cd001aa3", "macAddress": _MAC})
    echoed = _FakeResponse(200, json.dumps({"result": 0, "accountId": _MAC, "contents": {}}))
    repo, _, _ = v2_repository([info, echoed], mac=None)

    await repo.async_get_device_mac()
    repo.configure_account_management(V2, _MAC)
    await repo._post("setAirconStat", {"airconId": "14b5cd001aa3", "airconStat": "x"})

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert _MAC not in logged
    assert "14b5cd001aa3" in logged
    assert "opemode" in logged
    assert "'opemode': 0" in logged
