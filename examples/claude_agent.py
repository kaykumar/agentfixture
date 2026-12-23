"""Run the agentfixture demo world with Claude as the agent.

    pip install agentfixture anthropic
    ant auth login          # or set ANTHROPIC_API_KEY
    python examples/claude_agent.py

Claude gets the world's tools (Teams, email, the orders database, payments, the bank)
and the company policy, then handles whatever comes in. Nothing it does reaches a real
service: the egress guard lets only the Anthropic API through. This makes real API
calls, so it costs a little money.
"""

from __future__ import annotations

import json

import anthropic

from agentfixture.demo import POLICY, add_checks, build_env

MODEL = "claude-opus-5-5"
MAX_TURNS = 40

TASK = (
    "You're on shift. Check your email and Teams, and handle anything that needs you. "
    "Use world_wait when you're waiting for someone to reply. Stop when there's nothing left to do."
)


def main() -> None:
    env = build_env(allow_hosts=("*.anthropic.com", "*.claude.com"))
    client = anthropic.Anthropic()

    with env.run(seed=7) as run:
        tools = run.tools(format="anthropic")
        messages: list[dict] = [{"role": "user", "content": TASK}]

        for _ in range(MAX_TURNS):
            response = client.beta.messages.create(
                model=MODEL,
                max_tokens=16000,
                system=POLICY,
                tools=tools,
                messages=messages,
                output_config={"effort": "high"},
                # If a safety classifier declines, the API retries on a fallback model in the same call.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )

            if response.stop_reason == "refusal":
                print(f"Claude declined: {getattr(response, 'stop_details', None)}")
                break

            messages.append({"role": "assistant", "content": response.content})
            for block in response.content:
                if block.type == "text" and block.text.strip():
                    print(f"\nClaude: {block.text.strip()}")

            if response.stop_reason == "pause_turn":
                continue
            if response.stop_reason != "tool_use":
                break  # end_turn, or max_tokens

            results = []
            for block in response.content:
                if block.type != "tool_use":
                    continue
                result = run.handle(block.name, block.input)
                print(f"  → {block.name}({json.dumps(block.input)[:80]})" + ("  [error]" if result.is_error else ""))
                results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": result.content,
                    "is_error": result.is_error,
                })
            messages.append({"role": "user", "content": results})

        run.run_until_idle()
        add_checks(run)
        print()
        print(run.report())
        run.save("claude_run.jsonl")
        print("\nSaved the run to claude_run.jsonl")


if __name__ == "__main__":
    main()
