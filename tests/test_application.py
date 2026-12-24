import json
import math

import pytest

from host_app.communication.mock_serial import MockSerialBackend
from host_app.core.application import HostApplication
from host_app.core.config import SerialConfig
from host_app.core.errors import (
    CommunicationError,
    DisconnectedError,
    InvalidCommandError,
    LineTooLongError,
    ProtocolDecodeError,
)
from host_app.models.connection import ConnectionState
from host_app.models.message import MessageDirection
from host_app.protocol.command import parse_command


def test_application_connect_send_receive_disconnect() -> None:
    backend = MockSerialBackend()
    app = HostApplication(backend)

    assert app.available_ports()[0].port == "MOCK0"
    app.connect(SerialConfig("MOCK0", max_line_bytes=32))
    assert app.state == ConnectionState.CONNECTED

    tx = app.send_command("set mode 2")
    assert tx.direction == MessageDirection.TX
    assert backend.sent_data == (b"set mode 2\r\n",)

    backend.queue_receive(b"ready\nvalue=2\r\n")
    messages = app.poll()
    assert [item.text for item in messages] == ["ready", "value=2"]
    assert all(item.direction == MessageDirection.RX for item in messages)
    assert len(app.messages) == 3

    app.disconnect()
    assert app.state == ConnectionState.DISCONNECTED
    assert not backend.is_open


def test_transcript_jsonl_preserves_direction_and_unicode() -> None:
    backend = MockSerialBackend()
    app = HostApplication(backend)
    assert app.transcript_jsonl() == ""
    app.connect(SerialConfig("MOCK0"))
    app.send_command("status")
    backend.queue_receive("温度=20\r值\n".encode())
    app.poll()

    lines = app.transcript_jsonl().splitlines()
    assert [json.loads(line) for line in lines] == [
        {"direction": "tx", "text": "status"},
        {"direction": "rx", "text": "温度=20\r值"},
    ]


def test_application_preserves_quoted_arguments_on_wire() -> None:
    backend = MockSerialBackend()
    app = HostApplication(backend)
    app.connect(SerialConfig("MOCK0"))
    app.send_command('set label "motor one"')

    wire = backend.sent_data[0].decode("utf-8").removesuffix("\r\n")
    assert parse_command(wire).arguments == ("label", "motor one")


def test_embedded_nul_command_is_not_sent() -> None:
    backend = MockSerialBackend()
    app = HostApplication(backend)
    app.connect(SerialConfig("MOCK0"))

    with pytest.raises(InvalidCommandError, match="NUL"):
        app.send_command('set label "motor\x00one"')

    assert backend.sent_data == ()
    assert app.messages == []
    assert app.state == ConnectionState.CONNECTED


def test_timeout_is_nonfatal() -> None:
    backend = MockSerialBackend()
    app = HostApplication(backend)
    app.connect(SerialConfig("MOCK0"))
    backend.simulate_timeout()

    assert app.poll() == []
    assert app.state == ConnectionState.CONNECTED


def test_open_and_disconnect_failures_propagate_to_error_state() -> None:
    backend = MockSerialBackend(fail_on_open="permission denied")
    app = HostApplication(backend)

    with pytest.raises(CommunicationError):
        app.connect(SerialConfig("MOCK0"))
    assert app.state == ConnectionState.ERROR
    assert app.connection.last_error == "permission denied"

    app.disconnect()
    assert app.state == ConnectionState.DISCONNECTED


def test_runtime_disconnect_enters_error_state() -> None:
    backend = MockSerialBackend()
    app = HostApplication(backend)
    app.connect(SerialConfig("MOCK0"))
    backend.simulate_disconnect()

    with pytest.raises(DisconnectedError):
        app.poll()
    assert app.state == ConnectionState.ERROR


def test_decode_failure_enters_error_state() -> None:
    backend = MockSerialBackend()
    app = HostApplication(backend)
    app.connect(SerialConfig("MOCK0", encoding="utf-8"))
    backend.queue_receive(b"\xff\n")

    with pytest.raises(ProtocolDecodeError):
        app.poll()
    assert app.state == ConnectionState.ERROR


def test_application_reconnects_after_runtime_disconnect() -> None:
    backend = MockSerialBackend()
    app = HostApplication(backend)
    config = SerialConfig("MOCK0")
    app.connect(config)
    backend.queue_receive(b"stale-partial")
    assert app.poll() == []

    backend.simulate_disconnect()
    with pytest.raises(DisconnectedError):
        app.poll()
    assert app.state == ConnectionState.ERROR

    app.connect(config)
    backend.queue_receive(b"fresh\n")
    assert [message.text for message in app.poll()] == ["fresh"]
    assert app.state == ConnectionState.CONNECTED


def test_connected_operations_are_guarded() -> None:
    app = HostApplication(MockSerialBackend())

    with pytest.raises(DisconnectedError):
        app.send_command("status")
    with pytest.raises(DisconnectedError):
        app.poll()


def test_close_failure_is_recoverable() -> None:
    class CloseFailsOnce(MockSerialBackend):
        failures = 1

        def close(self) -> None:
            super().close()
            if self.failures:
                self.failures -= 1
                raise CommunicationError("device vanished during close")

    backend = CloseFailsOnce()
    app = HostApplication(backend)
    app.connect(SerialConfig("MOCK0"))
    with pytest.raises(CommunicationError, match="vanished"):
        app.disconnect()
    assert app.state == ConnectionState.DISCONNECTED
    app.connect(SerialConfig("MOCK0"))
    assert app.state == ConnectionState.CONNECTED
    app.disconnect()


def test_close_failure_with_open_backend_keeps_error_state_until_retry() -> None:
    class CloseFailsOpenOnce(MockSerialBackend):
        failures = 1

        def close(self) -> None:
            if self.failures:
                self.failures -= 1
                raise CommunicationError("port remains open")
            super().close()

    backend = CloseFailsOpenOnce()
    app = HostApplication(backend)
    app.connect(SerialConfig("MOCK0"))
    with pytest.raises(CommunicationError, match="port remains open"):
        app.disconnect()
    assert backend.is_open
    assert app.state == ConnectionState.ERROR
    with pytest.raises(DisconnectedError):
        app.send_command("status")
    assert backend.sent_data == ()

    app.disconnect()
    assert app.state == ConnectionState.DISCONNECTED
    assert not backend.is_open


def test_close_that_returns_without_closing_reports_error() -> None:
    class CloseDoesNotClose(MockSerialBackend):
        def close(self) -> None:
            pass

    backend = CloseDoesNotClose()
    app = HostApplication(backend)
    app.connect(SerialConfig("MOCK0"))
    with pytest.raises(CommunicationError, match="closed state"):
        app.disconnect()
    assert app.state == ConnectionState.ERROR
    assert backend.is_open


@pytest.mark.parametrize("payload", [b"ok\n12345\n", b"ok\n\xff\n", b"12345\nok\n"])
def test_poll_saves_completed_lines_before_protocol_failure(payload: bytes) -> None:
    backend = MockSerialBackend()
    app = HostApplication(backend)
    app.connect(SerialConfig("MOCK0", max_line_bytes=4))
    backend.queue_receive(payload)
    with pytest.raises((ProtocolDecodeError, LineTooLongError)) as caught:
        app.poll()
    assert caught.value.completed_lines == ["ok"]
    assert [message.text for message in app.messages] == ["ok"]
    assert app.state == ConnectionState.ERROR
    app.disconnect()
    app.connect(SerialConfig("MOCK0", max_line_bytes=4))
    backend.queue_receive(b"new\n")
    assert [message.text for message in app.poll()] == ["new"]


def test_poll_saves_multiple_valid_lines_across_multiple_errors() -> None:
    backend = MockSerialBackend()
    app = HostApplication(backend)
    app.connect(SerialConfig("MOCK0", max_line_bytes=4))
    backend.queue_receive(b"a\n12345\nb\n\xff\nc\n")
    with pytest.raises(LineTooLongError) as caught:
        app.poll()
    assert len(caught.value.frame_errors) == 2
    assert [message.text for message in app.messages] == ["a", "b", "c"]


@pytest.mark.parametrize(
    "changes",
    [
        {"port": ""},
        {"port": "MOCK0", "baudrate": 0},
        {"port": "MOCK0", "encoding": ""},
        {"port": "MOCK0", "encoding": "not-a-real-codec"},
        {"port": "MOCK0", "line_ending": "x"},
        {"port": "MOCK0", "read_size": 0},
        {"port": "MOCK0", "read_timeout": -1},
        {"port": "MOCK0", "max_line_bytes": 0},
    ],
)
def test_serial_config_validation(changes: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        SerialConfig(**changes)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("baudrate", math.nan),
        ("baudrate", math.inf),
        ("baudrate", 1.5),
        ("baudrate", True),
        ("read_size", math.nan),
        ("read_size", math.inf),
        ("read_size", 1.5),
        ("read_size", True),
        ("max_line_bytes", math.nan),
        ("max_line_bytes", math.inf),
        ("max_line_bytes", 1.5),
        ("max_line_bytes", True),
        ("read_timeout", math.nan),
        ("read_timeout", math.inf),
        ("read_timeout", -math.inf),
        ("read_timeout", True),
    ],
)
def test_serial_config_rejects_nonfinite_or_nonintegral_limits(
    field: str, value: object
) -> None:
    with pytest.raises(ValueError):
        SerialConfig("MOCK0", **{field: value})  # type: ignore[arg-type]


def test_serial_config_accepts_finite_boundaries() -> None:
    config = SerialConfig("MOCK0", baudrate=1, read_size=1, max_line_bytes=1,
                          read_timeout=0)
    assert config.read_timeout == 0


def test_open_must_change_backend_state() -> None:
    class SilentOpen(MockSerialBackend):
        def open(self, config: SerialConfig) -> None:
            pass

    app = HostApplication(SilentOpen())
    with pytest.raises(CommunicationError, match="did not enter the open state"):
        app.connect(SerialConfig("MOCK0"))
    assert app.state == ConnectionState.ERROR
    assert not app.backend.is_open
    app.disconnect()
    assert app.state == ConnectionState.DISCONNECTED


@pytest.mark.parametrize("short_count", [0, 3, 7])
def test_short_write_never_records_a_completed_command(short_count: int) -> None:
    class ShortWrite(MockSerialBackend):
        def write(self, payload: bytes) -> int:
            assert payload == b"status\r\n"
            return short_count

    app = HostApplication(ShortWrite())
    app.connect(SerialConfig("MOCK0"))
    with pytest.raises(CommunicationError, match=f"expected 8 bytes, wrote {short_count}"):
        app.send_command("status")
    assert app.state == ConnectionState.ERROR
    assert app.transcript_jsonl() == ""
    app.disconnect()
    assert not app.backend.is_open


def test_empty_read_keeps_the_partial_frame_and_connection() -> None:
    class IdleRead(MockSerialBackend):
        idle = False

        def read(self, max_bytes: int, timeout: float) -> bytes:
            return b"" if self.idle else super().read(max_bytes, timeout)

    backend = IdleRead()
    app = HostApplication(backend)
    app.connect(SerialConfig("MOCK0"))
    backend.queue_receive(b"par")
    assert app.poll() == []
    backend.idle = True
    assert app.poll() == []
    assert app.state == ConnectionState.CONNECTED
    assert not app.messages
    backend.idle = False
    backend.queue_receive(b"tial\n")
    assert [message.text for message in app.poll()] == ["partial"]
    app.disconnect()
