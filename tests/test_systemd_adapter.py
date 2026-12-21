"""CI-safe tests for :mod:`palmimo_portal.adapters.systemd`.

No real D-Bus connection: :meth:`SystemdSystemPort._call` is stubbed by
subclassing, the same pattern as ``test_comitup_adapter.py``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, ClassVar, cast

import pytest
from dbus_fast import Variant
from dbus_fast.aio import MessageBus
from dbus_fast.aio.proxy_object import ProxyInterface
from dbus_fast.errors import DBusError

from palmimo_portal.adapters import systemd as systemd_module
from palmimo_portal.adapters.systemd import SystemdAppUnitPort, SystemdSyncUnitPort, SystemdSystemPort
from palmimo_portal.core.apps_start import derive_run_status
from palmimo_portal.ports import AdapterUnavailableError, PolkitDeniedError, UnitStatus


class _StubbedSystemPort(SystemdSystemPort):
    def __init__(self, script: dict[str, Any] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.script: dict[str, Any] = script or {}
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def _call(self, member: str, args: tuple[Any, ...], timeout: float) -> Any:
        self.calls.append((member, args))
        outcome = self.script[member]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def _call_systemd(self, member: str, args: tuple[Any, ...], timeout: float) -> Any:
        self.calls.append((member, args))
        outcome = self.script[member]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_reboot_calls_logind_reboot_non_interactively() -> None:
    port = _StubbedSystemPort({"reboot": None})

    port.reboot()

    assert port.calls == [("reboot", (False,))]


def test_shutdown_calls_logind_power_off_non_interactively() -> None:
    port = _StubbedSystemPort({"power_off": None})

    port.shutdown()

    assert port.calls == [("power_off", (False,))]


def test_reboot_raises_adapter_unavailable_when_the_dbus_call_fails_twice() -> None:
    port = _StubbedSystemPort({"reboot": TimeoutError("no reply")})

    with pytest.raises(AdapterUnavailableError):
        port.reboot()


def test_shutdown_raises_adapter_unavailable_when_the_dbus_call_fails_twice() -> None:
    port = _StubbedSystemPort({"power_off": ConnectionError("bus gone")})

    with pytest.raises(AdapterUnavailableError):
        port.shutdown()


def test_restart_portal_calls_restart_unit_with_the_configured_unit_and_replace_mode() -> None:
    port = _StubbedSystemPort({"restart_unit": None}, unit="palmimo-portal.service")

    port.restart_portal()

    assert port.calls == [("restart_unit", ("palmimo-portal.service", "replace"))]


def test_restart_portal_uses_a_custom_unit_name() -> None:
    port = _StubbedSystemPort({"restart_unit": None}, unit="custom-portal.service")

    port.restart_portal()

    assert port.calls == [("restart_unit", ("custom-portal.service", "replace"))]


def test_restart_portal_raises_adapter_unavailable_when_the_dbus_call_fails_twice() -> None:
    port = _StubbedSystemPort({"restart_unit": ConnectionError("bus gone")})

    with pytest.raises(AdapterUnavailableError):
        port.restart_portal()


class _FlakyOnceSystemPort(SystemdSystemPort):
    """Fails the first ``_call`` for a member, then succeeds -- exercises the retry path.

    Overrides ``_call`` directly, bypassing the real ``_connect``/
    ``_disconnect``/``_lock`` machinery -- see
    ``test_comitup_adapter.py``'s equivalent class docstring. The
    identity-guarded disconnect and timeout-never-retries behavior are
    proven below against the real ``_connect``/``_disconnect`` pair.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.attempts: dict[str, int] = {}

    async def _call(self, member: str, args: tuple[Any, ...], timeout: float) -> Any:
        self.attempts[member] = self.attempts.get(member, 0) + 1
        if self.attempts[member] == 1:
            raise ConnectionError("logind connection dropped")
        return None


def test_reboot_reconnects_and_retries_once_after_a_dropped_connection() -> None:
    port = _FlakyOnceSystemPort()

    port.reboot()

    assert port.attempts["reboot"] == 2


class _FakeBus:
    def __init__(self, label: str) -> None:
        self.label = label
        self.disconnect_calls = 0

    def disconnect(self) -> None:
        self.disconnect_calls += 1


class _FakeInterface:
    def __init__(self, *, healthy: bool) -> None:
        self.healthy = healthy
        self.call_count = 0

    async def call_reboot(self, interactive: bool) -> Any:
        self.call_count += 1
        if not self.healthy:
            raise ConnectionError("bus dropped")
        return None


class _OpenBusScriptedSystemPort(SystemdSystemPort):
    def __init__(self, open_bus_script: list[Any], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._open_bus_script = list(open_bus_script)
        self.open_bus_calls = 0

    async def _open_bus(self) -> tuple[Any, Any]:
        self.open_bus_calls += 1
        outcome = self._open_bus_script.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def test_concurrent_calls_over_a_dropped_bus_reconnect_exactly_once() -> None:
    old_bus = _FakeBus("old")
    new_bus = _FakeBus("new")
    new_interface = _FakeInterface(healthy=True)
    port = _OpenBusScriptedSystemPort([(new_bus, new_interface)])
    port._bus = cast(MessageBus, old_bus)
    port._interface = cast(ProxyInterface, _FakeInterface(healthy=False))

    first, second = await asyncio.gather(
        port._call_resilient("reboot", (False,), 5.0),
        port._call_resilient("reboot", (False,), 5.0),
    )

    assert first is None
    assert second is None
    assert port.open_bus_calls == 1
    assert old_bus.disconnect_calls == 1
    assert new_bus.disconnect_calls == 0


async def test_a_stale_disconnect_does_not_tear_down_a_bus_another_call_already_replaced() -> None:
    old_bus = _FakeBus("old")
    new_bus = _FakeBus("new")
    port = _OpenBusScriptedSystemPort([])
    port._bus = cast(MessageBus, new_bus)
    port._interface = cast(ProxyInterface, _FakeInterface(healthy=True))

    await port._disconnect(cast(MessageBus, old_bus))

    assert port._bus is new_bus
    assert new_bus.disconnect_calls == 0


class _LeakyMessageBus:
    """Stands in for :class:`dbus_fast.aio.MessageBus`: ``connect()`` succeeds, ``introspect()`` fails.

    Exercises the real (unstubbed) ``_open_bus``/``_open_systemd_bus``
    themselves -- see ``test_comitup_adapter.py``'s equivalent class for why.
    """

    instances: ClassVar[list[_LeakyMessageBus]] = []

    def __init__(self, *, bus_type: Any = None) -> None:
        self.disconnect_calls = 0
        _LeakyMessageBus.instances.append(self)

    async def connect(self) -> _LeakyMessageBus:
        return self

    async def introspect(self, *args: Any, **kwargs: Any) -> Any:
        raise ConnectionRefusedError("logind is not on the bus")

    def disconnect(self) -> None:
        self.disconnect_calls += 1


async def test_open_bus_disconnects_a_connected_bus_when_introspect_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _LeakyMessageBus.instances = []
    monkeypatch.setattr("palmimo_portal.adapters.systemd.MessageBus", _LeakyMessageBus)
    port = SystemdSystemPort()

    with pytest.raises(ConnectionRefusedError):
        await port._connect()

    assert len(_LeakyMessageBus.instances) == 1
    assert _LeakyMessageBus.instances[0].disconnect_calls == 1


async def test_open_systemd_bus_disconnects_a_connected_bus_when_introspect_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _LeakyMessageBus.instances = []
    monkeypatch.setattr("palmimo_portal.adapters.systemd.MessageBus", _LeakyMessageBus)
    port = SystemdSystemPort()

    with pytest.raises(ConnectionRefusedError):
        await port._connect_systemd()

    assert len(_LeakyMessageBus.instances) == 1
    assert _LeakyMessageBus.instances[0].disconnect_calls == 1


def test_reboot_maps_introspect_failure_to_adapter_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _LeakyMessageBus.instances = []
    monkeypatch.setattr("palmimo_portal.adapters.systemd.MessageBus", _LeakyMessageBus)
    port = SystemdSystemPort()

    with pytest.raises(AdapterUnavailableError):
        port.reboot()

    assert len(_LeakyMessageBus.instances) == 2
    assert all(bus.disconnect_calls == 1 for bus in _LeakyMessageBus.instances)


class _HangingIntrospectMessageBus:
    """Stands in for :class:`dbus_fast.aio.MessageBus`: ``connect()`` succeeds, ``introspect()`` hangs forever.

    Exercises ``_connect()``/``_connect_systemd()``'s outer
    ``asyncio.wait_for(..., timeout=CONNECT_TIMEOUT_SECONDS)`` timing out
    and cancelling ``_open_bus()``/``_open_systemd_bus()`` mid-flight --
    see ``test_comitup_adapter.py``'s equivalent class for why this is a
    distinct case from ``_LeakyMessageBus`` above.
    """

    instances: ClassVar[list[_HangingIntrospectMessageBus]] = []

    def __init__(self, *, bus_type: Any = None) -> None:
        self.disconnect_calls = 0
        _HangingIntrospectMessageBus.instances.append(self)

    async def connect(self) -> _HangingIntrospectMessageBus:
        return self

    async def introspect(self, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(10)  # far longer than CONNECT_TIMEOUT_SECONDS below

    def disconnect(self) -> None:
        self.disconnect_calls += 1


async def test_connect_disconnects_the_bus_when_open_bus_is_cancelled_by_its_own_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _HangingIntrospectMessageBus.instances = []
    monkeypatch.setattr("palmimo_portal.adapters.systemd.MessageBus", _HangingIntrospectMessageBus)
    monkeypatch.setattr("palmimo_portal.adapters.systemd.CONNECT_TIMEOUT_SECONDS", 0.01)
    port = SystemdSystemPort()

    with pytest.raises(TimeoutError):
        await port._connect()

    assert len(_HangingIntrospectMessageBus.instances) == 1
    assert _HangingIntrospectMessageBus.instances[0].disconnect_calls == 1


async def test_connect_systemd_disconnects_the_bus_when_open_systemd_bus_is_cancelled_by_its_own_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _HangingIntrospectMessageBus.instances = []
    monkeypatch.setattr("palmimo_portal.adapters.systemd.MessageBus", _HangingIntrospectMessageBus)
    monkeypatch.setattr("palmimo_portal.adapters.systemd.CONNECT_TIMEOUT_SECONDS", 0.01)
    port = SystemdSystemPort()

    with pytest.raises(TimeoutError):
        await port._connect_systemd()

    assert len(_HangingIntrospectMessageBus.instances) == 1
    assert _HangingIntrospectMessageBus.instances[0].disconnect_calls == 1


async def test_a_timeout_is_never_retried() -> None:
    class _HangingInterface:
        def __init__(self) -> None:
            self.call_count = 0

        async def call_reboot(self, interactive: bool) -> Any:
            self.call_count += 1
            await asyncio.sleep(10)

    port = _OpenBusScriptedSystemPort([])
    port._bus = cast(MessageBus, _FakeBus("only"))
    interface = _HangingInterface()
    port._interface = cast(ProxyInterface, interface)

    with pytest.raises(AdapterUnavailableError):
        await port._call_resilient("reboot", (False,), 0.01)

    assert interface.call_count == 1
    assert port.open_bus_calls == 0


class _StubbedAppUnitPort(SystemdAppUnitPort):
    """Stubs `_call` directly -- for tests that only care what args reach it, not error translation."""

    def __init__(self, script: dict[str, Any] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.script: dict[str, Any] = script or {}
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def _call(self, member: str, args: tuple[Any, ...], *, unit: str, verb: str, **kwargs: Any) -> Any:
        self.calls.append((member, args))
        outcome = self.script.get(member, [None] * 10)
        if isinstance(outcome, list):
            outcome = outcome[len(self.calls) - 1] if len(self.calls) - 1 < len(outcome) else outcome[-1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def _status_for_unit(self, unit: str) -> UnitStatus:
        return UnitStatus(active_state="inactive", sub_state="dead", result="success", exec_main_status=0)


class _RawDBusInterface:
    """Stands in for the `ProxyInterface` `SystemdAppUnitPort._connect` returns -- one scripted `call_<member>`."""

    def __init__(self, member: str, outcome: Any) -> None:
        setattr(self, f"call_{member}", self._make_method(outcome))

    @staticmethod
    def _make_method(outcome: Any) -> Any:
        async def _method(*args: Any) -> Any:
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        return _method


class _DBusErrorAppUnitPort(SystemdAppUnitPort):
    """Stubs `_connect` (not `_call`) so `_call`'s own DBusError-to-PolkitDeniedError translation runs for real."""

    def __init__(self, member: str, outcome: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._interface = cast(ProxyInterface, _RawDBusInterface(member, outcome))
        self._bus = cast(MessageBus, _FakeBus("stub"))

    async def _connect(self) -> tuple[ProxyInterface, MessageBus]:
        assert self._interface is not None and self._bus is not None
        return self._interface, self._bus


def test_set_device_allow_resets_before_setting_camera_expands_to_three_groups() -> None:
    port = _StubbedAppUnitPort({"set_unit_properties": [None, None]})

    port.set_device_allow("teleop", ["char-video4linux", "char-media", "char-dma_heap"])

    assert [call[0] for call in port.calls] == ["set_unit_properties", "set_unit_properties"]
    reset_props, set_props = (call[1][2] for call in port.calls)
    assert reset_props == [("DeviceAllow", Variant("a(ss)", []))]
    assert set_props == [
        ("DeviceAllow", Variant("a(ss)", [("char-video4linux", "rw"), ("char-media", "rw"), ("char-dma_heap", "rw")]))
    ]


def test_set_device_allow_only_resets_when_no_devices_are_declared() -> None:
    port = _StubbedAppUnitPort({"set_unit_properties": [None]})

    port.set_device_allow("teleop", [])

    assert [call[0] for call in port.calls] == ["set_unit_properties"]


def test_start_calls_start_unit_with_replace_mode() -> None:
    port = _StubbedAppUnitPort({"start_unit": None})

    port.start("teleop")

    assert port.calls == [("start_unit", ("palmimo-app@teleop.service", "replace"))]


def test_stop_calls_stop_unit_with_replace_mode() -> None:
    port = _StubbedAppUnitPort({"stop_unit": None})

    port.stop("teleop")

    assert port.calls == [("stop_unit", ("palmimo-app@teleop.service", "replace"))]


def test_reset_failed_calls_systemd_for_the_app_unit() -> None:
    port = _StubbedAppUnitPort({"reset_failed_unit": None})

    port.reset_failed("palmimo.teleop")

    assert port.calls == [("reset_failed_unit", ("palmimo-app@palmimo.teleop.service",))]


def test_reset_failed_accepts_a_unit_that_systemd_no_longer_has_loaded() -> None:
    port = _DBusErrorAppUnitPort("reset_failed_unit", DBusError("org.freedesktop.systemd1.NoSuchUnit", "missing"))

    port.reset_failed("palmimo.teleop")


def test_app_status_reports_backend_unavailable_when_system_bus_connection_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = SystemdAppUnitPort()

    async def connect() -> None:
        raise FileNotFoundError("system bus socket is missing")

    monkeypatch.setattr(port, "_connect", connect)
    with pytest.raises(AdapterUnavailableError):
        port.status("palmimo.teleop")


def test_start_raises_polkit_denied_when_systemd_refuses_access() -> None:
    port = _DBusErrorAppUnitPort("start_unit", DBusError("org.freedesktop.DBus.Error.AccessDenied", "nope"))

    with pytest.raises(PolkitDeniedError) as excinfo:
        port.start("teleop")

    assert excinfo.value.unit == "palmimo-app@teleop.service"
    assert excinfo.value.verb == "start"


def test_start_raises_polkit_denied_on_interactive_authorization_required() -> None:
    port = _DBusErrorAppUnitPort(
        "start_unit", DBusError("org.freedesktop.DBus.Error.InteractiveAuthorizationRequired", "nope")
    )

    with pytest.raises(PolkitDeniedError):
        port.start("teleop")


def test_start_raises_adapter_unavailable_for_a_non_polkit_dbus_error() -> None:
    port = _DBusErrorAppUnitPort("start_unit", DBusError("org.freedesktop.DBus.Error.NoReply", "gone"))

    with pytest.raises(AdapterUnavailableError):
        port.start("teleop")


def test_status_reports_inactive_for_a_garbage_collected_template_instance() -> None:
    # systemd unloads a stopped template instance's in-memory unit object; a naive `GetUnit`
    # would surface that as a backend failure for every stopped app, not just a not-yet-started one.
    port = _DBusErrorAppUnitPort("load_unit", DBusError("org.freedesktop.systemd1.NoSuchUnit", "not loaded"))

    status = port.status("teleop")

    assert status.active_state == "inactive"
    assert status.sub_state == "dead"
    assert status.result == "success"
    assert status.exec_main_status == 0


class _PropertiesReadAppUnitPort(SystemdAppUnitPort):
    """Stubs the `LoadUnit` call and the properties `GetAll` round trip `status()` makes.

    `unit_properties`/`service_properties` stand in for what the Unit and Service D-Bus
    interfaces would each report for `GetAll` -- `status()` must merge both, since
    `Result`/`ExecMainStatus`/`ExecMainStartTimestamp` live only on the Service interface.
    """

    def __init__(
        self, unit_path: str, unit_properties: dict[str, Any], service_properties: dict[str, Any], **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self._unit_path = unit_path
        self._unit_properties = unit_properties
        self._service_properties = service_properties

    async def _call(self, member: str, args: tuple[Any, ...], *, unit: str, verb: str, **kwargs: Any) -> Any:
        assert member == "load_unit"
        return self._unit_path

    def _read_unit_properties(self, unit_path: str, *, unit: str) -> dict[str, Any]:
        assert unit_path == self._unit_path
        return {**self._unit_properties, **self._service_properties}


def test_status_reads_exec_main_status_from_the_service_interface() -> None:
    # ExecMainStatus/Result live on org.freedesktop.systemd1.Service, not .Unit -- reading only
    # the Unit interface silently drops them, and derive_run_status can no longer tell a crashed
    # app (needing repair) from one that merely exited cleanly.
    port = _PropertiesReadAppUnitPort(
        "/org/freedesktop/systemd1/unit/palmimo_2dapp_40teleop_2eservice",
        unit_properties={"ActiveState": "failed", "SubState": "failed"},
        service_properties={"Result": "exit-code", "ExecMainStatus": 78, "ExecMainStartTimestamp": 123.0},
    )

    status = port.status("teleop")

    assert derive_run_status(status).status == "needs_repair"


class _ScriptedSyncJobAppUnitPort(SystemdAppUnitPort):
    """Supplies StartUnit/GetJob responses and final unit status for sync-job tests."""

    def __init__(self, job_states: list[Any], final_status: UnitStatus, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._job_states = list(job_states)
        self._final_status = final_status
        self.get_job_calls = 0
        self.status_calls = 0

    async def _call(self, member: str, args: tuple[Any, ...], *, unit: str, verb: str, **kwargs: Any) -> Any:
        if member == "start_unit":
            return "/org/freedesktop/systemd1/job/42"
        assert member == "get_job"
        self.get_job_calls += 1
        index = min(self.get_job_calls - 1, len(self._job_states) - 1)
        outcome = self._job_states[index]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def _status_for_unit(self, unit: str) -> UnitStatus:
        self.status_calls += 1
        return self._final_status


def test_sync_unit_start_calls_start_unit_against_the_sync_template() -> None:
    port = SystemdSyncUnitPort()
    stub = _StubbedAppUnitPort({"start_unit": None})
    port._unit_port = stub

    port.start("jabc123")

    assert stub.calls == [("start_unit", ("palmimo-app-sync@jabc123.service", "replace"))]


@pytest.mark.parametrize("finished", [True, False])
@pytest.mark.parametrize(
    ("purge", "unit"),
    [
        (SystemdSyncUnitPort.purge_app_data, "palmimo-app-data-purge@jabc123.service"),
        (SystemdSyncUnitPort.purge_app, "palmimo-app-purge@jabc123.service"),
    ],
)
def test_purge_waits_for_its_unit_without_stopping_it(
    monkeypatch: pytest.MonkeyPatch, finished: bool, purge: Callable[[SystemdSyncUnitPort, str], None], unit: str
) -> None:
    now = 0.0

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(systemd_module, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    monkeypatch.setattr(systemd_module, "_SYNC_POLL_INTERVAL_SECONDS", 330.0)
    job = "/org/freedesktop/systemd1/job/42"
    stub = _StubbedAppUnitPort(
        {"start_unit": job, "get_job": DBusError("org.freedesktop.systemd1.NoSuchJob", "finished") if finished else job}
    )
    port = SystemdSyncUnitPort()
    port._unit_port = stub

    if finished:
        purge(port, "jabc123")
    else:
        with pytest.raises(TimeoutError):
            purge(port, "jabc123")
        assert now == 330.0

    assert stub.calls == [("start_unit", (unit, "replace")), ("get_job", (42,))]


def test_sync_unit_wait_returns_success_when_finished_job_has_been_garbage_collected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(systemd_module, "_SYNC_POLL_INTERVAL_SECONDS", 0.0)
    done = UnitStatus(active_state="inactive", sub_state="dead", result="success", exec_main_status=0)
    port = SystemdSyncUnitPort()
    stub = _ScriptedSyncJobAppUnitPort([DBusError("org.freedesktop.systemd1.NoSuchJob", "finished")], done)
    port._unit_port = stub

    port.start("jabc123")
    status = port.wait("jabc123", timeout_s=5.0)

    assert status is done
    assert stub.get_job_calls == 1
    assert stub.status_calls == 1


def test_sync_unit_wait_returns_failed_status_after_job_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(systemd_module, "_SYNC_POLL_INTERVAL_SECONDS", 0.0)
    failed = UnitStatus(active_state="failed", sub_state="failed", result="exit-code", exec_main_status=1)
    port = SystemdSyncUnitPort()
    stub = _ScriptedSyncJobAppUnitPort([DBusError("org.freedesktop.systemd1.NoSuchJob", "finished")], failed)
    port._unit_port = stub

    port.start("jabc123")
    status = port.wait("jabc123", timeout_s=5.0)

    assert status is failed


def test_sync_unit_wait_does_not_return_until_its_start_job_is_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(systemd_module, "_SYNC_POLL_INTERVAL_SECONDS", 0.0)
    done = UnitStatus(active_state="inactive", sub_state="dead", result="success", exec_main_status=0)
    job_path = "/org/freedesktop/systemd1/job/42"
    port = SystemdSyncUnitPort()
    stub = _ScriptedSyncJobAppUnitPort([job_path, DBusError("org.freedesktop.systemd1.NoSuchJob", "finished")], done)
    port._unit_port = stub

    port.start("jabc123")
    status = port.wait("jabc123", timeout_s=5.0)

    assert status is done
    assert stub.get_job_calls == 2
    assert stub.status_calls == 1


def test_sync_unit_stop_calls_stop_unit_against_the_sync_template() -> None:
    port = SystemdSyncUnitPort()
    stub = _StubbedAppUnitPort({"stop_unit": None})
    port._unit_port = stub

    port.stop("jabc123")

    assert stub.calls == [("stop_unit", ("palmimo-app-sync@jabc123.service", "replace"))]


class _StopStatusAppUnitPort(_StubbedAppUnitPort):
    def __init__(self, statuses: list[str]) -> None:
        super().__init__({"stop_unit": None})
        self._statuses = statuses
        self.status_calls = 0

    def _status_for_unit(self, unit: str) -> UnitStatus:
        state = self._statuses[min(self.status_calls, len(self._statuses) - 1)]
        self.status_calls += 1
        return UnitStatus(active_state=state, sub_state="stop", result="success", exec_main_status=0)


def test_sync_unit_stop_returns_only_once_the_unit_is_inactive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(systemd_module, "_SYNC_POLL_INTERVAL_SECONDS", 0.0)
    port = SystemdSyncUnitPort()
    stub = _StopStatusAppUnitPort(["deactivating", "deactivating", "inactive"])
    port._unit_port = stub

    port.stop("jabc123")

    assert stub.status_calls == 3


def test_sync_unit_stop_raises_timeout_error_while_the_unit_keeps_deactivating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(systemd_module, "_SYNC_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(systemd_module, "_SYNC_STOP_TIMEOUT_SECONDS", 0.01)
    port = SystemdSyncUnitPort()
    port._unit_port = _StopStatusAppUnitPort(["deactivating"])

    with pytest.raises(TimeoutError):
        port.stop("jabc123")


def test_sync_unit_wait_polls_until_the_start_job_is_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(systemd_module, "_SYNC_POLL_INTERVAL_SECONDS", 0.0)
    done = UnitStatus(active_state="inactive", sub_state="dead", result="success", exec_main_status=0)
    port = SystemdSyncUnitPort()
    job_path = "/org/freedesktop/systemd1/job/42"
    stub = _ScriptedSyncJobAppUnitPort(
        [job_path, job_path, DBusError("org.freedesktop.systemd1.NoSuchJob", "finished")], done
    )
    port._unit_port = stub

    port.start("jabc123")
    status = port.wait("jabc123", timeout_s=5.0)

    assert status is done
    assert stub.get_job_calls == 3
    assert stub.status_calls == 1


def test_sync_unit_wait_raises_timeout_error_when_still_running_past_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(systemd_module, "_SYNC_POLL_INTERVAL_SECONDS", 0.0)
    running = UnitStatus(active_state="activating", sub_state="start", result="success", exec_main_status=0)
    port = SystemdSyncUnitPort()
    port._unit_port = _ScriptedSyncJobAppUnitPort(["/org/freedesktop/systemd1/job/42"], running)
    port.start("jabc123")

    with pytest.raises(TimeoutError):
        port.wait("jabc123", timeout_s=0.01)


class _FlakyStatusSyncJobAppUnitPort(_ScriptedSyncJobAppUnitPort):
    def __init__(self, status_failures: int, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._status_failures = status_failures

    def _status_for_unit(self, unit: str) -> UnitStatus:
        if self._status_failures:
            self._status_failures -= 1
            raise AdapterUnavailableError("system_backend_unavailable", "systemd1 unit properties read failed")
        return super()._status_for_unit(unit)


@pytest.mark.parametrize(
    ("job_states", "status_failures"),
    [
        (
            [
                AdapterUnavailableError("system_backend_unavailable", "systemd1 get_job() timed out"),
                "/org/freedesktop/systemd1/job/42",
                DBusError("org.freedesktop.systemd1.NoSuchJob", "finished"),
            ],
            0,
        ),
        ([DBusError("org.freedesktop.systemd1.NoSuchJob", "finished")], 1),
    ],
    ids=["get_job", "final_status"],
)
def test_sync_unit_wait_keeps_waiting_when_systemd_is_briefly_unresponsive(
    monkeypatch: pytest.MonkeyPatch, job_states: list[Any], status_failures: int
) -> None:
    monkeypatch.setattr(systemd_module, "_SYNC_POLL_INTERVAL_SECONDS", 0.0)
    done = UnitStatus(active_state="inactive", sub_state="dead", result="success", exec_main_status=0)
    port = SystemdSyncUnitPort()
    port._unit_port = _FlakyStatusSyncJobAppUnitPort(status_failures, job_states, done)
    port.start("jabc123")

    assert port.wait("jabc123", timeout_s=5.0) is done


class _SlowFailureSyncJobAppUnitPort(_FlakyStatusSyncJobAppUnitPort):
    """Each failed call takes ``failure_s`` of real time, the way a timed-out D-Bus call does."""

    def __init__(self, failure_s: float, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._failure_s = failure_s

    async def _call(self, member: str, args: tuple[Any, ...], *, unit: str, verb: str, **kwargs: Any) -> Any:
        try:
            return await super()._call(member, args, unit=unit, verb=verb, **kwargs)
        except AdapterUnavailableError:
            await asyncio.sleep(self._failure_s)
            raise

    def _status_for_unit(self, unit: str) -> UnitStatus:
        try:
            return super()._status_for_unit(unit)
        except AdapterUnavailableError:
            time.sleep(self._failure_s)
            raise


def test_sync_unit_wait_gives_the_final_status_read_its_own_outage_window_when_the_job_is_seen_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(systemd_module, "_SYNC_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(systemd_module, "_SYNC_OUTAGE_TOLERANCE_SECONDS", 0.15)
    timed_out = AdapterUnavailableError("system_backend_unavailable", "systemd1 get_job() timed out")
    done = UnitStatus(active_state="inactive", sub_state="dead", result="success", exec_main_status=0)
    port = SystemdSyncUnitPort()
    port._unit_port = _SlowFailureSyncJobAppUnitPort(
        0.1, 1, [timed_out, timed_out, DBusError("org.freedesktop.systemd1.NoSuchJob", "finished")], done
    )
    port.start("jabc123")

    assert port.wait("jabc123", timeout_s=5.0) is done


def test_sync_unit_wait_raises_when_systemd_stays_unresponsive_past_the_outage_tolerance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(systemd_module, "_SYNC_POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(systemd_module, "_SYNC_OUTAGE_TOLERANCE_SECONDS", 0.01)
    running = UnitStatus(active_state="activating", sub_state="start", result="success", exec_main_status=0)
    port = SystemdSyncUnitPort()
    port._unit_port = _ScriptedSyncJobAppUnitPort(
        [AdapterUnavailableError("system_backend_unavailable", "systemd1 get_job() timed out")], running
    )
    port.start("jabc123")

    with pytest.raises(AdapterUnavailableError):
        port.wait("jabc123", timeout_s=5.0)


class _ComitupManager:
    def __init__(
        self, result: str = "done", error: Exception | None = None, *, early: bool = False, complete: bool = True
    ) -> None:
        self.result = result
        self.early = early
        self.complete = complete
        self.error = error
        self.callback: Any = None
        self.finished = False
        self.subscribed = False

    def on_job_removed(self, callback: Any) -> None:
        self.callback = callback

    def off_job_removed(self, callback: Any) -> None:
        self.callback = None

    async def call_subscribe(self) -> None:
        self.subscribed = True

    async def call_unsubscribe(self) -> None:
        self.subscribed = False

    async def call_start_unit(self, unit: str, mode: str) -> str:
        if self.error:
            raise self.error

        self.callback(2, "/job/2", unit, "done")
        self.callback(3, "/job/3", "other.service", "done")
        if not self.complete:
            return "/job/1"

        async def finish() -> None:
            if not self.early:
                await asyncio.sleep(0.01)
            self.finished = True
            self.callback(1, "/job/1", unit, self.result)

        if self.early:
            await finish()
        else:
            self.task = asyncio.create_task(finish())
        return "/job/1"

    async def call_stop_unit(self, unit: str, mode: str) -> str:
        return await self.call_start_unit(unit, mode)


def _comitup_port(manager: _ComitupManager) -> Any:
    from palmimo_portal.adapters.systemd import SystemdComitupServicePort

    port = SystemdComitupServicePort()
    port._unit_port._interface = cast(ProxyInterface, manager)
    port._unit_port._bus = cast(MessageBus, _FakeBus("comitup"))
    return port


@pytest.mark.parametrize("verb", ["start", "stop"])
@pytest.mark.parametrize("early", [False, True])
def test_comitup_service_waits_for_job_completion(verb: str, early: bool) -> None:
    manager = _ComitupManager(early=early)
    getattr(_comitup_port(manager), verb)()
    assert manager.finished
    assert manager.callback is None
    assert not manager.subscribed


@pytest.mark.parametrize("verb", ["start", "stop"])
@pytest.mark.parametrize(
    "error, expected",
    [
        (DBusError("org.freedesktop.DBus.Error.AccessDenied", "denied"), PolkitDeniedError),
        (DBusError("org.freedesktop.systemd1.NoSuchUnit", "missing"), AdapterUnavailableError),
        (ConnectionError("bus gone"), AdapterUnavailableError),
    ],
)
def test_comitup_service_distinguishes_permission_denial(
    verb: str, error: Exception, expected: type[Exception]
) -> None:
    manager = _ComitupManager(error=error)
    with pytest.raises(expected):
        getattr(_comitup_port(manager), verb)()
    assert manager.callback is None


@pytest.mark.parametrize("result", ["failed", "canceled", "timeout"])
def test_comitup_service_reports_unsuccessful_job(result: str) -> None:
    manager = _ComitupManager(result=result)
    with pytest.raises(AdapterUnavailableError):
        _comitup_port(manager).start()


def test_fake_comitup_service_tracks_state_and_propagates_errors() -> None:
    from palmimo_portal.testing.fakes import FakeComitupServicePort

    port = FakeComitupServicePort()
    port.stop()
    assert not port.running
    port.start()
    assert port.running
    port.raise_on_call = PolkitDeniedError("comitup.service", "stop")
    with pytest.raises(PolkitDeniedError):
        port.stop()
    assert port.running


def test_comitup_service_bounds_job_wait_and_releases_subscription(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(systemd_module, "_COMITUP_JOB_TIMEOUT_SECONDS", 0.02)
    manager = _ComitupManager(complete=False)
    with pytest.raises(AdapterUnavailableError):
        _comitup_port(manager).stop()
    assert manager.callback is None
    assert not manager.subscribed


class _StubbedTelemetryUnitPort(systemd_module.SystemdTelemetryUnitPort):
    def __init__(self, manager: _ComitupManager, properties: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.manager = manager
        self.properties = properties
        self._unit_port._interface = cast(ProxyInterface, manager)
        self._unit_port._bus = cast(MessageBus, _FakeBus("telemetry"))

    async def _call(self, member: str, args: tuple[Any, ...], *, verb: str) -> Any:
        if member == "load_unit":
            if self.properties is None:
                raise DBusError("org.freedesktop.systemd1.NoSuchUnit", "missing")
            return "/unit/collector"
        if member == "properties":
            return self.properties
        assert member == "restart_unit"
        assert args == ("palmimo-otelcol.service", "replace")
        assert self.manager.subscribed
        return await self.manager.call_start_unit(*args)


@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize("result", ["done", "failed", "canceled"])
def test_telemetry_restart_returns_job_result_even_when_signal_precedes_reply(early: bool, result: str) -> None:
    manager = _ComitupManager(early=early, result=result)
    port = _StubbedTelemetryUnitPort(manager)
    assert port.restart() == ("done" if result == "done" else "failed")
    assert manager.finished
    assert manager.callback is None
    assert not manager.subscribed


@pytest.mark.parametrize("invocation", [bytes.fromhex("ab" * 16), list(bytes.fromhex("ab" * 16))])
def test_telemetry_unit_status_reads_load_state_and_invocation_id(invocation: Any) -> None:
    port = _StubbedTelemetryUnitPort(
        _ComitupManager(),
        {
            "LoadState": "loaded",
            "ActiveState": "active",
            "SubState": "running",
            "InvocationID": invocation,
        },
    )
    status = port.status()
    assert status.load_state == "loaded"
    assert status.active_state == "active"
    assert status.sub_state == "running"
    assert status.invocation_id == "ab" * 16


def test_telemetry_unit_status_reports_missing_unit() -> None:
    status = _StubbedTelemetryUnitPort(_ComitupManager()).status()
    assert status.load_state == "not-found"
    assert status.invocation_id == ""


@pytest.mark.parametrize("denied", [False, True])
def test_telemetry_restart_distinguishes_deadline_and_polkit_refusal(denied: bool) -> None:
    error = DBusError("org.freedesktop.DBus.Error.AccessDenied", "denied") if denied else None
    manager = _ComitupManager(error=error, complete=False)
    port = _StubbedTelemetryUnitPort(manager)
    with pytest.raises(PolkitDeniedError if denied else TimeoutError):
        port.restart(timeout_s=0.05)


def test_telemetry_rollback_restart_queues_without_waiting_for_job(monkeypatch: pytest.MonkeyPatch) -> None:
    port = systemd_module.SystemdTelemetryUnitPort()

    async def call(member: str, args: tuple[Any, ...], *, verb: str) -> str:
        assert member == "restart_unit"
        assert args == ("palmimo-otelcol.service", "replace")
        return "/job/queued"

    monkeypatch.setattr(port, "_call", call)
    port.request_restart()
