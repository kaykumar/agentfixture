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

Links can point at a moment: `#tab=payments&n=12&at=19` opens the payments tab after 12 actions with action 19 highlighted.

## Limits

Studio rebuilds each component's state from the action log only, because that is all a saved run contains. So it shows what tool calls sent and returned: a record nobody looked up (for example a seeded bank account the agent never touched) doesn't appear, and an email body appears only once someone sent or opened it. Live and replay views are built the same way, so they always agree.
