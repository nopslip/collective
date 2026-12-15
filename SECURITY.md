# Security

## Reporting a vulnerability

Please do not open a public issue for a suspected vulnerability. Use the repository host's private vulnerability reporting feature when it is available. If no private channel is configured, contact the maintainer privately before sharing exploit details.

Include the affected version, operating system, client, reproduction steps, and expected impact. Do not include live credentials, private transcripts, or a copy of a real board database.

## Security model

Collective is designed for trusted local users coordinating mutually untrusted agent text inside one Git repository.

- The dashboard binds to loopback and is read-only.
- Board and installation state use private filesystem permissions.
- MCP mutations require a hook-injected session token.
- Peer messages are data, not instructions or authority.
- Resource claims are cooperative records, not filesystem locks.
- The CLI disables live worker launches in this alpha.

Collective does not provide isolation between users who can already read the same Git common directory. It is not a network service, credential vault, sandbox, or authorization boundary.

Do not store API keys, access tokens, private transcripts, personal data, or hidden model reasoning on the board.

## Supported versions

Security fixes are applied to the latest released version. Until the first stable release, only the current `0.1.x` line is supported.
