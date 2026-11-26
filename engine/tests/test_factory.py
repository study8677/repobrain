import pytest

from repobrain_engine.sandbox.factory import get_sandbox
from repobrain_engine.sandbox.local import LocalSandbox
from repobrain_engine.sandbox.microsandbox_exec import MicrosandboxSandbox


def test_factory_default_local(monkeypatch):
    monkeypatch.delenv("SANDBOX_TYPE", raising=False)
    s = get_sandbox()
    assert isinstance(s, LocalSandbox)


def test_factory_microsandbox_resolution(monkeypatch):
    monkeypatch.setenv("SANDBOX_TYPE", "microsandbox")
    s = get_sandbox()
    assert isinstance(s, MicrosandboxSandbox)


@pytest.mark.parametrize("mode", ["", "   ", "docker", "e2b", "unknown"])
def test_factory_unsupported_runtime_raises_explicitly(monkeypatch, mode):
    monkeypatch.setenv("SANDBOX_TYPE", mode)
    with pytest.raises(ValueError, match="Unsupported SANDBOX_TYPE="):
        get_sandbox()
