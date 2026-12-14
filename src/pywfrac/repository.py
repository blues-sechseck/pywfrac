"""Local API for sending and receiving to and from WF-RAC module"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import ssl
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

import aiohttp
from aiohttp import ClientError, ClientSession

from .account import AccountManagementVersion, account_management_version
from .models.aircon import Aircon, AirconCommands, AirconStat
from .models.status import AirconStatus, FirmwareInfo
from .parser import RacParser

_LOGGER = logging.getLogger(__name__)
# log http requests/responses to separate logger, to allow easily turning on/off from
# configuration.yaml
_HTTP_LOG = _LOGGER.getChild("http")

# The operator and device ids are what the module checks a write against - a
# request carrying them is accepted. The unit's MAC address takes the operator
# id's place under V2 account management, so it is held to the same standard.
# Debug logs are routinely attached to public issue reports, so none of them
# appear in one. The airco id and the host stay: they say which unit a line is
# about, they are the only thing that makes a two-unit log readable, and
# neither lets anyone act on the unit.
_REDACTED = "**redacted**"
_REDACT_KEYS = frozenset({"operatorId", "accountId", "deviceId", "macAddress"})
# The MAC is not known until getDeviceInfo has answered, and that answer is
# logged as text before anything can be learned from it.
_MAC_FIELD = re.compile(r'("macAddress"\s*:\s*)"[^"]*"')

# Commands that are made under the unit's MAC when it speaks V2. Reads stay on
# the V1 envelope, as the official app sends them.
_V2_COMMANDS = frozenset({"setAirconStat", "updateAccountInfo", "deleteAccountInfo"})
_API_VERSION_V1 = "1.0"
_API_VERSION_V2 = "2.0"
# Registration refusals that can mean "wrong format": 20 is what the official
# app reads as "update required", 10 an internal error. 1/11/12 are the write
# lock or the indoor unit declining - passing conditions that must not move a
# unit onto the other format for good.
_FORMAT_REFUSALS = frozenset({10, 20})


def _redact_mapping(value: Any) -> Any:
    """Copy a request or response with the credential fields removed."""
    if isinstance(value, dict):
        return {
            key: _REDACTED if key in _REDACT_KEYS else _redact_mapping(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_mapping(item) for item in value]
    return value


def _printable(raw: bytes) -> str:
    """Render whatever the module sent, whether or not it is text.

    Escaped rather than replaced: a module that garbles its answer garbles a
    few bytes of an otherwise readable body, and which byte went wrong where
    is the whole diagnosis. Carries no redaction of its own - callers pass the
    result through _redact_text().
    """
    return raw.decode("utf-8", errors="backslashreplace")


# ensure that we don't overwhelm the aircon unit by waiting at least
# this long between successive requests
MIN_TIME_BETWEEN_REQUESTS = timedelta(seconds=1)

# Ceiling for a single request. An idle unit answers in about 1.5s, but the
# module serves one connection at a time, and a client that opens one and
# sends nothing stalls every request behind it for about 18s. A request has to
# survive that wait, so this cannot be tightened much - but it must leave room
# for a second attempt inside the same coordinator poll, because discovery
# tries one protocol and then the other. Device.POLL_TIMEOUT is derived from
# it; see the note there for what happens when the two are equal.
REQUEST_TIMEOUT = timedelta(seconds=25)

_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT.total_seconds())

# The `result` field every response carries. Anything not listed is reported by
# number alone.
#
# The wording the official app uses for these comes from updateAccountInfo,
# where the codes really are about the account. On setAirconStat they are not,
# and taking the app's labels at face value sent us chasing the wrong cause for
# a while: there, 1/11/12 all mean "the unit declined to apply this", either
# because another client holds the 60s write lock or because the indoor unit's
# MCU answered with an error nibble - the two are indistinguishable from
# outside. Only 2 is still about the account, and it doubles as the module's
# catch-all for a request its handler rejected for any other reason.
RESULT_CODES: dict[int, str] = {
    0: "ok",
    1: "refused - another client holds the write lock, or the indoor unit declined",
    2: "refused - operator id not registered with the unit, or the request was rejected",
    10: "internal error in the air conditioner",
    11: "refused - another client holds the write lock, or the indoor unit declined",
    12: "refused - another client holds the write lock, or the indoor unit declined",
    20: "firmware update required",
    99: "the unit did not confirm the command within 30s",
    429: "too many requests",
}

# getAirconStat touches neither the write lock nor the account table, so the
# generic wording above sends a reader hunting for a lock that was never
# involved. Its result 1 means only that the module had no fresh data from the
# indoor unit - established in the module firmware.
READ_RESULT_CODES: dict[int, str] = {
    1: "the module had no fresh data from the indoor unit",
}


def describe_result(command: str, code: int) -> str:
    """What a `result` code means for the command that returned it."""
    if command == "getAirconStat" and code in READ_RESULT_CODES:
        return READ_RESULT_CODES[code]
    return RESULT_CODES.get(code, "meaning unknown")


# setAirconStat codes that mean "declined, try again shortly" rather than
# "your account is not known here". See RESULT_CODES above and
# WfRacWriteRefusedError.
WRITE_REFUSED_CODES = frozenset({1, 11, 12})


# Fallback wait for a refused command, used where the remaining lock time
# cannot be established. One retry, not a loop.
WRITE_LOCK_RETRY_DELAY = timedelta(seconds=10)

# The lock runs 60 seconds, so a longer deadline came from a client whose clock
# is off.
WRITE_LOCK_MAX_WAIT = timedelta(seconds=61)


@dataclass(frozen=True, slots=True)
class WriteAnswer:
    """What an accepted setAirconStat said about its write lock."""

    expires: int | None  # when the unit says the lock ends, epoch seconds
    timestamp: int | None  # the unit's own time stamp of the answer, if it sent one
    sent_timestamp: int | None  # the `timestamp` this side stamped on the request


def _whole_seconds(value: object) -> int | None:
    """An integer second count, or None for anything else (bool included)."""
    return value if type(value) is int else None


def _result_code(response: dict[str, Any]) -> int | None:
    """The `result` of an answer, or None where it is absent or unreadable."""
    try:
        return int(response["result"])
    except (KeyError, TypeError, ValueError):
        return None


def _create_permissive_ssl_context() -> ssl.SSLContext:
    """Build a permissive SSL context for units without a known certificate.

    Some WF-RAC modules' embedded HTTPS stacks only support legacy TLS
    versions/cipher suites that Python's security-hardened defaults reject
    outright - observed as `SSLV3_ALERT_HANDSHAKE_FAILURE` at the TLS
    handshake step itself, before certificate validation is even reached (so
    plain `ssl=False`, which only disables verification, doesn't help).
    Lowering OpenSSL's security level and allowing older TLS versions
    accommodates that legacy stack; this is only used for units without a
    trusted cert on file, so verification is off anyway.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1
    context.set_ciphers("DEFAULT:@SECLEVEL=1")
    return context


class WfRacError(Exception):
    """Raised when the aircon API returns an error"""


class WfRacCommandError(WfRacError):
    """Raised when the unit answered but refused the command itself.

    Distinct from a transport failure: the module is reachable and the
    protocol in use is the right one, it just declined this request (e.g.
    HTTP 501 for an optional command). Callers use that difference to decide
    whether the connection state is worth invalidating.
    """


class WfRacRegistrationError(WfRacCommandError):
    """Raised when setAirconStat answers result 2.

    The account table has four slots and the module never evicts from it, so
    an operator id that was accepted once stays accepted; this is mostly seen
    when a slot was never taken, or when the module rejected the request for
    an unrelated reason (result 2 is also its catch-all - see RESULT_CODES).
    Re-registering is cheap and fixes the first case, so callers do that once
    before giving up.
    """


class _WfRacFormatRefusedError(WfRacCommandError):
    """A registration refusal that may be about the request's format."""


class WfRacAccountTableFullError(WfRacCommandError):
    """Raised when registering answers result 2.

    On updateAccountInfo result 2 means the module's four account slots are
    taken. Nothing frees one except the manufacturer's app, so retrying is
    pointless.
    """


class WfRacWriteRefusedError(WfRacCommandError):
    """Raised when setAirconStat answers result 1, 11 or 12.

    The unit accepted the request and declined to carry it out. The usual
    cause is the module's 60-second write lock: every successful
    setAirconStat grants the sending deviceId exclusive write access for 60s
    and refuses everyone else until it lapses, which is what happens when a
    command is sent moments after someone used the Smart M-Air app (#294).
    Re-registering cannot help here - the registration is fine, the lock just
    belongs to someone else - so callers wait and retry instead.
    """


class WfRacConnectionError(WfRacError):
    """Raised when the unit could not be reached at all.

    The counterpart to WfRacCommandError: nothing answered, so neither the
    request nor the account it was sent under can be judged from it. These
    modules restart their WiFi periodically on their own, so single
    occurrences are expected rather than a fault.
    """


class WfRacMalformedResponseError(WfRacConnectionError):
    """Raised when the unit answered with something that is not a response.

    These modules do garble their own answers. Overrunning the request
    trailer makes one serialise binary instead of JSON, and a body that was
    valid for its first hundred-odd bytes and then carried a byte no text
    decoder accepts has been seen in the field (#373).

    Classed as a connection failure because that is what it costs the caller:
    the request never got a verdict, so nothing can be concluded about the
    command or the account, and the answer is to ask again. It stays
    distinguishable, though - the unit did answer over this protocol, so
    unlike a real transport outage this is no reason to rediscover which
    protocol to speak.
    """


class Repository:
    """Simple Api class to send and get Aircon information"""

    api_version = _API_VERSION_V1

    def __init__(  # pylint: disable=too-many-arguments
        self,
        session: ClientSession,
        hostname: str,
        port: int,
        operator_id: str,
        device_id: str,
        method: str | None = None,
        cert_path: str | None = None,
        time_zone: str | None = None,
    ) -> None:
        self._hostname = hostname
        self._port = port
        self._operator_id = operator_id
        self._device_id = device_id
        self._session = session
        # Optional path to a certificate file for the unit's HTTPS stack, see
        # _get_ssl_context(). Left None to always fall back to the permissive
        # context - callers that want the secure path pass a path here (the
        # integration uses hass.config.path("ac_cert.pem")).
        self._cert_path = cert_path
        self._next_request_after = datetime.now()
        # Last refusal reported per command, see _report_result_code().
        self._refused_commands: dict[str, int] = {}
        self._last_stamp: int | None = None
        self._last_write_answer: WriteAnswer | None = None
        # Every non-zero result ever seen, per command. The log stays quiet
        # about refusals the caller recovers from; these counts are what a
        # diagnostics download carries instead.
        self._result_codes: dict[str, dict[str, int]] = {}
        # Previously-discovered communication method (http/https), if the caller
        # persisted one from a prior run - skips rediscovery below. Keep it as
        # the preferred method as well: if a transport outage invalidates the
        # active method, rediscovery must try the last successful one first.
        self._method: str | None = method if method in ("http", "https") else None
        self._preferred_method = self._method
        self._ssl_context: ssl.SSLContext | None = None
        # Serializes _post() calls so the min-time-between-requests throttle and
        # the method-discovery/reset logic below can't interleave across
        # concurrent callers (a plain timestamp check allowed a race where two
        # requests both see the wait as satisfied and fire back-to-back).
        self._request_lock = asyncio.Lock()
        self._parser = RacParser()
        # Needed to register again on its own (see async_send_command).
        self._time_zone = time_zone
        # V2 account management: set by the caller from the unit's firmware, see
        # detect_account_management(). V1 until told otherwise.
        self._account_version = AccountManagementVersion.V1
        self._device_mac: str | None = None
        self._fallback_used = False
        self._missing_mac_logged = False

    @property
    def method(self) -> str | None:
        """Return the discovered/persisted communication method (http/https), if known."""
        return self._method

    async def _get_ssl_context(self) -> ssl.SSLContext:
        """Create (once) and cache the SSL context for HTTPS communication.

        A certificate file can be captured with:
        openssl s_client -connect <<AC_IP_ADDRESS>>:51443 -showcerts </dev/null 2>/dev/null \
            | openssl x509 -outform PEM > ac_cert.pem
        and its path passed in as `cert_path` on construction.
        """
        if self._ssl_context is None:
            cert_exists = self._cert_path is not None and await asyncio.to_thread(
                os.path.isfile, self._cert_path
            )

            if cert_exists:
                _LOGGER.debug("Certificate file found, creating secure SSL context")
                partial_func = functools.partial(ssl.create_default_context, cafile=self._cert_path)
                ssl_context = await asyncio.to_thread(partial_func)
                ssl_context.check_hostname = False
            else:
                _LOGGER.debug(
                    "Certificate file not found, falling back to a permissive SSL "
                    "context (older WF-RAC modules' embedded HTTPS stacks often "
                    "only support legacy TLS versions/ciphers)"
                )
                ssl_context = await asyncio.to_thread(_create_permissive_ssl_context)
            self._ssl_context = ssl_context
        return self._ssl_context

    def _redact_text(self, body: str) -> str:
        """Same fields as _redact_mapping, for a body not parsed yet.

        The response echoes the ids it was sent, so the values are known and
        can be replaced literally - which also covers whatever key a firmware
        branch happens to put them under.
        """
        for secret in (self._operator_id, self._device_id, self._device_mac):
            if secret:
                body = body.replace(secret, _REDACTED)
        return _MAC_FIELD.sub(rf'\1"{_REDACTED}"', body)

    def _parse_body(self, command: str, raw: bytes) -> dict[str, Any]:
        """Turn one response body into JSON, or say what was wrong with it.

        The message carries the body itself: a garbled answer is only ever
        diagnosed from the bytes, and this exception is where they would
        otherwise be lost. Redacted like any other logged body - the answer
        echoes the ids it was sent.
        """
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as ex:
            raise WfRacMalformedResponseError(
                f"Aircon answered {command!r} with a body that is not UTF-8 "
                f"({ex}): {self._redact_text(_printable(raw))}"
            ) from ex
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as ex:
            raise WfRacMalformedResponseError(
                f"Aircon answered {command!r} with a body that is not JSON "
                f"({ex}): {self._redact_text(text)}"
            ) from ex
        # Valid JSON of another shape (null, a list, a bare string) would
        # otherwise surface as an AttributeError from the first .get().
        if not isinstance(parsed, dict):
            raise WfRacMalformedResponseError(
                f"Aircon answered {command!r} with JSON that is not an object: "
                f"{self._redact_text(text)}"
            )
        return cast(dict[str, Any], parsed)

    async def _post(
        self,
        command: str,
        contents: dict[str, Any] | None = None,
        *,
        timestamp_offset: int = 0,
        account_version: AccountManagementVersion | None = None,
    ) -> dict[str, Any]:
        async def _execute_request(protocol: str) -> dict[str, Any]:
            """Executes a single POST request and returns the JSON response."""
            url = f"{protocol}://{self._hostname}:{self._port}/beaver/command/{command}"
            request_kwargs: dict[str, Any] = {
                "json": data,
                "timeout": _REQUEST_TIMEOUT,
            }
            if protocol == "https":
                request_kwargs["ssl"] = await self._get_ssl_context()

            _HTTP_LOG.debug("POST %s -> %r", url, _redact_mapping(data))
            try:
                async with self._session.post(url, **request_kwargs) as resp:
                    # Read the raw bytes ourselves (instead of resp.json() or
                    # resp.text()) so we can log them - and parse them -
                    # regardless of the declared Content-Type or HTTP status.
                    # Some modules send a valid JSON body with an incorrect
                    # Content-Type (e.g. text/plain), and error responses may
                    # carry a useful JSON body too. Bytes rather than text
                    # because a module that answers with something that is not
                    # UTF-8 is precisely the case worth logging, and decoding
                    # first would raise before the line below could record it.
                    raw = await resp.read()
                    body = self._redact_text(_printable(raw))
                    _HTTP_LOG.debug(
                        "<- %s status=%s content_type=%r body=%r",
                        url,
                        resp.status,
                        resp.content_type,
                        body,
                    )
                    if resp.status >= 400:
                        raise WfRacCommandError(
                            f"Aircon returned HTTP {resp.status} for {command!r}: {body}"
                        )
                    return self._parse_body(command, raw)
            except (TimeoutError, ClientError) as ex:
                # ClientError, not ClientConnectionError: a body that breaks
                # off mid-transfer arrives as ClientPayloadError, which is a
                # sibling of the connection errors rather than one of them.
                # Both mean the same thing to a caller - no answer to act on.
                raise WfRacConnectionError(f"Aircon returned error: {ex}") from ex

        v2 = (
            command in _V2_COMMANDS
            and self._resolve_version(
                account_version if account_version is not None else self._account_version
            )
            is AccountManagementVersion.V2
        )
        data: dict[str, Any] = {
            "apiVer": _API_VERSION_V2 if v2 else self.api_version,
            "command": command,
            "deviceId": self._device_id,  # is unique device ID (on android it is called android_id)
            # A generated UUID; under V2 every client of the unit shares its MAC.
            "operatorId": self._device_mac if v2 else self._operator_id,
            # The module has no RTC: it reads its clock from this field, and the
            # write lock a setAirconStat takes runs until timestamp + 60. A
            # negative offset backdates it to give up part of that lock (see
            # send_airco_command / Device.SERVICE_DATA_STAMP_BACKDATE); 0 for
            # every other request.
            "timestamp": round(time.time()) + timestamp_offset,
        }
        self._last_stamp = data["timestamp"]
        if v2 and command == "setAirconStat":
            data["opemode"] = 0
        if contents is not None:
            data["contents"] = contents

        # ensure only one request is talking to the device at a time
        async with self._request_lock:
            wait_for = (self._next_request_after - datetime.now()).total_seconds()
            if wait_for > 0:
                _LOGGER.debug("Waiting for %rs until we can send a request", wait_for)
                await asyncio.sleep(wait_for)

            try:
                stored = self._method is not None
                first = self._method or self._preferred_method
                methods: tuple[str, ...] = (first,) if first else ()
                # A write over a method that has worked stays on it. Its
                # timeout or reset does not say the protocol changed - the
                # module may even have applied it - and the other protocol
                # cannot answer anyway; a changed protocol is found by the
                # next read.
                if not (stored and command in _V2_COMMANDS):
                    methods += tuple(
                        method for method in ("http", "https") if method not in methods
                    )
                if not stored:
                    _LOGGER.debug("No stored method; attempting discovery...")

                # Any API error moves on to the other protocol, command errors
                # included: a unit can answer the wrong protocol with a status
                # code rather than dropping the connection. The exception is a
                # stored method that got an answer - it proved itself, so a
                # refusal or a garbled body is the unit's problem, and trying
                # the other protocol would only cost an extra round trip.
                first_error: WfRacError | None = None
                for index, method in enumerate(methods):
                    try:
                        json_response = await _execute_request(method)
                    except WfRacError as ex:
                        answered = isinstance(ex, (WfRacCommandError, WfRacMalformedResponseError))
                        if stored and index == 0 and answered:
                            raise
                        first_error = first_error or ex
                        if index == len(methods) - 1:
                            if stored and len(methods) == 1:
                                # A write that stayed on its method: the
                                # method is still the one to use.
                                raise
                            if stored:
                                # Keep the failed method as the first one to
                                # try, so an unchanged unit recovers without an
                                # HTTP-first detour; the first error is the one
                                # about the method we expected to work.
                                self._preferred_method = methods[0]
                                self._method = None
                                raise first_error
                            raise
                        # The cause's type names what broke: a timeout's own
                        # message is empty, and a dropped connection reads the
                        # same as a refused one without it.
                        _LOGGER.debug(
                            "%s failed (%s: %s), trying %s",
                            method.upper(),
                            type(ex.__cause__ or ex).__name__,
                            ex,
                            methods[index + 1].upper(),
                        )
                        # The other protocol is a second connection, rationed
                        # like any other.
                        await asyncio.sleep(MIN_TIME_BETWEEN_REQUESTS.total_seconds())
                        continue

                    if method != self._method:
                        _LOGGER.info("Discovered working communication method: %s", method.upper())
                    self._method = method
                    self._preferred_method = method
                    break
            finally:
                # Set on every exit, a failed request included: what the
                # module rations is connections, not answers, and firing the
                # next request early because this one broke is how a single
                # failure turns into a run of them (see the rate limiting
                # section of the module reference).
                self._next_request_after = datetime.now() + MIN_TIME_BETWEEN_REQUESTS

        _HTTP_LOG.debug(
            "Got response from %r: %r",
            self._hostname,
            _redact_mapping(json_response),
        )
        self._report_result_code(command, json_response)
        return json_response

    def _report_result_code(self, command: str, response: dict[str, Any]) -> None:
        """Record that the unit answered HTTP 200 and still refused the command.

        Nothing here changes what the caller does with the response. Which
        firmware reports which code on success over the local API is not
        established, and a command wrongly treated as failed would be worse
        than the silent failure this records.

        Debug, not warning: this layer sees only "the unit said no" and cannot
        know whether that mattered. Most refusals here are a transient account
        lease lapsing, which the caller's retry clears within seconds and the
        user can do nothing about - a warning for those is noise in an
        otherwise healthy setup. Escalation belongs to the caller, which knows
        whether the request eventually got through (see
        DeviceCoordinator.set_airco and _async_request_service_data).

        The counts survive in `result_codes` for the diagnostics download, so
        going quiet does not mean losing the evidence.

        One line per command entering a failing state: a unit that answers the
        same refusal every minute would otherwise repeat itself endlessly even
        at debug level.
        """
        raw = response.get("result")
        if raw is None:
            return
        try:
            code = int(raw)
        except (TypeError, ValueError):
            return
        if code == 0:
            self._refused_commands.pop(command, None)
            return
        counts = self._result_codes.setdefault(command, {})
        counts[str(code)] = counts.get(str(code), 0) + 1
        if self._refused_commands.get(command) == code:
            return
        self._refused_commands[command] = code
        _LOGGER.debug(
            "Aircon answered %r with result %s (%s) - the request was accepted but not carried out",
            command,
            code,
            describe_result(command, code),
        )

    @property
    def result_codes(self) -> dict[str, dict[str, int]]:
        """How often each non-zero `result` code came back, per command."""
        return {command: dict(codes) for command, codes in self._result_codes.items()}

    @property
    def account_management_version(self) -> AccountManagementVersion:
        """The account management writes and registrations are made under."""
        return self._account_version

    @property
    def device_mac(self) -> str | None:
        """The unit's MAC as getDeviceInfo reported it, once known."""
        return self._device_mac

    @property
    def account_management_fallback_used(self) -> bool:
        """True once a registration only went through in the other format.

        The version then stays on the one that worked, whatever the firmware
        strings say.
        """
        return self._fallback_used

    def configure_account_management(
        self, version: AccountManagementVersion, mac: str | None = None
    ) -> None:
        """Set the account management by hand; a `mac` of None keeps the known one.

        Forgets an earlier fallback, so the caller's choice stands.
        """
        self._account_version = version
        if mac:
            self._device_mac = mac
        self._fallback_used = False
        self._missing_mac_logged = False

    def detect_account_management(self, status: AirconStatus) -> AccountManagementVersion:
        """Derive the version from a status answer's firmware and model number.

        Does nothing once a fallback has settled the question: the unit has
        shown which format it takes, which outranks what its firmware implies.
        """
        if not self._fallback_used:
            self._account_version = account_management_version(
                status.aircon.ModelNrRaw, status.firmware
            )
        return self._account_version

    async def async_get_device_mac(self) -> str | None:
        """The unit's MAC from getDeviceInfo, fetched once and kept.

        None where the unit reports none. Transport and command errors
        propagate.
        """
        if self._device_mac is None:
            mac = (await self.get_info()).get("macAddress")
            if isinstance(mac, str) and mac:
                self._device_mac = mac
        return self._device_mac

    def _resolve_version(self, version: AccountManagementVersion) -> AccountManagementVersion:
        """The format that can really be sent: V2 needs the MAC to put in it."""
        if version is AccountManagementVersion.V2 and not self._device_mac:
            if not self._missing_mac_logged:
                self._missing_mac_logged = True
                _LOGGER.debug("V2 account management without a known MAC, sending as V1")
            return AccountManagementVersion.V1
        return version

    def _account_id(self, version: AccountManagementVersion) -> str:
        if self._resolve_version(version) is AccountManagementVersion.V2 and self._device_mac:
            return self._device_mac
        return self._operator_id

    async def get_info(self) -> dict[str, Any]:
        """Simple command to get aircon details"""
        response = await self._post("getDeviceInfo")
        return cast(dict[str, Any], response["contents"])

    async def get_airco_id(self) -> str:
        """Simple command to get aircon ID"""
        info = await self.get_info()
        return cast(str, info["airconId"])

    async def update_account_info(
        self,
        airco_id: str,
        time_zone: str,
        *,
        version: AccountManagementVersion | None = None,
    ) -> dict[str, Any]:
        """Update the account info on the airco (sets to operator id of the device).

        Under V2 the account is the unit's MAC. `version` overrides the
        configured one for this request.
        """
        version = version if version is not None else self._account_version
        contents = {
            "accountId": self._account_id(version),
            "airconId": airco_id,
            "remote": 0,
            "timezone": time_zone,
        }
        return await self._post("updateAccountInfo", contents, account_version=version)

    async def del_account_info(self, airco_id: str) -> dict[str, Any]:
        """delete the account info on the airco"""
        contents = {"accountId": self._account_id(self._account_version), "airconId": airco_id}
        return await self._post("deleteAccountInfo", contents)

    async def async_register(self, airco_id: str, time_zone: str) -> None:
        """Register this client with the unit, in the configured account format.

        Raises WfRacAccountTableFullError for result 2 and WfRacCommandError
        for any other refusal the library knows. A code it does not know is
        logged and let through, since refusing it would leave a unit that
        answers it unusable. An answer without a readable result is
        WfRacMalformedResponseError, and transport failures propagate.

        A refusal that may be about the format (result 10 or 20, a code the
        library does not know, an unreadable answer) is tried once more in the
        other format, where there is one to try (V2 needs the MAC); the write
        lock (1/11/12) and a full table (2) are not. If that is accepted the
        repository stays on it - firmware strings do not always say which
        account management a unit really has - and
        `account_management_fallback_used` says so.
        """
        self._time_zone = time_zone
        first = self._resolve_version(self._account_version)
        other = (
            AccountManagementVersion.V1
            if first is AccountManagementVersion.V2
            else self._resolve_version(AccountManagementVersion.V2)
        )
        if other is first:
            await self._register_once(airco_id, time_zone, first)
            return
        try:
            code = await self._register_once(airco_id, time_zone, first, tolerate_unknown=False)
        except (_WfRacFormatRefusedError, WfRacMalformedResponseError) as first_error:
            _LOGGER.debug(
                "Registration as %s was refused (%s), trying %s",
                first.name,
                first_error,
                other.name,
            )
            try:
                await self._register_once(airco_id, time_zone, other, tolerate_unknown=False)
            except (WfRacCommandError, WfRacMalformedResponseError):
                raise first_error from None
            self._settle_on(other)
            return
        if code != 0:
            # An unknown code: the other format gets a chance, and if it does
            # not take either, the original answer stands as it always did.
            try:
                await self._register_once(airco_id, time_zone, other, tolerate_unknown=False)
            except (WfRacCommandError, WfRacMalformedResponseError):
                self._warn_unknown_code(airco_id, code)
            else:
                self._settle_on(other)

    def _settle_on(self, version: AccountManagementVersion) -> None:
        _LOGGER.debug("Registration only worked as %s, staying on it", version.name)
        self._account_version = version
        self._fallback_used = True

    def _warn_unknown_code(self, airco_id: str, code: int) -> None:
        # The firmware we can read maps its handler's return value onto
        # 0/1/2/11/12 only, so this is a branch nobody has reported; the
        # log line is the evidence.
        _LOGGER.warning(
            "Airco [%s] answered the registration with result %s, which is not "
            "a code this library knows. Continuing. Please report this together "
            "with the module's firmware version",
            airco_id,
            code,
        )

    async def _register_once(
        self,
        airco_id: str,
        time_zone: str,
        version: AccountManagementVersion,
        *,
        tolerate_unknown: bool = True,
    ) -> int:
        """One registration request; returns the result code that was accepted.

        An unknown non-zero code is returned rather than raised, and warned
        about when `tolerate_unknown` is set.
        """
        result = await self.update_account_info(airco_id, time_zone, version=version)
        code = _result_code(result)
        if code is None:
            raise WfRacMalformedResponseError(
                "Aircon answered the registration without a readable result code"
            )
        if code == 2:
            raise WfRacAccountTableFullError(f"Aircon refused the registration: {RESULT_CODES[2]}")
        if code in RESULT_CODES and code != 0:
            error = _WfRacFormatRefusedError if code in _FORMAT_REFUSALS else WfRacCommandError
            raise error(
                f"Aircon refused the registration with result {code} ({RESULT_CODES[code]})"
            )
        if code != 0 and tolerate_unknown:
            self._warn_unknown_code(airco_id, code)
        return code

    async def async_unregister(self, airco_id: str) -> bool:
        """Release this operator id's account slot; True only on result 0.

        Refusals, the rate limit and unreadable answers all leave the slot
        where it was and return False. Transport failures propagate.
        """
        result = await self.del_account_info(airco_id)
        return _result_code(result) == 0

    async def get_aircon_stats(
        self, airco_id: str | None = None, raw: bool = False
    ) -> dict[str, Any]:
        """Get the Aricon Stats from the Airco

        Sends the airconId in the request body. The official Smart M-Air app and
        every other reverse-engineered client (homebridge-mhi-wfrac,
        mqtt2mhi-wf-rac, ioBroker.woso_mitsu_aircon_rac) include it here; the
        value itself is ignored by the module but its presence is required by
        some firmware revisions, which otherwise reject getAirconStat with
        HTTP 400 / result:2. Older firmware tolerated the field being absent,
        which is why omitting it worked until now. Kept optional so callers
        without an airconId (none in this integration) still work.
        """
        contents = {"airconId": airco_id} if airco_id is not None else None
        result = await self._post("getAirconStat", contents)
        return result if raw else cast(dict[str, Any], result["contents"])

    async def async_get_status(self, airco_id: str) -> AirconStatus:
        """Read and decode the unit's state, firmware strings and lock deadline.

        Raises only WfRacError subclasses:
        - WfRacConnectionError: nothing usable arrived (transport failure).
        - WfRacCommandError: HTTP error status, or any non-zero result
          without state (result 1: no fresh data from the bridge MCU).

        Reads are not account-checked by the module, so an unregistered
        client can still read and a poll never means "evicted" - registration
        problems surface only on setAirconStat.
        - WfRacMalformedResponseError: the answer is not an object, or its
          airconStat is missing or cannot be decoded. A subclass of
          WfRacConnectionError.
        """
        response = await self._post("getAirconStat", {"airconId": airco_id})
        contents = response.get("contents")
        stat = contents.get("airconStat") if isinstance(contents, dict) else None
        if not isinstance(contents, dict) or not isinstance(stat, str):
            code = _result_code(response)
            if code:
                raise WfRacCommandError(
                    f"Aircon answered getAirconStat with result {code} "
                    f"({describe_result('getAirconStat', code)}) and no state"
                )
            raise WfRacMalformedResponseError(
                "Aircon answered getAirconStat without a usable airconStat"
            )
        try:
            aircon = self._parser.translate_bytes(stat)
        except ValueError as ex:
            raise WfRacMalformedResponseError(
                f"Aircon answered getAirconStat with an undecodable airconStat: {ex}"
            ) from ex
        expires = contents.get("expires")
        return AirconStatus(
            aircon=aircon,
            firmware=FirmwareInfo.from_contents(contents),
            expires=expires if type(expires) is int else None,
        )

    async def async_send_command(
        self, airco_id: str, base: Aircon, params: Mapping[AirconCommands, Any]
    ) -> Aircon:
        """Apply `params` on top of `base` and return the state the unit reports.

        Every frame is a full state block, so `base` must be the latest state
        the caller has. Raises only WfRacError subclasses, except ValueError
        for a value that has no encoding.

        - WfRacWriteRefusedError: another client holds the 60 s write lock.
          The status answer carries that client's state and the deadline, so
          this waits for the lapse, re-encodes from the fresh state and tries
          once more.
        - WfRacRegistrationError: registers (needs the time zone from the
          constructor or an earlier async_register) and tries once more with
          the same frame.
        - Any other non-zero result the library knows is WfRacCommandError.
        """
        frame = self._encode_command(base, params)
        try:
            return await self._async_set_state(airco_id, frame)
        except WfRacWriteRefusedError:
            fresh = base
            delay = WRITE_LOCK_RETRY_DELAY.total_seconds()
            try:
                status = await self.async_get_status(airco_id)
            except WfRacError:
                pass
            else:
                fresh = status.aircon
                if status.expires is not None:
                    # Whole seconds, refused while `expires` still equals the
                    # current one, so land past the lapse. Epoch: a naive
                    # datetime is out when DST ends.
                    remaining = status.expires - time.time() + 1
                    delay = max(0.0, min(remaining, WRITE_LOCK_MAX_WAIT.total_seconds()))
            await asyncio.sleep(delay)
            # A frame built before the refusal would revert what the other
            # client wrote.
            return await self._async_set_state(airco_id, self._encode_command(fresh, params))
        except WfRacRegistrationError:
            # Result 2 can also be a transient MCU exchange failure; the single
            # retry covers that as well.
            if self._time_zone is None:
                raise
            await self.async_register(airco_id, self._time_zone)
            return await self._async_set_state(airco_id, frame)

    def _log_write_not_registered(self) -> None:
        # No switching of formats here: a write refused for a lock or a
        # transient fault looks the same as one refused for the account, and
        # flipping on every refusal would never settle.
        _LOGGER.debug(
            "setAirconStat refused as not registered while sending as %s",
            self._resolve_version(self._account_version).name,
        )

    def _encode_command(self, base: Aircon, params: Mapping[AirconCommands, Any]) -> str:
        stat = AirconStat.from_aircon(base)
        for key, value in params.items():
            setattr(stat, key, value)
        return self._parser.to_base64(stat)

    async def _async_set_state(self, airco_id: str, frame: str) -> Aircon:
        result = await self._post("setAirconStat", {"airconId": airco_id, "airconStat": frame})
        code = _result_code(result)
        if code in WRITE_REFUSED_CODES:
            raise WfRacWriteRefusedError(
                f"Aircon refused setAirconStat with result {code} "
                f"({describe_result('setAirconStat', code)})"
            )
        if code == 2:
            self._log_write_not_registered()
            raise WfRacRegistrationError(
                f"Aircon refused setAirconStat with result {code} "
                f"({describe_result('setAirconStat', code)})"
            )
        if code and code in RESULT_CODES:
            raise WfRacCommandError(
                f"Aircon refused setAirconStat with result {code} "
                f"({describe_result('setAirconStat', code)})"
            )
        contents = result.get("contents")
        stat = contents.get("airconStat") if isinstance(contents, dict) else None
        if not isinstance(stat, str):
            raise WfRacMalformedResponseError(
                "Aircon answered setAirconStat without a usable airconStat"
            )
        try:
            return self._parser.translate_bytes(stat)
        except ValueError as ex:
            raise WfRacMalformedResponseError(
                f"Aircon answered setAirconStat with an undecodable airconStat: {ex}"
            ) from ex

    @property
    def last_write_answer(self) -> WriteAnswer | None:
        """Lock timing of the latest accepted setAirconStat, None before one.

        A side channel so send_airco_command() keeps returning just the frame:
        what the unit said about `expires` and `timestamp`, next to the
        timestamp this side stamped on the request.
        """
        return self._last_write_answer

    async def send_airco_command(
        self, airco_id: str, command: str, *, timestamp_offset: int = 0
    ) -> str:
        """send command to the Airco

        timestamp_offset shifts the request's `timestamp` field (see _post):
        negative backdates it, so the write lock this command takes expires
        that many seconds sooner. Used to give up part of the lock on
        operation-data requests - see Device.SERVICE_DATA_STAMP_BACKDATE.
        """
        contents = {"airconId": airco_id, "airconStat": command}
        result = await self._post("setAirconStat", contents, timestamp_offset=timestamp_offset)
        try:
            code = int(result.get("result", 0))
        except (TypeError, ValueError):
            code = 0
        if code in WRITE_REFUSED_CODES:
            raise WfRacWriteRefusedError(
                f"Aircon refused setAirconStat with result {code} "
                f"({describe_result('setAirconStat', code)})"
            )
        if code == 2:
            self._log_write_not_registered()
            raise WfRacRegistrationError(
                f"Aircon refused setAirconStat with result {code} "
                f"({describe_result('setAirconStat', code)})"
            )
        contents_in = result.get("contents")
        answer = contents_in if isinstance(contents_in, dict) else {}
        self._last_write_answer = WriteAnswer(
            expires=_whole_seconds(answer.get("expires")),
            timestamp=_whole_seconds(answer.get("timestamp", result.get("timestamp"))),
            sent_timestamp=self._last_stamp,
        )
        return cast(str, result["contents"]["airconStat"])
