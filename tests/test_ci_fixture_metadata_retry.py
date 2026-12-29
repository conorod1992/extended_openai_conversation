"""Fixture metadata tolerates bounded transport failures without changing selection."""

from io import BytesIO
import json
import ssl
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest

from ci import resolve_ha_test_plugin as resolver


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("failures", [0, 1, 2])
@pytest.mark.parametrize("error_type", [TimeoutError, ConnectionResetError, ssl.SSLEOFError])
def test_metadata_recovers_from_bounded_transport_timeouts(
    monkeypatch, wrapped, failures, error_type
):
    error = error_type("Transient TLS transport failure")
    if isinstance(error, ssl.SSLEOFError):
        error.reason = "UNEXPECTED_EOF_WHILE_READING"
    if wrapped:
        error = URLError(error)
    metadata = {"info": {"requires_dist": ["homeassistant==2026.11.0"]}}
    response = BytesIO(json.dumps(metadata).encode())
    opening = Mock(side_effect=[*[error] * failures, response])
    sleeping = Mock()
    monkeypatch.setattr(resolver, "urlopen", opening)
    monkeypatch.setattr(resolver, "sleep", sleeping)
    assert resolver._get_json("https://pypi.org/test/json") == metadata
    assert opening.call_count == failures + 1
    assert [call.args for call in sleeping.call_args_list] == [
        (attempt,) for attempt in range(1, failures + 1)
    ]
    assert all(
        call.kwargs == {"timeout": 20, "context": resolver._TLS_CONTEXT}
        for call in opening.call_args_list
    )
    assert resolver._TLS_CONTEXT.verify_mode == ssl.CERT_REQUIRED
    assert resolver._TLS_CONTEXT.check_hostname is True
    assert all(
        call.args[0].full_url == "https://pypi.org/test/json"
        for call in opening.call_args_list
    )
    assert response.closed


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("error_type", [TimeoutError, ConnectionResetError, ssl.SSLEOFError])
def test_metadata_timeout_exhaustion_propagates_the_original_failure(
    monkeypatch, wrapped, error_type
):
    error = error_type("Transient TLS transport failure")
    if isinstance(error, ssl.SSLEOFError):
        error.reason = "UNEXPECTED_EOF_WHILE_READING"
    if wrapped:
        error = URLError(error)
    opening, sleeping = Mock(side_effect=error), Mock()
    monkeypatch.setattr(resolver, "urlopen", opening)
    monkeypatch.setattr(resolver, "sleep", sleeping)
    with pytest.raises(type(error)) as caught:
        resolver._get_json("https://pypi.org/test/json")
    assert caught.value is error
    assert opening.call_count == 3
    assert [call.args for call in sleeping.call_args_list] == [(1,), (2,)]


@pytest.mark.parametrize(
    "error",
    [
        HTTPError("https://pypi.org/test/json", 404, "Not found", {}, None),
        URLError("unclassified transport failure"),
        URLError(ssl.SSLCertVerificationError("invalid certificate")),
        json.JSONDecodeError("Invalid metadata", "", 0),
    ],
)
def test_metadata_does_not_retry_other_failures(monkeypatch, error):
    opening, sleeping = Mock(side_effect=error), Mock()
    monkeypatch.setattr(resolver, "urlopen", opening)
    monkeypatch.setattr(resolver, "sleep", sleeping)
    with pytest.raises(type(error)) as caught:
        resolver._get_json("https://pypi.org/test/json")
    assert caught.value is error
    opening.assert_called_once()
    sleeping.assert_not_called()


@pytest.mark.parametrize("code", [408, 429, 500, 502, 503, 504])
def test_retry_after_on_transient_metadata(monkeypatch, code):
    error = HTTPError("https://example.test", code, "", {"Retry-After": "9"}, None)
    opening = Mock(side_effect=[error, BytesIO(b"{}")])
    sleeping = Mock()
    monkeypatch.setattr(resolver, "urlopen", opening)
    monkeypatch.setattr(resolver, "sleep", sleeping)
    assert resolver._get_json("https://example.test") == {}
    sleeping.assert_called_once_with(9)


@pytest.mark.parametrize("value", ["120", "invalid", "Fri, 01 Jan 2100 00:00:00 GMT"])
def test_never_retry_early_or_wait_indefinitely(value):
    error = HTTPError("https://example.test", 429, "", {"Retry-After": value}, None)
    assert resolver.retry_delay(error, 1) is None


def test_network_outage_only_signals_terminal_failure(monkeypatch, tmp_path, capsys):
    import errno

    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(resolver, "sleep", Mock())
    error = URLError(OSError(errno.ENETUNREACH, "Network is unreachable"))
    opening = Mock(side_effect=[error, BytesIO(b'{"info":{"version":"2026.12.3"}}')])
    monkeypatch.setattr(resolver, "urlopen", opening)
    monkeypatch.setattr(resolver.sys, "argv", ["resolver", "--stable-version"])
    assert resolver.main() == 0
    assert capsys.readouterr().out == "2026.12.3\n"
    assert not output.exists()
    resolver.report_read_failure(URLError(ssl.SSLCertVerificationError()))
    assert not output.exists()
    resolver.report_read_failure(error)
    assert output.read_text() == "transient_read=true\n"
