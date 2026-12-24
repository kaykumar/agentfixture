"""Scenario files: describe a virtual world, its people, timed events and checks in YAML or JSON.

    from agentfixture.scenario import load_scenario

    sc = load_scenario("refund_over_limit.yaml")
    env = sc.build()
    with env.run() as run:          # runs carry the scenario's events and checks
        my_agent(run)
        run.run_until_idle()
        print(run.report())

See docs/SCENARIOS.md for the file format and the check expression language.
"""

from .core import Scenario, ScenarioEnv, ScenarioRun, check_scope, event_scope, load_scenario
from .expr import Expr, ExprError, compile_expr
from .junit import junit_xml, write_junit
from .loader import Problem, ScenarioError
from .model import FAILING_SEVERITIES, SEVERITIES, ScenarioSpec, parse_duration

__all__ = [
    "FAILING_SEVERITIES",
    "SEVERITIES",
    "Expr",
    "ExprError",
    "Problem",
    "Scenario",
    "ScenarioEnv",
    "ScenarioError",
    "ScenarioRun",
    "ScenarioSpec",
    "check_scope",
    "compile_expr",
    "event_scope",
    "junit_xml",
    "load_scenario",
    "parse_duration",
    "write_junit",
]
