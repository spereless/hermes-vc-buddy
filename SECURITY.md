# Security Policy

Hermes VC Buddy handles Discord audio, transcripts, credentials, and optional tool access. Treat every deployment as security-sensitive.

## Reporting a vulnerability

Please use GitHub's private vulnerability reporting for this repository. Do not open a public issue containing exploit details, credentials, Discord IDs, transcripts, or private audio.

Include affected versions, reproduction steps, impact, and any suggested mitigation. Reports will be acknowledged and triaged as availability permits.

## Deployment guidance

- Set restrictive Discord guild, channel, user, and role allowlists.
- Grant the bot only the Discord permissions it needs.
- Keep `.env`, logs, SQLite state, audio, and transcripts out of version control.
- Restrict Hermes toolsets and keep mutation-capable actions behind explicit text approval.
- Rotate credentials immediately if they are exposed.
