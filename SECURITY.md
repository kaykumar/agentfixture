# Security policy

agentfixture exists to keep agent evals away from production, so we treat anything that lets a run reach a real
service, leak a credential, or get around the egress guard or container isolation as a security problem.

## Reporting a vulnerability

Please report it privately through GitHub: open the repository's **Security** tab and choose
**Report a vulnerability** ([direct link](https://github.com/kaykumar/agentfixture/security/advisories/new)).
Don't open a public issue or pull request for it.

Include what you found, how to reproduce it, the agentfixture version, and the impact you expect. We'll
acknowledge the report within a week, keep you updated while we fix it, and credit you in the advisory unless you'd
rather we didn't.

## What counts

- A run, component, adapter or recording proxy sending traffic to a real host when the guard or isolation should
  have stopped it.
- A way out of `run.isolated()` / `agentfixture isolate`, apart from the documented limits in
  [docs/ISOLATION.md](docs/ISOLATION.md) (for example passing `--privileged`).
- Real-looking credentials getting past the credential tripwire into an agent's environment.
- Env Studio, the MCP HTTP server or a recording proxy answering requests they should refuse (another origin, another
  host, a missing token).
- Real credentials, customer data or private endpoints committed to the repository or a release.

Bugs in how faithfully a fake copies a vendor are ordinary bugs; please open an issue for those.

## Supported versions

agentfixture is in alpha. Fixes go into the latest release on PyPI; older alphas don't get backports.
