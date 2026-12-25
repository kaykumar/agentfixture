"""One config, sim and real: the Salesforce-compatible flavour and a stand-in vendor server show the same tools.

The "vendor" is an agentfixture MCP server in a subprocess that serves the flavour, so its tools are named
``salesforce_query`` and so on, like a vendor server whose names start with the vendor name. Nothing here
contacts Salesforce. The test needs ``strip_prefix`` in the config's real section and is skipped without it.
"""

import json
import sys
import textwrap

import pytest

pytest.importorskip("mcp")

from agentfixture import Env, ToolError  # noqa: E402
from agentfixture.profiles import REMOTE_KEYS  # noqa: E402
from agentfixture.remote import Remote  # noqa: E402

pytestmark = pytest.mark.skipif("strip_prefix" not in REMOTE_KEYS, reason="needs strip_prefix in remote sections")

VENDOR = textwrap.dedent('''
    import agentfixture.mcp_server as m
    from agentfixture import Env
    from agentfixture.flavours import salesforce_compatible

    m.serve(Env.builder("vendor").with_(salesforce_compatible()).build())
''')


def config(server):
    return {
        "components": {
            "salesforce": {
                "component": "agentfixture.flavours.salesforce:salesforce_compatible",
                "real": {"command": server, "strip_prefix": "salesforce_", "hide": ["world_*"]},
            },
        },
        "profiles": {"test": {"default": "sim"}, "prod": {"default": "real", "policy": {"read_only": ["salesforce"]}}},
    }


def test_same_tool_names_in_sim_and_real(tmp_path):
    path = tmp_path / "vendor_server.py"
    path.write_text(VENDOR)
    cfg = config([sys.executable, str(path)])
    query = {"query": "SELECT Id, Name FROM Account ORDER BY Name"}

    with Env.from_config(cfg, profile="test").run() as run:
        sim_names = [t["name"] for t in run.tools(include_world_tools=False)]
        sim_result = run.call("salesforce_query", query)

    env = Env.from_config(cfg, profile="prod")
    assert isinstance(env.components[0], Remote)
    with env.run() as run:
        real_names = [t["name"] for t in run.tools(include_world_tools=False)]
        assert sorted(real_names) == sorted(sim_names)
        assert run.call("salesforce_query", query) == json.loads(json.dumps(sim_result))
        assert run.actions.where(component="salesforce").last().op == "query"
        # metadata comes from the flavour, so the read-only policy blocks the vendor's delete tool
        with pytest.raises(ToolError, match="blocked_by_policy"):
            run.call("salesforce_delete_record", {"objectName": "Account", "recordId": "acct_1"})
