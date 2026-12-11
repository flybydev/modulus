# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import faulthandler
import ipaddress
import os
import socket

import pytest
from hypothesis import settings

settings.register_profile("dev", max_examples=200, deadline=None)
settings.register_profile("ci", derandomize=True, deadline=None)
if _profile := os.environ.get("HYPOTHESIS_PROFILE"):
    settings.load_profile(_profile)


def _is_local_address(sock, address) -> bool:
    """Allow Unix domain sockets and loopback IPv4/IPv6 addresses (for local test servers)."""
    if sock.family == getattr(socket, "AF_UNIX", -1):
        return True
    if isinstance(address, tuple) and address:
        host = address[0]
        if host in ("localhost", ""):
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False
    return False


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Tests must not open outbound network connections; loopback and Unix sockets are allowed."""
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guarded_connect(self, address):
        if not _is_local_address(self, address):
            raise RuntimeError(
                f"Tests must not make network connections (attempted {address!r}); "
                "use a fake or a local loopback server."
            )
        return real_connect(self, address)

    def guarded_connect_ex(self, address):
        if not _is_local_address(self, address):
            raise RuntimeError(
                f"Tests must not make network connections (attempted {address!r}); "
                "use a fake or a local loopback server."
            )
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)


@pytest.fixture(autouse=True)
def runs_in_a_temporary_folder(tmp_path_factory, monkeypatch):
    """Run and session files go to a temporary folder, not the folder the tests run in."""
    from modulus.core import runs, sessions
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path_factory.mktemp("runs"))
    monkeypatch.setattr(sessions, "SESSIONS", tmp_path_factory.mktemp("sessions"))


@pytest.fixture(autouse=True)
def a_google_cloud_project(monkeypatch, tmp_path_factory):
    """The home template uses Vertex AI, which needs a project; tests don't depend on this machine's gcloud setup."""
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path_factory.mktemp("gcloud")))


@pytest.fixture(autouse=True)
def clean_modulus_cwd(monkeypatch):
    """Tests must not inherit MODULUS_CWD from a parent `modulus` process."""
    monkeypatch.delenv("MODULUS_CWD", raising=False)


@pytest.fixture(autouse=True)
def isolated_modulus_home(tmp_path_factory, monkeypatch):
    """Isolate MODULUS_HOME so tests never read or write the developer's real ~/.modulus."""
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path_factory.mktemp("modulus_home")))


@pytest.fixture(autouse=True)
def strict_invariants(monkeypatch):
    """Every test runs with runtime invariants in strict mode."""
    from modulus.core.invariants import reset_warnings

    monkeypatch.setenv("MODULUS_STRICT", "1")
    reset_warnings()


@pytest.fixture(autouse=True)
def no_os_notifications(monkeypatch):
    """Tests must never invoke osascript or rex to send real desktop notifications."""
    from modulus.core.resources import notify

    def _noop_deliver(title, subtitle, text, urgency="normal", *, reports=None):
        if reports is not None:
            state = "blocked" if urgency == "high" else "done"
            kind = "question" if urgency == "high" else None
            try:
                reports.status(state, text, kind=kind, force=True)
            except Exception:
                pass
            return "osc"
        return "fake"

    monkeypatch.setattr(notify, "deliver_notification", _noop_deliver)


@pytest.fixture(autouse=True)
def dump_tracebacks_on_hang():
    """Backstop for any test that hangs: dump all thread stacks after 120s."""
    faulthandler.dump_traceback_later(120)
    try:
        yield
    finally:
        faulthandler.cancel_dump_traceback_later()
