# TallyGate

TallyGate is a self-hosted gateway for LLM traffic. Applications talk to it with the OpenAI SDKs they already use. It decides which provider answers, enforces rate limits and budgets before money is spent, and records what every request cost.

!!! warning "Early development"
    A first version of the gateway [runs on your machine](guides/gateway.md), without authentication, limits or budgets. The architecture pages describe the design being built. Each feature gets its own guide when it works.

## Where to go next

- [Architecture](architecture.md): how the pieces fit together, and why.
- [Config documents](reference/config-documents.md): the format for everything an operator sets up.
- [Decisions](adr/index.md): the choices that shaped it, one short record each.
- [Development](development.md): set up a working copy and run the checks.
