"""Native command-queue dispatch guards and transport submission receipts."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

import denonavr
from denonavr.api import DenonAVRTelnetProtocol
from denonavr.exceptions import AvrCommandError, AvrProcessingError


class FakeTransport(asyncio.Transport):
    def __init__(self):
        self.writes = []
        self.closing = False
        self.fail = False

    def is_closing(self):
        return self.closing

    def write(self, data):
        if self.fail:
            raise OSError("buffer rejected write")
        self.writes.append(data)


@pytest.fixture
def native():
    receiver = denonavr.DenonAVR("192.0.2.1")
    api = receiver.soundmode._device.telnet_api
    transport = FakeTransport()
    protocol = DenonAVRTelnetProtocol(api._process_event, lambda: None)
    protocol.connection_made(transport)
    api._protocol = protocol
    api._connection_enabled = True
    api._send_confirmation_timeout = .001
    return receiver, api, protocol, transport


async def test_changed_external_state_is_rechecked_inside_native_queue(native):
    """State can change after caller validation while the SDK waits for its lock."""
    receiver, api, _, transport = native
    current = {"item": "Music", "revision": 0}
    original = current.copy()
    pending = []

    async def pre_dispatch():
        assert api._send_lock.locked()
        return current == original

    def on_dispatched():
        pending.append("Off")

    assert current == original
    await api._send_lock.acquire()
    task = asyncio.create_task(receiver.soundmode.async_dialog_enhancer(
        "Off", pre_dispatch=pre_dispatch, on_dispatched=on_dispatched,
    ))
    await asyncio.sleep(0)
    assert not task.done()
    current["item"] = "Interview"
    assert current["revision"] == original["revision"]
    api._send_lock.release()
    await task
    assert (transport.writes, pending) == ([], [])
    assert api._send_confirmation_command == ""


async def test_valid_guard_submits_then_notifies_exactly_once_before_confirmation(native):
    receiver, api, protocol, transport = native
    events = []

    async def pre_dispatch():
        assert api._send_lock.locked()
        events.append("guard")
        return True

    def on_dispatched():
        assert transport.writes == [b"PSDEH OFF\r"]
        assert not api._send_confirmation_event.is_set()
        events.append("submitted")
        asyncio.get_running_loop().call_soon(protocol.data_received, b"PSDEH OFF\r")

    assert await receiver.soundmode.async_dialog_enhancer(
        "Off", pre_dispatch=pre_dispatch, on_dispatched=on_dispatched,
    ) is None
    assert events == ["guard", "submitted"]
    assert api._send_confirmation_event.is_set()
    assert api._send_confirmation_command == ""


async def test_connection_is_rechecked_after_async_preflight(native):
    _, api, _, transport = native
    called = []

    async def pre_dispatch():
        await asyncio.sleep(0)
        transport.closing = True
        return True

    with pytest.raises(AvrProcessingError):
        await api.async_send_commands("PSDEH OFF", pre_dispatch=pre_dispatch,
                                      on_dispatched=lambda: called.append(True))
    assert not called and not transport.writes and api._send_confirmation_command == ""


@pytest.mark.parametrize("missing", [True, False])
def test_native_protocol_honestly_reports_no_transport_submission(native, missing):
    _, _, protocol, transport = native
    if missing:
        protocol.transport = None
    else:
        transport.closing = True
    assert protocol.write("PSDEH OFF\r") is False
    assert not transport.writes


async def test_guarded_noop_transport_receipt_never_claims_dispatch(native, monkeypatch):
    _, api, _protocol, transport = native
    called = []
    # The API sees healthy, then the actual protocol sees a closing transport.
    monkeypatch.setattr(transport, "is_closing", MagicMock(side_effect=[False, True]))
    with pytest.raises(AvrProcessingError, match="Transport did not accept"):
        await api.async_send_commands("PSDEH OFF", on_dispatched=lambda: called.append(True))
    assert not called and not transport.writes and api._send_confirmation_command == ""


async def test_sync_write_failure_never_notifies_and_cleans_confirmation(native):
    _, api, _, transport = native
    transport.fail = True
    called = []
    with pytest.raises(OSError, match="buffer rejected"):
        await api.async_send_commands("PSDEH OFF", on_dispatched=lambda: called.append(True))
    assert not called and not transport.writes and api._send_confirmation_command == ""


async def test_on_dispatched_exception_is_sent_but_observer_failed_not_a_veto(native):
    _, api, _, transport = native

    def on_dispatched():
        raise RuntimeError("observer failed after buffer submission")

    with pytest.raises(RuntimeError, match="observer failed"):
        await api.async_send_commands("PSDEH OFF", on_dispatched=on_dispatched)
    assert transport.writes == [b"PSDEH OFF\r"] and api._send_confirmation_command == ""


async def test_cancellation_during_guard_has_no_submission_or_phantom_confirmation(native):
    _, api, _, transport = native
    entered = asyncio.Event()
    called = []

    async def pre_dispatch():
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(api.async_send_commands(
        "PSDEH OFF", pre_dispatch=pre_dispatch, on_dispatched=lambda: called.append(True),
    ))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not called and not transport.writes and api._send_confirmation_command == ""
    assert not api._send_lock.locked()


@pytest.mark.parametrize("hook", ["pre_dispatch", "on_dispatched"])
async def test_guarded_soundmode_never_uses_http_fallback(native, monkeypatch, hook):
    receiver, api, _, transport = native
    api._connection_enabled = False
    http = AsyncMock()
    monkeypatch.setattr(receiver.soundmode._device.api, "async_get_command", http)
    option = AsyncMock(return_value=True) if hook == "pre_dispatch" else MagicMock()
    with pytest.raises(AvrProcessingError, match="requires Telnet"):
        await receiver.soundmode.async_dialog_enhancer("Off", **{hook: option})
    option.assert_not_called()
    http.assert_not_awaited()
    assert not transport.writes


async def test_unguarded_manual_http_fallback_and_public_none_return_unchanged(native, monkeypatch):
    receiver, api, _, transport = native
    api._connection_enabled = False
    http = AsyncMock()
    monkeypatch.setattr(receiver.soundmode._device.api, "async_get_command", http)
    assert await receiver.soundmode.async_dialog_enhancer("Off") is None
    http.assert_awaited_once()
    assert not transport.writes


async def test_unguarded_native_public_return_and_transport_write_unchanged(native):
    receiver, api, _, transport = native
    assert await api.async_send_commands("PSDEH OFF", skip_confirmation=True) is None
    assert await receiver.soundmode.async_dialog_enhancer("Medium") is None
    assert transport.writes == [b"PSDEH OFF\r", b"PSDEH MED\r"]


async def test_late_native_confirmation_only_owns_commands_actually_submitted(native):
    _, api, protocol, transport = native
    pending, observed = [], []
    api.register_callback("PS", lambda zone, event, parameter: observed.append((parameter, pending.copy())))
    await api.async_send_commands("PSDEH OFF", confirmation_timeout=.001,
                                  on_dispatched=lambda: pending.append("Off"))
    async def veto():
        return False
    await api.async_send_commands("PSDEH MED", pre_dispatch=veto,
                                  on_dispatched=lambda: pending.append("Medium"))
    assert not api._send_confirmation_event.is_set()
    protocol.data_received(b"PSDEH OFF\r")
    assert transport.writes == [b"PSDEH OFF\r"]
    assert observed == [("DEH OFF", ["Off"])]
    assert api._send_confirmation_command == ""


async def test_equal_native_confirmation_during_sdk_wait_can_veto_duplicate(native):
    receiver, api, protocol, transport = native
    confirmed = []
    notified = []
    api.register_callback("PS", lambda zone, event, parameter: confirmed.append(parameter))

    async def pre_dispatch():
        assert api._send_lock.locked()
        return not confirmed or confirmed[-1] != "DEH OFF"

    await api._send_lock.acquire()
    task = asyncio.create_task(receiver.soundmode.async_dialog_enhancer(
        "Off", pre_dispatch=pre_dispatch, on_dispatched=lambda: notified.append(True),
    ))
    await asyncio.sleep(0)
    protocol.data_received(b"PSDEH OFF\r")
    api._send_lock.release()
    await task
    assert confirmed == ["DEH OFF"] and not notified and not transport.writes


@pytest.mark.parametrize("changed", ["manual_generation", "source", "power"])
async def test_latest_route_or_manual_intent_inside_queue_vetoes_before_wire(native, changed):
    receiver, api, _, transport = native
    intent = {"manual_generation": 0, "source": "atv", "power": True}
    original = intent.copy()
    notified = []

    async def pre_dispatch():
        return intent == original

    await api._send_lock.acquire()
    task = asyncio.create_task(receiver.soundmode.async_dialog_enhancer(
        "Off", pre_dispatch=pre_dispatch, on_dispatched=lambda: notified.append(True),
    ))
    await asyncio.sleep(0)
    intent[changed] = None
    api._send_lock.release()
    await task
    assert not notified and not transport.writes and api._send_confirmation_command == ""


async def test_batch_hooks_evaluate_each_command_and_veto_is_not_transactional(native):
    _, api, _, transport = native
    pre_dispatch = AsyncMock(side_effect=[False, True])
    notified = []
    assert await api.async_send_commands(
        "PSDEH OFF", "PSDEH MED", skip_confirmation=True, pre_dispatch=pre_dispatch,
        on_dispatched=lambda: notified.append(transport.writes[-1]),
    ) is None
    assert pre_dispatch.await_count == 2
    assert transport.writes == notified == [b"PSDEH MED\r"]


@pytest.mark.parametrize("with_hooks", [False, True])
async def test_invalid_dialogue_level_rejected_before_any_transport_or_hook(native, with_hooks):
    receiver, api, _, transport = native
    pre_dispatch, on_dispatched = AsyncMock(return_value=True), MagicMock()
    options = {"pre_dispatch": pre_dispatch, "on_dispatched": on_dispatched} if with_hooks else {}
    with pytest.raises(AvrCommandError, match="not a valid dialog enhancer level"):
        await receiver.soundmode.async_dialog_enhancer("Maximum", **options)
    pre_dispatch.assert_not_awaited()
    on_dispatched.assert_not_called()
    assert not transport.writes and api._send_confirmation_command == ""


async def test_empty_batch_does_not_invoke_callbacks_or_write(native):
    _, api, _, transport = native
    pre_dispatch, on_dispatched = AsyncMock(return_value=True), MagicMock()
    assert await api.async_send_commands(pre_dispatch=pre_dispatch, on_dispatched=on_dispatched) is None
    pre_dispatch.assert_not_awaited()
    on_dispatched.assert_not_called()
    assert not transport.writes and api._send_confirmation_command == ""


@pytest.mark.parametrize("command,unrelated,reply", [
    ("PSTRE ?", "PSBAS 47", "PSTRE 46"),
    ("PSBAS ?", "PSTONE CTRL ON", "PSBAS 47"),
    ("PSTONE CTRL ?", "PSDEH MED", "PSTONE CTRL ON"),
    ("PSDEH ?", "PSMULTEQ:AUDYSSEY", "PSDEH MED"),
    ("PSMULTEQ: ?", "PSDYNEQ OFF", "PSMULTEQ:FLAT"),
    ("PSDEL ?", "PSDELAY 10", "PSDEL 05"),
    ("PSSWL ?", "PSSWR ON", "PSSWL1 50"),
    ("PSSWL2 50", "PSSWL1 50", "PSSWL2 50"),
    ("PSDEH OFF", "PSBAS 47", "PSDEH OFF"),
])
async def test_sound_parameter_confirmation_waits_for_its_own_reply(
    native, command, unrelated, reply,
):
    """Different PS parameters can arrive interleaved during an input change."""
    _, api, protocol, _ = native

    def dispatched():
        protocol.data_received((unrelated + "\r").encode())
        assert not api._send_confirmation_event.is_set()
        protocol.data_received((reply + "\r").encode())
        assert api._send_confirmation_event.is_set()

    await api.async_send_commands(command, on_dispatched=dispatched)
