# Who is responsible for what

Each business runs its own installation, on its own machine or in an environment it controls. Gohvio does not host it, see its data, or hold its credentials.

| Responsibility | Gohvio Lumi MCP (this software) | The installing business |
|---|---|---|
| Authentication mechanisms | Supports env variables and the OS keychain; refuses credential values in config | Configures access |
| CRM credentials | Reads them at the point of use; never logs, stores or returns them | Supplies, rotates and revokes them |
| CRM permissions | Sends read requests only; ships no write tools | Grants the minimum: read-only scopes (HubSpot), a read-only integration user (Salesforce) |
| Business rules | Provides the structure, validation and retrieval for definitions, guardrails and playbooks | Defines, approves and maintains them |
| Data isolation | Keeps each installation's files in its own owner-only home folder | Secures the machine, the OS accounts and anything with access to them |
| Updates | Publishes versioned releases and security fixes | Chooses when to update, after reading release notes |
| Backups | Documents what to back up: `instance.yaml`, `sources.yaml`, `business/`, `audit/` | Backs up the home folder (it contains no credentials) |
| Audit | Writes an append-only log of every tool call, without values or secrets | Retains, reviews and protects the log |
| Personal data | Sends results only to the AI client the business connects; never to Gohvio | Decides which client and model provider receive contact names and emails, and covers it in its privacy notices |
| Use of results | Returns evidence and proposals; never executes them | Decides and acts, with the approvals its own policies require |
