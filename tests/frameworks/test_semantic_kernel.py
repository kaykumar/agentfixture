"""run.tools("semantic-kernel"): a real KernelPlugin in a Kernel, auto function calling on a scripted service."""

import asyncio
import json
import re
from types import SimpleNamespace
from typing import ClassVar

import pytest

pytest.importorskip("semantic_kernel")

from semantic_kernel import Kernel  # noqa: E402
from semantic_kernel.connectors.ai.chat_completion_client_base import ChatCompletionClientBase  # noqa: E402
from semantic_kernel.connectors.ai.function_calling_utils import (  # noqa: E402
    kernel_function_metadata_to_function_call_format,
)
from semantic_kernel.connectors.ai.function_choice_behavior import FunctionChoiceBehavior  # noqa: E402
from semantic_kernel.connectors.ai.prompt_execution_settings import PromptExecutionSettings  # noqa: E402
from semantic_kernel.contents import ChatHistory, ChatMessageContent, FunctionCallContent  # noqa: E402
from semantic_kernel.contents import FunctionResultContent  # noqa: E402
from semantic_kernel.functions import KernelArguments, KernelPlugin  # noqa: E402
from semantic_kernel.utils.validation import FUNCTION_PARAM_NAME_REGEX  # noqa: E402

from agentfixture import Env  # noqa: E402
from agentfixture.components import Payments  # noqa: E402
from agentfixture.integrations import tools_for  # noqa: E402

CHARGES = [{"id": "ch_1", "customer": "cus_1", "amount": "900.00"}]


def env():
    return Env.builder("sk").with_(Payments(charges=CHARGES)).build()


def agent_ops(run):
    return [(a.op, a.args) for a in run.log if a.actor == "agent"]


def test_plugin_functions_carry_the_schema():
    with env().run() as run:
        raw = {t["name"]: t for t in run.tools("raw")}
        plugin = run.tools("semantic-kernel")
        assert isinstance(plugin, KernelPlugin) and plugin.name == "agentfixture"
        assert list(plugin.functions) == list(raw)
        fn = kernel_function_metadata_to_function_call_format(plugin["payments_create_refund"].metadata)["function"]
        want = raw["payments_create_refund"]["input_schema"]
        assert fn["name"] == "agentfixture-payments_create_refund"
        assert fn["description"] == raw["payments_create_refund"]["description"]
        assert fn["parameters"] == {"type": "object", "properties": want["properties"], "required": want["required"]}
        assert plugin["world_time"].metadata.parameters == []
        assert "world_wait" not in run.tools("semantic_kernel", include_world_tools=False).functions
        other = run.tools("semantic-kernel", plugin_name="shop", description="Shop tools.",
                          additional_metadata={"source": "agentfixture"})
        assert other.name == "shop" and other.description == "Shop tools."
        assert other["payments_get_charge"].metadata.additional_properties == {"source": "agentfixture"}


def test_invoke_through_a_kernel():
    with env().run() as run:
        kernel = Kernel()
        kernel.add_plugin(run.tools("semantic-kernel"))

        async def go():
            got = await kernel.invoke(plugin_name="agentfixture", function_name="payments_get_charge",
                                      arguments=KernelArguments(charge_id="ch_1"))
            assert '"amount": "900.00"' in str(got)
            bad = await kernel.invoke(plugin_name="agentfixture", function_name="payments_get_charge",
                                      arguments=KernelArguments(charge_id="nope"))
            assert "charge_not_found" in str(bad)  # a tool error is the function's text result
            refund = kernel.get_function("agentfixture", "payments_create_refund")
            assert '"status": "succeeded"' in str(await refund.invoke(kernel, charge_id="ch_1", amount=5))

        asyncio.run(go())
        assert agent_ops(run) == [("get_charge", {"charge_id": "ch_1"}), ("get_charge", {"charge_id": "nope"}),
                                  ("create_refund", {"charge_id": "ch_1", "amount": 5})]


class ScriptedChat(ChatCompletionClientBase):
    """A chat service that answers from a script; Semantic Kernel runs its own auto function-calling loop."""

    SUPPORTS_FUNCTION_CALLING: ClassVar[bool] = True
    replies: list = []
    offered: list = []

    def _update_function_choice_settings_callback(self):
        def update(configuration, settings, choice_type):
            self.offered.append([kernel_function_metadata_to_function_call_format(f)["function"]["name"]
                                 for f in configuration.available_functions or []])
        return update

    async def _inner_get_chat_message_contents(self, chat_history, settings):
        return [self.replies.pop(0)]


def call(id, name, args):
    return FunctionCallContent(id=id, name=f"agentfixture-{name}", arguments=json.dumps(args))


def test_auto_function_calling_end_to_end():
    with env().run() as run:
        kernel = Kernel()
        kernel.add_plugin(run.tools("semantic-kernel"))
        service = ScriptedChat(ai_model_id="scripted", replies=[
            ChatMessageContent(role="assistant", items=[call("1", "payments_get_charge", {"charge_id": "ch_1"})]),
            ChatMessageContent(role="assistant", items=[
                call("2", "payments_create_refund", {"charge_id": "ch_1", "amount": 25}),
                call("3", "payments_get_charge", {"charge_id": "nope"})]),
            ChatMessageContent(role="assistant", content="Refunded 25."),
        ], offered=[])
        history = ChatHistory()
        history.add_user_message("Refund 25 on ch_1")
        settings = PromptExecutionSettings(function_choice_behavior=FunctionChoiceBehavior.Auto())
        answer = asyncio.run(service.get_chat_message_content(history, settings, kernel=kernel))
        assert str(answer) == "Refunded 25."
        assert "agentfixture-payments_create_refund" in service.offered[0]
        ops = agent_ops(run)  # the second turn's two calls may run in parallel, in any order
        assert ops[0] == ("get_charge", {"charge_id": "ch_1"}) and len(ops) == 3
        assert ("create_refund", {"charge_id": "ch_1", "amount": 25}) in ops
        assert ("get_charge", {"charge_id": "nope"}) in ops
        results = {i.id: str(i.result) for m in history.messages for i in m.items
                   if isinstance(i, FunctionResultContent)}
        assert '"amount": "900.00"' in results["1"] and "charge_not_found" in results["3"]


class OddRun:
    """A stand-in run whose tool has argument names Semantic Kernel can't take as they are."""

    _started = True
    SCHEMA = {"type": "object", "required": ["kernel"], "properties": {
        k: {"type": "string"} for k in ("kernel", "arguments", "with.dot", "with_dot", "with-dash", "")}}

    def __init__(self):
        self.calls = []

    def tools(self, format="raw", include_world_tools=True):
        return [{"name": "echo", "description": "Echo.", "input_schema": self.SCHEMA}]

    def handle(self, name, args):
        self.calls.append(args)
        return SimpleNamespace(content=json.dumps(args), is_error=False)


def test_awkward_argument_names_are_renamed_and_mapped_back():
    run = OddRun()
    plugin = tools_for(run, "semantic-kernel")
    names = [p.name for p in plugin["echo"].metadata.parameters]
    dash = "with-dash" if re.fullmatch(FUNCTION_PARAM_NAME_REGEX, "with-dash") else "with_dash"  # newer SK takes "-"
    assert names == ["kernel_", "arguments_", "with_dot_", "with_dot", dash, "arg"]
    kernel = Kernel()
    kernel.add_plugin(plugin)
    args = dict(zip(names, "abcdef", strict=True))
    out = asyncio.run(kernel.invoke(plugin_name="agentfixture", function_name="echo",
                                    arguments=KernelArguments(**args)))
    assert json.loads(str(out)) == {"kernel": "a", "arguments": "b", "with.dot": "c", "with_dot": "d", "with-dash": "e",
                                    "": "f"}
