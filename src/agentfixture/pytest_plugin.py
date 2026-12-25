"""pytest plugin, loaded automatically once agentfixture is installed (the ``pytest11`` entry point).

    def test_refund_policy(run):                       # a live run of ./agentfixture.yaml, started and stopped
        my_agent(tools=run.tools("anthropic"))
        assert run["payments"].refunds.count() == 0

* Fixtures: ``run`` (a started run, one per test) and ``agentfixture_env`` (the ``Env`` it comes from).
* Config: ``--agentfixture-config``, else the ``agentfixture_config`` ini option, else ``agentfixture.yaml``
  (``.yml``, ``.json``) in the rootdir.
* Profile: ``--agentfixture-profile``, else ``$AGENTFIXTURE_PROFILE``, else the ``agentfixture_profile`` ini option.
* Seed: ``--agentfixture-seed``, else 0 (a scenario's own seed for scenarios).
* Per test, module or class: ``@pytest.mark.agentfixture(seed=..., profile=..., config=..., scenario=...)``;
  ``scenario=`` builds the env from a scenario file instead of the config.
* A failing test gets the run's report in its output. ``--agentfixture-save DIR`` writes every run as JSON Lines.

Nothing is read or built until a test asks for one of the fixtures, and this module imports nothing from the
environment, scenarios or frameworks at load time. ``-p no:agentfixture`` turns the plugin off.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import pytest

CONFIG_NAMES = ("agentfixture.yaml", "agentfixture.yml", "agentfixture.json")
MARKER_KEYS = ("config", "profile", "seed", "scenario")

_RUN = pytest.StashKey[Any]()
_FAILED = pytest.StashKey[bool]()
_ENVS = pytest.StashKey[dict]()


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("agentfixture", "agentfixture virtual worlds")
    group.addoption("--agentfixture-config", metavar="PATH", default=None,
                    help="agentfixture.yaml (or .json) for the run fixture. Default: agentfixture.yaml in the rootdir.")
    group.addoption("--agentfixture-profile", metavar="NAME", default=None,
                    help="Profile to run (default: $AGENTFIXTURE_PROFILE, else the ini option, else 'test').")
    group.addoption("--agentfixture-seed", metavar="N", type=int, default=None, help="Seed for every run (default 0).")
    group.addoption("--agentfixture-save", metavar="DIR", default=None,
                    help="Write each test's run to DIR as JSON Lines (for CI artifacts or replay).")
    parser.addini("agentfixture_config", "agentfixture.yaml (or .json) for the run fixture, relative to the ini file.")
    parser.addini("agentfixture_profile", "agentfixture profile for the run fixture.")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "agentfixture(config=None, profile=None, seed=None, scenario=None): settings for the agentfixture run fixture.",
    )


def _settings(request: pytest.FixtureRequest) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for mark in reversed(list(request.node.iter_markers("agentfixture"))):  # the closest marker wins
        unknown = set(mark.kwargs) - set(MARKER_KEYS)
        if mark.args or unknown:
            pytest.fail(f"@pytest.mark.agentfixture takes keyword arguments {', '.join(MARKER_KEYS)}; "
                        f"got {list(mark.args) + sorted(unknown)}", pytrace=False)
        out.update(mark.kwargs)
    return out


def _resolve(path: str | os.PathLike[str], *bases: Path) -> Path:
    p = Path(path).expanduser()
    if p.is_absolute():
        return p
    for base in bases:
        if (base / p).exists():
            return (base / p).resolve()
    return (bases[0] / p).resolve()


def _config_path(request: pytest.FixtureRequest, marked: Any) -> Path:
    config = request.config
    here = Path(str(request.node.path)).parent if getattr(request.node, "path", None) else config.rootpath
    if marked:
        return _resolve(marked, here, config.rootpath)
    opt = config.getoption("agentfixture_config")
    if opt:
        return _resolve(opt, Path(config.invocation_params.dir))
    ini = config.getini("agentfixture_config")
    if ini:
        return _resolve(ini, config.inipath.parent if config.inipath else config.rootpath)
    for name in CONFIG_NAMES:
        if (config.rootpath / name).is_file():
            return config.rootpath / name
    pytest.fail(
        "The agentfixture `run` fixture needs an environment: add agentfixture.yaml to the project root "
        f"({config.rootpath}), pass --agentfixture-config PATH, set `agentfixture_config` in your pytest ini "
        "options, or mark the test with @pytest.mark.agentfixture(config=...) or (scenario=...).",
        pytrace=False,
    )


def _profile(request: pytest.FixtureRequest, marked: Any) -> str | None:
    from agentfixture.profiles import PROFILE_ENV_VAR

    config = request.config
    return (marked or config.getoption("agentfixture_profile") or os.environ.get(PROFILE_ENV_VAR)
            or config.getini("agentfixture_profile") or None)


@pytest.fixture
def agentfixture_env(request: pytest.FixtureRequest) -> Any:
    """The ``Env`` for this test: from the scenario or config the options and markers point to."""
    from agentfixture import Env

    settings = _settings(request)
    cache = request.config.stash.setdefault(_ENVS, {})
    if settings.get("scenario"):
        here = Path(str(request.node.path)).parent
        path = _resolve(settings["scenario"], here, request.config.rootpath)
        key: tuple[Any, ...] = ("scenario", str(path))
        if key not in cache:
            cache[key] = Env.from_scenario(path)
        return cache[key]
    path = _config_path(request, settings.get("config"))
    profile = _profile(request, settings.get("profile"))
    key = ("config", str(path), profile)
    if key not in cache:
        cache[key] = Env.from_config(path, profile=profile)
    return cache[key]


@pytest.fixture
def run(request: pytest.FixtureRequest, agentfixture_env: Any) -> Any:
    """A live run of ``agentfixture_env``, started before the test and stopped after it."""
    seed = _settings(request).get("seed")
    if seed is None:
        seed = request.config.getoption("agentfixture_seed")
    live = agentfixture_env.run() if seed is None else agentfixture_env.run(seed=int(seed))
    live.start()
    request.node.stash[_RUN] = live
    try:
        yield live
    finally:
        live.stop()
        save = request.config.getoption("agentfixture_save")
        if save:
            folder = Path(save)
            folder.mkdir(parents=True, exist_ok=True)
            live.save(folder / f"{_file_name(request.node.nodeid)}.jsonl")


def _file_name(nodeid: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", nodeid).strip("_")[:200] or "run"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[Any]) -> Any:
    outcome = yield
    live = item.stash.get(_RUN, None)
    if live is None:
        return
    rep = outcome.get_result()
    if rep.failed and rep.when in ("call", "setup") and not item.stash.get(_FAILED, False):
        item.stash[_FAILED] = True
        try:
            text = str(live.report())
        except Exception as e:  # pragma: no cover - a report that can't render shouldn't hide the failure
            text = f"(couldn't build the agentfixture report: {e!r})"
        rep.sections.append(("agentfixture report", text))
