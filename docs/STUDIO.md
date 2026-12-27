# Env Studio

Env Studio shows a run in your browser: every component, every person, every action and every check. Use it to watch an agent work live, or to replay a saved run after the fact, for example when a CI eval fails.

Everything stays on your computer. Studio is a small local server (Python standard library only) and one static page. The page makes no requests to anything except that local server, so it works offline and under `deny_egress()`.

## Replay a saved run

Save a run, then open it:

```bash
agentfixture demo --save run.jsonl        # or run.save("run.jsonl") in your own code
agentfixture studio run.jsonl             # serves http://127.0.0.1:<port>/ and opens your browser
```

Options:

- `--port 8765` serves on a fixed port (default: any free port).
- `--no-open` prints the address without opening a browser.
- `--out run.html` writes one self-contained HTML file with the run inside it, then exits. Attach it to a CI job or send it to a colleague; it opens in any browser with no server.
- `--serve-for SECONDS` stops serving after that long (default: until Ctrl-C).

The page can also open run files itself: use **Open run** in the title bar.

## Watch a run live

```python
from agentfixture.studio import Studio

run = env.run(seed=7)
studio = Studio.attach(run)     # attach before or after run.start()
print(studio.url)               # open this in a browser

with run:
    ...                         # your agent loop; each action appears as it happens
    studio.finish()             # evaluate the checks and send them to the page

studio.close()                  # or use `with Studio.attach(run) as studio:`
```

- `Studio.attach(run, port=0, host="127.0.0.1")` starts the server and streams new actions to open pages over Server-Sent Events.
- `studio.url` is the page address. `studio.clients` is how many pages are connected.
- `studio.wait_for_client(timeout)` blocks until a page opens. `studio.wait(timeout)` blocks until `close()` (Ctrl-C raises `KeyboardInterrupt`).
- `Studio.replay("run.jsonl")` serves a saved run from Python.

To see it with the built-in demo:

```bash
agentfixture demo --studio
```

This opens your browser, waits for the page, then runs the demo slowly enough to follow (`--pace 0.35` seconds between actions by default). Studio keeps serving after the run until you press Ctrl-C. `--no-open`, `--port` and `--serve-for` work as above.

After the run you can join in: pick Alex, Dana, Priya or Marco in the box under the `teams` or `email` view and write to the agent. The demo agent is a script, so it only acknowledges direct messages, `@agent` mentions and email to `support@acme.test`, and then the other people get their turn (mention `@priya` and she answers).

## Join as a person

While a live run is attached, the `chat` and `inbox` views have a compose box. Pick a person, a channel or someone to message (or an address and subject for email), type, and press **Send** (Enter sends in chat; Shift+Enter adds a line). The agent gets it like any other inbound message:

- It goes through the component's own tools (`post_message`, `send_dm`, `send_email`), the same way a simulated person's `ctx.post()`, `ctx.send_dm()` and `ctx.send_email()` do, as `human:<handle>`.
- So it lands in the action log and the timeline as that person's action, `world_wait` notifies the agent about it, and other people's triggers fire on it (mention `@priya` and her `mentioned()` rule runs).
- The component's rules still apply: you can only post in channels the person is a member of. A refusal comes back as the component's error and is logged, like any person's failed attempt.

You can act as any of the run's people, but not as the agent. For someone only you should play, give them `behaviour=Live()`: they never act on their own and Studio lists them first. Anyone else keeps their own behaviour while you also type for them.

From Python, with the same rules:

```python
from agentfixture import Human, Live

sam = Human("Sam Lee", role="Ops engineer", behaviour=Live())
...
studio.act("sam", "Disk is full on db-2", to="agent")                        # direct message
studio.act("sam", "@priya can you look?", channel="general")                  # channel post
studio.act("sam", "Details inside", to="agent@acme.test", subject="db-2")     # email
```

`component=` picks the chat or email component when the run has more than one (the default is the first chat component, or the first email component when you give a `subject`). `studio.act()` raises `ActError` for input Studio refuses and `ToolError` when the component refuses. `studio.on_act` is a list of functions called with each new action, under the run's lock; `agentfixture demo --studio` uses it to have its scripted agent answer.

Each act takes the run's lock (`agentfixture.integrations.run_lock(run)`), the same lock the framework adapters, `run.serve_mcp()` and the recording proxies take for each tool call, so a person's message never lands in the middle of one of the agent's tool calls. If your agent loop calls `run.call()` directly on another thread, hold that lock around each call too.

How the page and server keep this safe:

- Compose only exists on live runs. Replays, run files opened in the page and `--out` HTML files have no compose box, and a replay server refuses `POST /api/act`.
- `POST /api/act` needs a random per-server token, which only the page Studio serves contains (not `/api/run`), in an `X-Studio-Token` header, and `Content-Type: application/json`. Other websites can't read the token or send those headers without a preflight Studio never answers. It also refuses a browser `Origin` other than the Studio page and, like every route, a `Host` other than 127.0.0.1 or localhost.
- Input is checked strictly: a known person, a chat or email component, either a channel or a recipient in chat, no unknown fields, request bodies up to 64 KiB, messages up to 10,000 characters and subjects up to 300.

## What the page shows

- **World:** the agent, each component with its kind and mode (`sim`, `emulator`, `sandbox` or `real`), the egress guard, and each simulated person. Select a person to see only their actions.
- **Component views**, one tab per component:
  - `chat`: channels (Teams-style `Team/channel` names are grouped by team) and direct messages.
  - `inbox`: every mailbox seen in the run, with messages and whether they were opened.
  - `ledger`: money moved in the run (refunds, transfers), refused attempts, and the charges, accounts and customers tool calls returned.
  - `table`: every tool call with its arguments and results as rows, including SQL queries. Components with a view kind Studio doesn't know yet use this view.
- **Timeline:** every action, newest first, coloured by who did it (agent, people, system, guard). Select an entry to jump to it in its component view.
- **Checks and findings:** pass, fail or error for each check, blocked connections and production-looking credentials.
- **Scrubber:** drag to see the world as it was after any action, or press **Play** to replay. Left and right arrow keys step one action.
- **Compose** (live runs only): write in chat or email as one of the people. See [Join as a person](#join-as-a-person).

Links can point at a moment: `#tab=payments&n=12&at=19` opens the payments tab after 12 actions with action 19 highlighted.

## Limits

Studio rebuilds each component's state from the action log only, because that is all a saved run contains. So it shows what tool calls sent and returned: a record nobody looked up (for example a seeded bank account the agent never touched) doesn't appear, and an email body appears only once someone sent or opened it. Live and replay views are built the same way, so they always agree.
