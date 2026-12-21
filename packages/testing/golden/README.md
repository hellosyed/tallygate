# Golden files

Requests and responses in the exact shape a provider uses, for tests to read. Each file wraps one JSON body:

| Field | Meaning |
| --- | --- |
| `synthetic` | `true` if the body was copied or written from documentation, `false` if it was recorded from a live API |
| `source` | Where the body came from |
| `model` | The TallyGate model that must be able to read it and write it back unchanged |
| `body` | The body itself |

Everything here is synthetic so far. These files show that TallyGate agrees with a provider's documentation, not with its live API.

Files whose source starts with `openai/openai-openapi` are examples from [OpenAI's published API specification](https://github.com/openai/openai-openapi), copyright OpenAI, used under the [MIT licence](openai/LICENSE).
