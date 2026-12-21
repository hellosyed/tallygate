# 0007: Wire models keep what they do not understand

Status: accepted, 2026-12-21

## Context

TallyGate sits between OpenAI clients and several providers. All of them add fields without asking us. When this was written, OpenAI's published schema for one chat request referred to more than 80 types, and servers such as vLLM accept parameters that OpenAI does not have. A gateway that drops or rejects what it does not recognise is out of date the day after a release.

It must still understand the parts it acts on: the model alias, messages, tools, output limits and usage.

## Decision

- **Only what the gateway reads or rewrites is typed.** Everything else is kept and sent on, at every level of nesting.
- **Nothing is converted.** Models are strict, so `"5"` is refused where a number belongs, and `1` does not become `1.0`.
- **Absent and `null` stay different.** Only fields that were set are written, and no default is ever added. This matters: some models reject `n` even when it is 1.
- **Values that providers extend are plain strings**, such as `finish_reason`, `service_tier` and `reasoning_effort`.
- **Unknown kinds of content part, tool, tool call and response format are accepted** as an "other" variant that keeps its fields. A known kind with a wrong shape is still an error.
- **Unknown message roles are refused.** A role decides how much authority a message has, so it is not safe to guess.

The models are checked against examples from OpenAI's API reference. A model must reproduce each one as canonical JSON: sorted keys and no extra whitespace. Those files are copied or written from documentation, so they are marked `synthetic: true`. They show that we agree with the documentation, not with the live API.

## Consequences

- New provider features usually work before TallyGate knows about them.
- A mistyped optional field reaches the provider, which decides whether to complain.
- Guardrails must treat an "other" content part as something they could not inspect, and let policy decide what happens to it.
- Usage in a kind we do not price, such as audio tokens, is passed on to the client but charged at the ordinary rate.
