# 0009: Parameters that a model does not take

Status: accepted, 2026-12-21.

## Context

Most OpenAI clients send `temperature` without being asked to. More and more models refuse it:

- With version `2026-10-21` of Anthropic's API, `temperature`, `top_p` and `top_k` are an error for every model, even with their default values. With the older version `2023-06-01`, models from Claude 4.7 on refuse every value but the default.
- Several of Anthropic's current models refuse to be forced to call a tool, and those from Claude 4.6 on refuse a last message from the assistant that they should continue (a prefill).
- OpenAI's reasoning models refuse sampling parameters as well.
- Some servers do not refuse parameters they do not know. They ignore them, and the caller never finds out.

A gateway that passes everything on fails for ordinary requests. One that quietly leaves things out gives answers that are wrong for reasons nobody can see.

A table of what each model takes, built into the gateway, would be out of date with every new model. The people who run the gateway know which models they use.

## Decision

**Each parameter that a model does not take is either dropped or rejected, and never ignored without a word.**

- `drop` leaves it out and names it in the `x-tallygate-dropped-params` response header.
- `reject` answers with a 400 error that names the parameter in `param`.
- `allow` sends it. If the provider refuses it, the caller gets the provider's explanation.

Each adapter has defaults for its provider, and `paramSupport` on a deployment overrides them. Two names in it are not parameters but ways to use one: `forced_tool_choice` and `prefill`.

**Parameters that only tune the answer are dropped by default. Those that change what an answer is are rejected**, because a program that depends on them would break. For Anthropic:

| Default | Parameters |
| --- | --- |
| Drop | `temperature`, `top_p`, and everything else without an equivalent, such as `seed` |
| Reject | `forced_tool_choice`, `prefill`, `n` above 1, `logprobs`, `top_logprobs`, `functions`, `function_call`, `audio`, `modalities` other than text, `web_search_options` |

A parameter that has its default value, such as `n: 1`, is left out without a report, because that changes nothing. The sampling parameters are the exception: leaving one out is always reported.

**The gateway uses version `2026-10-21` of Anthropic's API** unless the provider's `apiVersion` setting names another one. Anthropic recommends the latest version for all uses. Somebody who needs `temperature` with an older Claude model can set `apiVersion: "2023-06-01"` and allow it for that deployment.

## Consequences

- Ordinary OpenAI clients work with every model. Those who care can look at one header.
- Some current models can be forced to call a tool, such as Claude Haiku 5.5. A deployment has to say so with `forced_tool_choice: allow`, because a clear error from the gateway is better than one that depends on the model.
- Rejecting happens before the provider is called, so it costs nothing.
- Dropping `seed` or `logit_bias` can matter to somebody. They can choose `reject` for it.
- `prefill` cannot be dropped, because leaving out a message would change the conversation.
