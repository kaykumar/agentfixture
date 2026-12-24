"""Env Studio: watch a run live in your browser, or replay a saved one.

    from agentfixture.studio import Studio

    run = env.run(seed=7)
    studio = Studio.attach(run)      # serves http://127.0.0.1:<port>/ and streams every action
    print(studio.url)
    with run:
        ...
        studio.finish()              # send the checks
    studio.close()

From the command line: ``agentfixture studio run.jsonl`` replays a saved run, and
``agentfixture studio run.jsonl --out run.html`` writes one self-contained HTML file.
Everything is local: the page makes no requests outside the Studio server.
"""

from .data import load_run, page_template, render_html, write_html
from .server import Studio

__all__ = ["Studio", "load_run", "page_template", "render_html", "write_html"]
