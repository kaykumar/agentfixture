"""Component discovery through entry points, including broken third-party packages."""

import pytest

import agentfixture.registry as registry
from agentfixture.components import Teams


class _Dist:
    metadata = {"Name": "agentfixture-thirdparty"}


class _EP:
    def __init__(self, name, value, obj=None, error=None, dist=_Dist()):
        self.name, self.value, self._obj, self._error, self.dist = name, value, obj, error, dist

    def load(self):
        if self._error:
            raise self._error
        return self._obj


class _WithSummary:
    summary = "Explicit summary"


def fake_entry_points(monkeypatch, eps):
    monkeypatch.setattr(registry, "entry_points", lambda group: eps if group == registry.GROUP else [])


def test_builtin_lookup():
    assert registry.get("teams") is Teams
    with pytest.raises(LookupError, match="agentfixture components"):
        registry.get("does_not_exist")


def test_discover_handles_broken_and_anonymous_packages(monkeypatch):
    fake_entry_points(monkeypatch, [
        _EP("zeta", "z:Z", error=ImportError("missing dependency")),
        _EP("alpha", "a:A", obj=_WithSummary, dist=None),
        _EP("mid", "m:M", obj=Teams),
    ])
    infos = registry.discover()
    assert [i.name for i in infos] == ["alpha", "mid", "zeta"]
    alpha, mid, zeta = infos
    assert alpha.package == "?" and alpha.summary == "Explicit summary"
    assert mid.package == "agentfixture-thirdparty" and mid.summary.startswith("Microsoft Teams-style chat")
    assert zeta.loaded is None and "missing dependency" in zeta.error
    assert [i.loaded for i in registry.discover(load=False)] == [None, None, None]
    with pytest.raises(ImportError, match="failed to load"):
        registry.get("zeta")
    assert registry.get("alpha") is _WithSummary
